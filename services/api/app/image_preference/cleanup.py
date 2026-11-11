"""直接清理原图，保留已有模型与特征记录，历史喜好继续参与后续调整。"""
import hashlib
import json
import math
from fastapi import APIRouter, HTTPException
import httpx
from ..db import connect, audit
from . import service

router = APIRouter(prefix='/api/v1/image-preference', tags=['样本清理'])


@router.get('/learning-mode')
def learning_mode():
    """数据库没有成功发布的训练记录时显示初始化学习，已学习环境隐藏手动入口。"""
    with connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS amount FROM image_ai_runs WHERE kind='train' AND state='completed' AND model_version IS NOT NULL")
        initialized = cur.fetchone()['amount'] > 0
    return {'show_learning':not initialized}


@router.post('/cleanup-notlike', status_code=202)
def cleanup_notlike():
    """快速提交整批清理到共用队列，已有未完成批次直接返回，不在请求内删图。"""
    import uuid
    from ..background import submit
    root=service.folder_config()['notlike']
    with connect() as conn,conn.cursor() as cur:
        cur.execute("SELECT GET_LOCK('apiserver_cleanup_submit',2) AS acquired")
        if cur.fetchone()['acquired']!=1:raise HTTPException(409,'清理任务正在提交')
        try:
            cur.execute("SELECT group_id FROM background_jobs WHERE kind='image.cleanup' AND state IN ('pending','running') ORDER BY created_at LIMIT 1")
            existing=cur.fetchone()
            if existing:return {'group_id':existing['group_id'],'already_queued':True}
            cur.execute("SELECT id FROM image_items WHERE folder='notlike' AND root_path=%s AND state IN ('notlike','archived') ORDER BY updated_at,id",(str(root),))
            candidates=cur.fetchall()
            if not candidates:return {'group_id':None,'total':0}
            group_id=str(uuid.uuid4())
            for row in candidates:submit(cur,'image.cleanup',{'image_id':row['id'],'root':str(root)},group_id)
            conn.commit()
            return {'group_id':group_id,'total':len(candidates)}
        finally:
            cur.execute("SELECT RELEASE_LOCK('apiserver_cleanup_submit')")


def delete_image(payload):
    """直接删除指定分类的原图，保留既有模型与特征，不等待学习或补做归档。"""
    from ..background import RetryTask
    folder=payload.get('folder','notlike')
    if folder not in ('like','notlike'):raise ValueError('不支持的清理目录')
    try:
        with service.locked_connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT * FROM image_items WHERE id=%s',(payload['image_id'],));row=cur.fetchone()
            if not row or row['folder']!=folder or row['root_path']!=payload['root']:
                return {'status':'skipped','reason':'图片已移出本次删除目录'}
            path=service.safe_path(row['root_path'],row['relative_path'])
            path.unlink(missing_ok=True)
            cur.execute("UPDATE image_items SET state='archived' WHERE id=%s",(row['id'],))
            audit(cur,service.SERVICE,'image',row['id'],'delete_original',row,{'direct':True,'existing_features_unchanged':True});conn.commit()
        return {'status':'deleted','name':row['relative_path']}
    except HTTPException as exc:
        if exc.status_code==423:raise RetryTask('等待图片移动完成') from exc
        raise


@router.post('/discard-unreviewed',status_code=202)
def discard_unreviewed(source: str):
    """按AI来源快照提交未复核删除任务，不创建人工标签或学习请求。"""
    import uuid
    from ..background import submit
    if source not in ('ai_like','ai_notlike'):raise HTTPException(422,'请选择AI喜欢或AI不喜欢')
    root=service.folder_config()[source];group=str(uuid.uuid4())
    with connect() as conn,conn.cursor() as cur:
        cur.execute('SELECT id,size_bytes,mtime_ns FROM image_items WHERE folder=%s AND state=%s AND root_path=%s',(source,source,str(root)))
        rows=cur.fetchall()
        for row in rows:submit(cur,'image.discard',dict(row,folder=source,root=str(root)),group)
        conn.commit()
    return {'group_id':group if rows else None,'total':len(rows)}


def discard_image(payload):
    """锁内复查来源及文件身份，只删除快照中仍未复核的原图并审计。"""
    from ..background import RetryTask
    try:
        with service.locked_connection() as conn,conn.cursor() as cur:
            cur.execute('SELECT * FROM image_items WHERE id=%s',(payload['id'],));row=cur.fetchone()
            if not row or row['folder']!=payload['folder'] or row['state']!=payload['folder'] or row['root_path']!=payload['root']:
                return {'status':'skipped','reason':'图片已复核或目录变化'}
            path=service.safe_path(row['root_path'],row['relative_path'])
            if path.exists():
                stat=path.stat()
                if (stat.st_size,stat.st_mtime_ns)!=(payload['size_bytes'],payload['mtime_ns']):return {'status':'skipped','reason':'图片已变化'}
                path.unlink()
            cur.execute("UPDATE image_items SET state='missing' WHERE id=%s",(row['id'],))
            audit(cur,service.SERVICE,'image',row['id'],'discard_unreviewed',row,{'deleted':True});conn.commit()
        return {'status':'deleted'}
    except HTTPException as exc:
        if exc.status_code==423:raise RetryTask('等待复核操作完成') from exc
        raise


from ..background import register
register('image.discard',discard_image)
