"""图片目录后台打包；下载与删除分离，确认仅释放临时文件。"""
import hashlib
import json
import uuid
import zipfile
from pathlib import Path
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel
from typing import Literal
from ..db import connect
from ..background import submit, register
from . import service

router=APIRouter(prefix='/api/v1/image-preference/downloads',tags=['图片目录下载'])

class DownloadOptions(BaseModel):
    folder: Literal['all','good','like','notlike','ai_like','ai_notlike']='like'


def archive_path(identifier):
    """将打包文件限制在资源挂载目录下，以任务UUID命名。"""
    return Path('/resources/tmp/like-downloads')/(str(uuid.UUID(identifier))+'.zip')


def get_job(identifier):
    """读取持久化下载任务及其结果，拒绝其他队列任务。"""
    with connect() as conn,conn.cursor() as cur:
        cur.execute("SELECT * FROM background_jobs WHERE id=%s AND kind='image.download'",(identifier,))
        row=cur.fetchone()
    if not row:raise HTTPException(404,'下载任务不存在')
    for key in ('payload','result'):
        if isinstance(row[key],str):row[key]=json.loads(row[key])
    return row


@router.post('',status_code=202)
def create_download(body:DownloadOptions):
    """提交指定图片目录打包，扫描及文件读取均由持久后台队列完成。"""
    identifier=str(uuid.uuid4())
    with connect() as conn,conn.cursor() as cur:
        submit(cur,'image.download',{'id':identifier,'folder':body.folder},identifier,identifier)
        conn.commit()
    return {'id':identifier}


def pack_images(payload):
    """逐文件写入ZIP并记录哈希快照，失败清理半成品，完成后原子发布。"""
    service.scan()
    folder=payload.get('folder','like')
    root=service.folder_config()[folder]
    with connect() as conn,conn.cursor() as cur:
        cur.execute("SELECT * FROM image_items WHERE folder=%s AND state=%s AND root_path=%s ORDER BY relative_path",(folder,service.STATES[folder],str(root)))
        rows=cur.fetchall()
    if not rows:raise ValueError('此目录没有可下载图片')
    path=archive_path(payload['id']);path.parent.mkdir(parents=True,exist_ok=True)
    temporary=path.with_suffix('.tmp');manifest=[]
    try:
        with zipfile.ZipFile(temporary,'w',compression=zipfile.ZIP_STORED,allowZip64=True) as archive:
            for row in rows:
                source=service.safe_path(root,row['relative_path']);digest=hashlib.sha256()
                with source.open('rb') as incoming,archive.open(row['relative_path'],'w',force_zip64=True) as outgoing:
                    for chunk in iter(lambda:incoming.read(1024*1024),b''):
                        outgoing.write(chunk);digest.update(chunk)
                manifest.append({'image_id':row['id'],'root':str(root),'folder':folder,'expected_sha256':digest.hexdigest()})
        temporary.replace(path)
    finally:temporary.unlink(missing_ok=True)
    return {'total':len(manifest),'manifest':manifest}


@router.get('/{identifier}')
def download_status(identifier:str):
    """返回打包状态及数量，不向页面发送整份内部文件清单。"""
    row=get_job(identifier)
    return {'id':identifier,'state':row['state'],'error':row['error'],'total':(row['result'] or {}).get('total',0),'folder':row['payload'].get('folder','like')}


@router.get('/{identifier}/file')
def download_file(identifier:str):
    """传输完成的ZIP；请求或连接结束不会自动删除源图片。"""
    row=get_job(identifier)
    if row['state']!='completed':raise HTTPException(409,'打包尚未完成')
    path=archive_path(identifier)
    if not path.exists():raise HTTPException(410,'下载包已释放')
    return FileResponse(path,media_type='application/zip',filename=row['payload'].get('folder','like')+'Images.zip')


@router.post('/{identifier}/confirm')
def confirm_download(identifier:str):
    """用户确认保存后仅释放临时ZIP，旧任务也不再触发删除。"""
    row=get_job(identifier)
    if row['state']!='completed':raise HTTPException(409,'打包尚未完成')
    archive_path(identifier).unlink(missing_ok=True)
    return {'group_id':identifier,'deletion_queued':False}

register('image.download',pack_images)
