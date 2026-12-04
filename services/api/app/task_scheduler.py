"""北京时间 HTTP 定时任务调度和管理接口。"""
import asyncio
import logging
import os
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from croniter import croniter
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, model_validator

from .db import connect

router = APIRouter(prefix='/task', tags=['定时任务'])
ZONE = ZoneInfo('Asia/Shanghai')
COLS = 'id,taskName,corn,url,remake,status,taskType,resp,enableLog,sortOrder'
RUNNING = ('正在运行中','1')
active = set()
pending = set()
log = logging.getLogger('uvicorn.error')


def expression(spec):
    """规范旧平台五、六及带年份的七段表达式，以秒作为首段。"""
    fields = spec.replace('?', '*').split()
    if len(fields) == 5:
        fields.insert(0,'0')
    if len(fields) == 7:
        fields.pop()
    return ' '.join(fields)


class Task(BaseModel):
    taskName: str = Field(min_length=1,max_length=255)
    corn: str = Field(min_length=1,max_length=255)
    url: str = Field(min_length=1,max_length=255)
    taskType: Literal['GET','POST'] = 'GET'
    resp: str = Field(default='-1',max_length=255)
    remake: str = Field(default='',max_length=255)
    status: Literal['正在运行中','未运行','1','0'] = '正在运行中'
    enableLog: Literal[0,1] = 0

    @model_validator(mode='after')
    def validate_config(self):
        """仅接受可执行的 Cron 和 HTTP 地址。"""
        if not croniter.is_valid(expression(self.corn),second_at_beginning=True):
            raise ValueError('无效 Cron 表达式')
        parsed=urlsplit(self.url)
        if parsed.scheme not in ('http','https') or not parsed.hostname:
            raise ValueError('需要 HTTP 或 HTTPS 地址')
        return self


class Ordering(BaseModel):
    ids: list[int] = Field(min_length=1)


class Logging(BaseModel):
    enableLog: Literal[0,1]


@contextmanager
def transaction():
    """使用北京时间数据库会话，成功时提交并自动释放连接。"""
    with connect() as db, db.cursor() as cur:
        cur.execute("SET time_zone='+08:00'")
        yield cur
        db.commit()


def find(cur, ident):
    """读取并锁定一条任务配置。"""
    cur.execute(f'SELECT {COLS} FROM t_task WHERE id=%s FOR UPDATE',(ident,))
    row=cur.fetchone()
    if not row:
        raise HTTPException(404,'任务不存在')
    return row


@router.get('/tasks')
def tasks():
    """按排序值和编号倒序列出任务。"""
    with transaction() as cur:
        cur.execute(f'SELECT {COLS} FROM t_task ORDER BY sortOrder DESC,id DESC')
        return {'data':cur.fetchall()}


@router.post('/tasks',status_code=201)
def create(data:Task):
    """创建任务；启用任务从下一次命中的北京时间开始执行。"""
    with transaction() as cur:
        vals=data.model_dump()
        cur.execute('SELECT COALESCE(MAX(sortOrder),0)+1 AS n FROM t_task')
        vals['sortOrder']=cur.fetchone()['n']
        cur.execute('INSERT INTO t_task ('+','.join(vals)+') VALUES ('+','.join(['%s']*len(vals))+')',tuple(vals.values()))
        return {'id':cur.lastrowid}


@router.put('/tasks/reorder')
def reorder(data:Ordering):
    """按传入顺序将列出的任务排在前面。"""
    with transaction() as cur:
        cur.execute('SELECT COALESCE(MAX(sortOrder),0) AS n FROM t_task')
        top=cur.fetchone()['n']+len(data.ids)
        for i,ident in enumerate(data.ids):
            find(cur,ident)
            cur.execute('UPDATE t_task SET sortOrder=%s WHERE id=%s',(top-i,ident))
    return {'message':'reordered'}


@router.put('/tasks/{ident}')
def update(ident:int,data:Task):
    """完整更新任务配置并保留排序。"""
    with transaction() as cur:
        find(cur,ident)
        vals=data.model_dump()
        cur.execute('UPDATE t_task SET '+','.join(k+'=%s' for k in vals)+' WHERE id=%s',(*vals.values(),ident))
    return {'message':'ok'}


@router.delete('/tasks/{ident}')
def delete(ident:int):
    """删除任务，已经发出的 HTTP 请求会执行完毕。"""
    with transaction() as cur:
        find(cur,ident)
        cur.execute('DELETE FROM t_task WHERE id=%s',(ident,))
    return {'message':'ok'}


def set_field(ident,key,value):
    """更改路由指定的状态或日志字段。"""
    with transaction() as cur:
        find(cur,ident)
        cur.execute(f'UPDATE t_task SET {key}=%s WHERE id=%s',(value,ident))


@router.post('/tasks/{ident}/start')
def start(ident:int):
    """启用自动执行。"""
    set_field(ident,'status',RUNNING[0])
    return {'status':RUNNING[0],'message':'started'}


@router.post('/tasks/{ident}/stop')
def stop(ident:int):
    """停用后续自动执行。"""
    set_field(ident,'status','未运行')
    return {'status':'未运行','message':'stopped'}


@router.post('/tasks/{ident}/log')
def logging_setting(ident:int,data:Logging):
    """切换执行日志记录。"""
    set_field(ident,'enableLog',data.enableLog)
    return {'message':'ok','enableLog':data.enableLog}


