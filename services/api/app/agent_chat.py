"""家庭项目群消息、串行接力和 Mac 桥接协议。"""
import asyncio
import json
import posixpath
import re
from uuid import uuid4

from fastapi import APIRouter, Header, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from .db import connect

router = APIRouter(prefix='/api/v1/agent-chat', tags=['多智能体群聊'])


class Room(BaseModel):
    workspace_path: str = Field(min_length=1, max_length=700)


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=32000)


def lock_room(cur, room_id):
    """锁定项目群，使消息入队、完成和中止串行提交。"""
    cur.execute('SELECT * FROM agent_chat_rooms WHERE id=%s FOR UPDATE', (room_id,))
    room = cur.fetchone()
    if not room:
        raise HTTPException(404, '项目群不存在')
    return room


def append(cur, room_id, author, text, hop):
    """保存消息，统一 agy 别名并为首个有效提及创建任务，最多执行三跳。"""
    mention = re.search(r'@(codex|antigravity|agy)(?![a-z0-9_])', text, re.I)
    target = mention[1].lower() if mention and hop < 3 and author != 'system' else None
    if target == 'agy':
        target = 'antigravity'
    cur.execute('INSERT INTO agent_chat_messages(room_id,author,body,target,hop,status) VALUES(%s,%s,%s,%s,%s,%s)',
                (room_id, author, text, target, hop, 'queued' if target else 'posted'))
    return cur.lastrowid


@router.post('/rooms')
def create_room(data: Room):
    """传入 Mac 绝对工作目录 workspace_path，创建或获取项目群。"""
    path = posixpath.normpath(data.workspace_path)
    if not path.startswith('/'):
        raise HTTPException(422, '需要绝对路径')
    with connect() as conn, conn.cursor() as cur:
        cur.execute('INSERT INTO agent_chat_rooms(id,workspace_path) VALUES(%s,%s) ON DUPLICATE KEY UPDATE id=id', (uuid4().hex, path))
        cur.execute('SELECT id AS room_id,workspace_path FROM agent_chat_rooms WHERE workspace_path=%s', (path,))
        room = cur.fetchone()
        conn.commit()
        return room


