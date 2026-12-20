"""固定项目的部署队列、状态和日志订阅。"""
import asyncio
import json
from typing import Literal

import pymysql
from fastapi import APIRouter, HTTPException, Header, Query, Response
from fastapi.responses import StreamingResponse
from .deploy_stop import ACTIVE_JOBS, ACTIVE_STATES, TERMINAL_STATES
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


# 优先读取项目版本及自部署标签，旧任务从同一次 npm 或 Maven 构建日志提取版本。
JOB_SELECT = """
    SELECT id,project,state,revision,created_at,finished_at,
        COALESCE((SELECT CASE WHEN line LIKE '项目版本：%%' THEN SUBSTRING_INDEX(line,'：',-1)
                     ELSE SUBSTRING_INDEX(line,'apiserver:',-1) END
         FROM frontend_deploy_logs WHERE job_id=j.id
           AND (line LIKE '项目版本：%%' OR line LIKE '已移交独立辅助容器构建切换 apiserver:%%')
         ORDER BY id LIMIT 1),
        (SELECT CASE WHEN j.project='destiny' THEN TRIM(SUBSTRING_INDEX(line,'Building Destiny ',-1))
                     ELSE SUBSTRING_INDEX(SUBSTRING_INDEX(line,' build',1),'@',-1) END
         FROM frontend_deploy_logs WHERE job_id=j.id AND (
             (j.project='adminpage' AND line LIKE '%%> admin@%% build%%')
             OR (j.project='hman' AND line LIKE '%%> hanman@%% build%%')
             OR (j.project='destiny' AND line LIKE '[INFO] Building Destiny %%'))
         ORDER BY id LIMIT 1)) AS version
    FROM frontend_deploy_jobs j
"""


@router.get('/jobs')
def jobs(project: Project, limit:int=Query(20,ge=1,le=100)):
    """按项目查询最近三条部署任务，version 为项目版本号，未知时为 null。"""
    with transaction() as cur:
        cur.execute(JOB_SELECT + ' WHERE project=%s ORDER BY id DESC LIMIT %s',(project,min(limit,KEEP_RECENT_JOBS)))
        return cur.fetchall()


@router.get('/jobs/{job_id}')
def job(job_id:int):
    """查询任务状态、Git 提交号、版本号 version 与发布起止时间，未知版本为 null。"""
    with transaction() as cur:
        cur.execute(JOB_SELECT + ' WHERE id=%s',(job_id,))
        row=cur.fetchone()
        if not row:
            raise HTTPException(404,'部署任务不存在')
        return row


def _stop_locked_job(cur, row):
    """在已加行锁的事务内处理部署停止状态流转，返回 (HTTP状态码, 响应体, 是否需触发异步中止)。"""
    job_id = row['id']
    project = row['project']
    state = row['state']
    if state == 'queued':
        cur.execute(
            "UPDATE frontend_deploy_jobs SET state='stopped',active_project=NULL,finished_at=NOW() WHERE id=%s",
            (job_id,),
        )
        cur.execute(
            'INSERT INTO frontend_deploy_logs(job_id,line) VALUES(%s,%s)',
            (job_id, '用户已手动停止排队中的部署任务'),
        )
        return 200, {'job_id': job_id, 'project': project, 'state': 'stopped', 'already_stopped': False}, False
    if state == 'running':
        cur.execute("UPDATE frontend_deploy_jobs SET state='stopping' WHERE id=%s", (job_id,))
        cur.execute(
            'INSERT INTO frontend_deploy_logs(job_id,line) VALUES(%s,%s)',
            (job_id, '收到停止部署请求，正在中止构建并清理残留'),
        )
        return 202, {'job_id': job_id, 'project': project, 'state': 'stopping', 'already_stopped': False}, True
    if state == 'stopping':
        return 202, {'job_id': job_id, 'project': project, 'state': 'stopping', 'already_stopped': False}, True
    if state == 'stopped':
        return 200, {'job_id': job_id, 'project': project, 'state': 'stopped', 'already_stopped': True}, False
    raise HTTPException(409, '已完成的部署任务无法停止')


@router.post('/jobs/{job_id}/stop', status_code=202)
def stop_job(job_id: int, response: Response):
    """停止指定部署任务：排队中立即转为 stopped 并释放项目锁，运行中转为 stopping 并异步中止构建与清理残留。"""
    with transaction() as cur:
        cur.execute('SELECT id,project,state FROM frontend_deploy_jobs WHERE id=%s FOR UPDATE', (job_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, '部署任务不存在')
        status_code, payload, need_abort = _stop_locked_job(cur, row)
    if need_abort:
        ACTIVE_JOBS.trigger_abort(payload['job_id'], payload['project'])
    response.status_code = status_code
    return payload


@router.post('/projects/{project}/stop', status_code=202)
def stop_project_job(project: Project, response: Response):
    """停止指定项目当前正在排队或构建中的活动部署任务；无进行中任务返回 409。"""
    with transaction() as cur:
        cur.execute('SELECT id,project,state FROM frontend_deploy_jobs WHERE active_project=%s FOR UPDATE', (project,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(409, '该项目当前没有进行中的部署任务')
        status_code, payload, need_abort = _stop_locked_job(cur, row)
    if need_abort:
        ACTIVE_JOBS.trigger_abort(payload['job_id'], payload['project'])
    response.status_code = status_code
    return payload


@router.delete('/jobs/{job_id}')
def delete_job(job_id:int):
    """删除单条已结束（succeeded/failed/stopped）的部署任务及其全部构建日志；排队、构建或停止中返回 409。"""
    with transaction() as cur:
        cur.execute('SELECT state FROM frontend_deploy_jobs WHERE id=%s FOR UPDATE',(job_id,))
        row=cur.fetchone()
        if not row:
            raise HTTPException(404,'部署任务不存在')
        if row['state'] in ACTIVE_STATES:
            raise HTTPException(409,'进行中的部署任务不可删除')
        cur.execute('DELETE FROM frontend_deploy_logs WHERE job_id=%s',(job_id,))
        deleted_logs=cur.rowcount
        cur.execute('DELETE FROM frontend_deploy_jobs WHERE id=%s',(job_id,))
        return {'deleted_job_id':job_id,'deleted_logs':deleted_logs}


@router.delete('/jobs')
def clear_jobs(project: Project):
    """清空指定项目所有已结束（succeeded/failed/stopped）的部署记录与构建日志，保留进行中任务。"""
    with transaction() as cur:
        cur.execute("SELECT id FROM frontend_deploy_jobs WHERE project=%s AND state IN ('succeeded','failed','stopped') FOR UPDATE",(project,))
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
        row=cur.fetchone()
        if not row:
            return 'stopped',[]
        state=row['state']
        cur.execute('SELECT id,line FROM frontend_deploy_logs WHERE job_id=%s AND id>%s ORDER BY id LIMIT 100',(job_id,after))
        return state,cur.fetchall()


@router.get('/jobs/{job_id}/stream')
async def stream(job_id:int,after:int=Query(0,ge=0),last_event_id:int=Header(0,ge=0)):
    """SSE 订阅 log 和 done 事件，按 after 或 Last-Event-ID 续读，任务进入终态（succeeded/failed/stopped）后关闭。"""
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
                if state in TERMINAL_STATES:
                    yield 'event: done\ndata: '+json.dumps({'state':state})+'\n\n'
                    return
                yield ': keepalive\n\n'
                await asyncio.sleep(1)
    return StreamingResponse(frames(),media_type='text/event-stream',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
