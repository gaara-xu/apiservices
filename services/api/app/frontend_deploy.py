"""固定项目的部署队列、状态和日志订阅。"""
import asyncio
import json
from typing import Literal

import pymysql
from fastapi import APIRouter, HTTPException, Header, Query
from fastapi.responses import StreamingResponse
from .task_scheduler import transaction
from .site_release import trim_history, KEEP_RECENT_JOBS

router = APIRouter(prefix='/deploy', tags=['服务维护'])
PROJECTS = {'adminpage': 'admin', 'hman': 'hman', 'destiny': 'nas', 'apiserver': 'main'}


Project = Literal['adminpage', 'hman', 'destiny', 'apiserver']


@router.get('/projects')
def projects():
    """列出可部署项目标识和发布分支。"""
    return [{'project': key, 'branch': branch} for key, branch in PROJECTS.items()]


@router.post('/projects/{project}/jobs', status_code=202)
def submit(project: Project):
    """从项目固定分支发起部署，同时清理超过三条的历史记录及其日志。同一项目待处理或构建中返回 409。"""
    try:
        with transaction() as cur:
            cur.execute("INSERT INTO frontend_deploy_jobs(project,active_project,state) VALUES(%s,%s,'queued')",(project,project))
            job_id=cur.lastrowid
            trim_history(cur,project)
            return {'job_id':job_id,'state':'queued'}
    except pymysql.err.IntegrityError as exc:
        if exc.args[0] == 1062:
            raise HTTPException(409,'该项目已有部署任务') from None
        raise


@router.get('/jobs')
def jobs(project: Project, limit:int=Query(20,ge=1,le=100)):
    """按项目查询最近的部署任务，最多返回三条。"""
    with transaction() as cur:
        cur.execute('SELECT id,project,state,revision,created_at,finished_at FROM frontend_deploy_jobs WHERE project=%s ORDER BY id DESC LIMIT %s',(project,min(limit,KEEP_RECENT_JOBS)))
        return cur.fetchall()


@router.get('/jobs/{job_id}')
def job(job_id:int):
    """查询任务状态、Git 提交号与发布起止时间。"""
    with transaction() as cur:
        cur.execute('SELECT id,project,state,revision,created_at,finished_at FROM frontend_deploy_jobs WHERE id=%s',(job_id,))
        row=cur.fetchone()
        if not row:
            raise HTTPException(404,'部署任务不存在')
        return row


@router.delete('/jobs/{job_id}')
def delete_job(job_id:int):
    """删除单条已结束的部署任务及其全部构建日志；排队或构建中返回 409。"""
    with transaction() as cur:
        cur.execute('SELECT state FROM frontend_deploy_jobs WHERE id=%s FOR UPDATE',(job_id,))
        row=cur.fetchone()
        if not row:
            raise HTTPException(404,'部署任务不存在')
        if row['state'] in ('queued','running'):
            raise HTTPException(409,'进行中的部署任务不可删除')
        cur.execute('DELETE FROM frontend_deploy_logs WHERE job_id=%s',(job_id,))
        deleted_logs=cur.rowcount
        cur.execute('DELETE FROM frontend_deploy_jobs WHERE id=%s',(job_id,))
        return {'deleted_job_id':job_id,'deleted_logs':deleted_logs}


@router.delete('/jobs')
def clear_jobs(project: Project):
    """清空指定项目所有已结束（succeeded/failed）的部署记录与构建日志，保留进行中任务。"""
    with transaction() as cur:
        cur.execute("SELECT id FROM frontend_deploy_jobs WHERE project=%s AND state IN ('succeeded','failed') FOR UPDATE",(project,))
        ids=[row['id'] for row in cur.fetchall()]
        if not ids:
            return {'project':project,'deleted_jobs':0,'deleted_logs':0}
        placeholders=','.join(['%s']*len(ids))
        cur.execute(f'DELETE FROM frontend_deploy_logs WHERE job_id IN ({placeholders})',ids)
        deleted_logs=cur.rowcount
        cur.execute(f'DELETE FROM frontend_deploy_jobs WHERE id IN ({placeholders})',ids)
        deleted_jobs=cur.rowcount
        return {'project':project,'deleted_jobs':deleted_jobs,'deleted_logs':deleted_logs}


def log_page(job_id,after):
    """读取同一快照中的状态与增量日志。"""
    with transaction() as cur:
        cur.execute('SELECT state FROM frontend_deploy_jobs WHERE id=%s',(job_id,))
        state=cur.fetchone()['state']
        cur.execute('SELECT id,line FROM frontend_deploy_logs WHERE job_id=%s AND id>%s ORDER BY id LIMIT 100',(job_id,after))
        return state,cur.fetchall()


@router.get('/jobs/{job_id}/stream')
async def stream(job_id:int,after:int=Query(0,ge=0),last_event_id:int=Header(0,ge=0)):
    """SSE 订阅 log 和 done 事件，按 after 或 Last-Event-ID 续读，客户端收到 done 后关闭。"""
    await asyncio.to_thread(job,job_id)
    async def frames():
        """回放持久化日志并在任务结束后推送终态。"""
        cursor=max(after,last_event_id)
        while True:
            state,rows=await asyncio.to_thread(log_page,job_id,cursor)
            for row in rows:
                cursor=row['id']
                yield f"id: {cursor}\nevent: log\ndata: {json.dumps(row)}\n\n"
            if len(rows)<100:
                if state in ('succeeded','failed'):
                    yield 'event: done\ndata: '+json.dumps({'state':state})+'\n\n'
                    return
                yield ': keepalive\n\n'
                await asyncio.sleep(1)
    return StreamingResponse(frames(),media_type='text/event-stream',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