@router.get('/rooms')
def list_rooms():
    """列出工作目录和对应 room_id。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute('SELECT id AS room_id,workspace_path FROM agent_chat_rooms ORDER BY workspace_path')
        return cur.fetchall()


@router.post('/rooms/{room_id}/messages')
def post_message(room_id: str, data: Message):
    """发送用户消息 text；@Codex、@agy 或 @Antigravity 使对应智能体按序执行。"""
    with connect() as conn, conn.cursor() as cur:
        lock_room(cur, room_id)
        mid = append(cur, room_id, 'user', data.text, 0)
        conn.commit()
        return {'id': mid}


@router.get('/rooms/{room_id}/messages')
def history(room_id: str, after: int = Query(0, ge=0)):
    """按 id 升序返回 after 之后最多 100 条消息，使用末条 id 翻页。"""
    with connect() as conn, conn.cursor() as cur:
        lock_room(cur, room_id)
        cur.execute('SELECT * FROM agent_chat_messages WHERE room_id=%s AND id>%s ORDER BY id LIMIT 100', (room_id, after))
        return cur.fetchall()


def erase(room_id, message_id=None):
    """原子删除指定范围的历史并通知订阅者，避免误删在途任务。"""
    where = 'room_id=%s'
    args = (room_id,)
    if message_id is not None:
        where += ' AND id=%s'
        args += (message_id,)
    with connect() as conn, conn.cursor() as cur:
        lock_room(cur, room_id)
        cur.execute("SELECT id FROM agent_chat_messages WHERE " + where +
                    " AND status IN ('queued','running','stopping') LIMIT 1", args)
        if cur.fetchone():
            raise HTTPException(409, '请先等待任务完成，或中止后再删除')
        cur.execute('DELETE FROM agent_chat_messages WHERE ' + where, args)
        deleted = cur.rowcount
        if deleted:
            cur.execute('UPDATE agent_chat_rooms SET history_revision=history_revision+1 WHERE id=%s', (room_id,))
        conn.commit()
        return {'deleted': deleted}


@router.delete('/rooms/{room_id}/messages/{message_id}')
def delete_message(room_id: str, message_id: int):
    """删除当前群的一条历史，返回 deleted 条数；在途任务返回 409。"""
    return erase(room_id, message_id)


@router.delete('/rooms/{room_id}/messages')
def clear_messages(room_id: str):
    """清空当前群历史并保留项目群，返回 deleted 条数；有在途任务时返回 409。"""
    return erase(room_id)


def stream_page(room_id, cursor, revision):
    """在一致的群快照内检查删除版本，变更后从头同步。"""
    with connect() as conn, conn.cursor() as cur:
        current = lock_room(cur, room_id)['history_revision']
        if revision is not None and revision != current:
            cursor = 0
        cur.execute('SELECT * FROM agent_chat_messages WHERE room_id=%s AND id>%s ORDER BY id LIMIT 100', (room_id,cursor))
        return current, cur.fetchall()


@router.get('/rooms/{room_id}/events')
async def events(room_id: str, after: int = Query(0, ge=0), last_event_id: int = Header(0, ge=0),
                 revision: int | None = Query(None, ge=0)):
    """订阅消息；传已知 revision，删除后 history-reset 事件携带新版号，随后重放剩余历史。"""
    cursor = max(after, last_event_id)
    initial = await run_in_threadpool(stream_page, room_id, cursor, revision)

    async def frames():
        """推送删除版本与消息，在重置时清除客户端消息游标。"""
        previous = revision
        index = cursor
        current, rows = initial
        while True:
            if previous is not None and previous != current:
                index = 0
                yield f'event: history-reset\nid: 0\ndata: {current}\n\n'
            previous = current
            for row in rows:
                index = row['id']
                yield f'id: {index}\ndata: {json.dumps(row, default=str)}\n\n'
            if len(rows) < 100:
                yield ': keepalive\n\n'
                await asyncio.sleep(1)
            current, rows = await run_in_threadpool(stream_page, room_id, index, previous)
    return StreamingResponse(frames(), media_type='text/event-stream', headers={'X-Accel-Buffering':'no','Cache-Control':'no-store'})


@router.post('/rooms/{room_id}/stop')
def stop(room_id: str):
    """取消排队任务并要求桥接停止当前执行，等待桥接确认后继续调度。"""
    with connect() as conn, conn.cursor() as cur:
        lock_room(cur, room_id)
        cur.execute("UPDATE agent_chat_messages SET status=IF(status='queued','cancelled','stopping') WHERE room_id=%s AND status IN ('queued','running')", (room_id,))
        count = cur.rowcount
        if count:
            append(cur, room_id, 'system', '已请求中止', 0)
        conn.commit()
        return {'affected': count}


def dispatch(room_id, reply=None):
    """事务内确认完成、处理接力或领取最早任务，断线任务保留原 ID。"""
    with connect() as conn, conn.cursor() as cur:
        room = lock_room(cur, room_id)
        cur.execute("SELECT * FROM agent_chat_messages WHERE room_id=%s AND status IN ('running','stopping','queued') ORDER BY id LIMIT 1", (room_id,))
        job = cur.fetchone()
        if not job:
            return None
        if reply:
            if reply.get('id') != job['id'] or job['status']=='queued':
                return {'type':'error','detail':'任务 ID 不匹配'}
            text = reply.get('text', '')
            if not isinstance(text,str) or len(text)>32000:
                return {'type':'error','detail':'回复格式错误'}
            cancelled = job['status']=='stopping'
            cur.execute('UPDATE agent_chat_messages SET status=%s WHERE id=%s', ('cancelled' if cancelled else 'done',job['id']))
            append(cur,room_id,'system' if cancelled else job['target'],'已停止' if cancelled else text,job['hop']+1)
            conn.commit()
            return None
        if job['status']=='queued':
            cur.execute("UPDATE agent_chat_messages SET status='running' WHERE id=%s",(job['id'],))
            conn.commit()
        return {'type':'stop' if job['status']=='stopping' else 'task','id':job['id'],'agent':job['target'],
                'text':job['body'],'workspace_path':room['workspace_path'],'hop':job['hop']+1}


@router.websocket('/rooms/{room_id}/bridge')
async def bridge(ws: WebSocket, room_id: str):
    """独占项目群桥接连接，推送任务或停止指令，接收完成确认。"""
    await ws.accept()
    conn = await run_in_threadpool(connect)
    try:
        with conn.cursor() as cur:
            await run_in_threadpool(lock_room, cur, room_id)
            await run_in_threadpool(cur.execute,'SELECT GET_LOCK(%s,0) AS ok',('chat:'+room_id,))
            ok = cur.fetchone()['ok']
            await run_in_threadpool(conn.commit)
        if not ok:
            await ws.close(code=1008)
            return
        sent = None
        while True:
            job = await run_in_threadpool(dispatch, room_id)
            if job and job != sent:
                await ws.send_json(job)
            sent = job
            try:
                reply = await asyncio.wait_for(ws.receive_json(),1)
            except asyncio.TimeoutError:
                continue
            if isinstance(reply,dict) and reply.get('type')=='done':
                result = await run_in_threadpool(dispatch, room_id, reply)
                await ws.send_json(result or {'type':'ack','id':reply.get('id')})
    except WebSocketDisconnect:
        pass
    except HTTPException:
        await ws.close(code=1008)
    finally:
        await run_in_threadpool(conn.close)