def claim(ident,slot):
    """校验任务仍启用，按计划秒持久去重，提交后才发请求。"""
    with transaction() as cur:
        row=find(cur,ident)
        if slot is not None:
            if row['status'] not in RUNNING or not croniter.match(expression(row['corn']),datetime.fromtimestamp(slot,ZONE),second_at_beginning=True):
                return None
            cur.execute('UPDATE t_task SET schedulerSlot=%s WHERE id=%s AND (schedulerSlot IS NULL OR schedulerSlot<%s)',(slot,ident,slot))
            if not cur.rowcount:
                return None
        return row


def record(row,trigger,started,cost,code,sample,error):
    """将执行起止北京时间、单调时长和截断响应写入日志。"""
    with transaction() as cur:
        cur.execute('INSERT INTO tasklog(taskId,taskName,corn,url,taskType,triggerType,startedAt,finishedAt,costMs,success,statusCode,respSample,errorMsg) VALUES ('+','.join(['%s']*13)+')',
                    (row['id'],row['taskName'],row['corn'],row['url'],row['taskType'],trigger,started,datetime.now(ZONE).replace(tzinfo=None),cost,int(not error),code,sample[:500],error[:500]))


async def execute(ident,slot=None):
    """串行保护同一任务，限时执行并按原规则核对响应。"""
    if ident in active:
        if slot is None:
            raise HTTPException(409,'任务正在执行')
        return
    active.add(ident)
    try:
        row=await asyncio.to_thread(claim,ident,slot)
        if not row:
            return
        started=datetime.now(ZONE).replace(tzinfo=None)
        then=time.monotonic()
        code,sample,error=0,'',''
        async def request():
            """只读取前 4096 字节，限制大响应占用。"""
            nonlocal code,sample
            async with httpx.AsyncClient(trust_env=False,follow_redirects=True,timeout=30) as client:
                async with client.stream(row['taskType'] or 'GET',row['url']) as res:
                    code=res.status_code
                    body=bytearray()
                    async for chunk in res.aiter_bytes(4096):
                        body.extend(chunk[:4096-len(body)])
                        if len(body)>=4096:
                            break
                    sample=body.decode('utf8','replace').strip()
        try:
            await asyncio.wait_for(request(),30)
            expected=row['resp']
            if expected not in (None,'','-1') and not (bool(sample) if expected=='__RETURN__' else sample==expected):
                error='响应文本未匹配'
        except (httpx.HTTPError,asyncio.TimeoutError) as exc:
            error=str(exc) or '请求超时'
        if row['enableLog']:
            await asyncio.to_thread(record,row,'cron' if slot is not None else 'manual',started,int((time.monotonic()-then)*1000),code,sample,error)
        if error:
            raise HTTPException(502,error)
    finally:
        active.discard(ident)


@router.post('/tasks/{ident}/run')
async def run(ident:int):
    """立即执行一次并等待完成；相同任务运行中返回 409。"""
    await execute(ident)
    return {'message':'triggered'}


@router.get('/tasklogs')
def logs(page:int=Query(1,ge=1),pageSize:int=Query(20,ge=1,le=100)):
    """按日志编号倒序分页，时间字段为北京时间。"""
    with transaction() as cur:
        cur.execute('SELECT COUNT(*) AS n FROM tasklog')
        total=cur.fetchone()['n']
        cur.execute('SELECT * FROM tasklog ORDER BY id DESC LIMIT %s OFFSET %s',(pageSize,(page-1)*pageSize))
        return dict(data=cur.fetchall(),total=total,page=page,pageSize=pageSize)


@router.get('/tasklogs/cleanup')
def cleanup():
    """清除北京时间早于三十天前的执行日志。"""
    with transaction() as cur:
        cur.execute('SELECT NOW()-INTERVAL 30 DAY AS cutoff')
        cutoff=cur.fetchone()['cutoff']
        cur.execute('DELETE FROM tasklog WHERE createdAt<%s',(cutoff,))
        return dict(code=200,message='cleanup success',data=dict(deleted=cur.rowcount,retentionDay=30,cutoff=cutoff))


@router.get('/status')
def status():
    """返回本实例调度状态、当前数据库与容器时间以及进程内执行数。"""
    with transaction() as cur:
        cur.execute('SELECT UNIX_TIMESTAMP() AS epoch,NOW() AS `localTime`')
        clock=cur.fetchone()
    return dict(enabled=os.getenv('AI_WORKER_ENABLED') == '1',timezone='Asia/Shanghai',database=clock,
                serverTime=datetime.now(ZONE),running=len(active))


async def scheduled(ident,slot):
    """隔离单个 HTTP 任务失败，继续调度其他任务。"""
    try:
        await execute(ident,slot)
    except Exception:
        log.exception('定时任务 %s 执行失败',ident)


async def loop():
    """对齐现实秒边界，数据库变更在下一轮生效；重启不补跑历史任务。"""
    while True:
        await asyncio.sleep(1-time.time()%1)
        try:
            slot=int(time.time())
            current=datetime.fromtimestamp(slot,ZONE)
            rows=(await asyncio.to_thread(tasks))['data']
            for row in rows:
                if row['status'] not in RUNNING:
                    continue
                try:
                    due=croniter.match(expression(row['corn']),current,second_at_beginning=True)
                except ValueError:
                    log.error('任务 %s 的 Cron 表达式无效',row['id'])
                    continue
                if due:
                    job=asyncio.create_task(scheduled(row['id'],slot))
                    pending.add(job)
                    job.add_done_callback(pending.discard)
        except Exception:
            log.exception('调度轮询失败')


async def shutdown(worker):
    """停止领取计划并等待已启动的任务完成。"""
    if worker:
        worker.cancel()
        await asyncio.gather(worker,return_exceptions=True)
    if pending:
        await asyncio.gather(*list(pending),return_exceptions=True)
