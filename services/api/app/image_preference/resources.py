"""图片资源目录列表与独立清空操作。"""
import uuid
from fastapi import APIRouter,HTTPException
from ..db import connect
from ..background import submit
from . import service
router=APIRouter(prefix='/api/v1/image-preference/resources',tags=['资源管理'])
LABELS={'all':'全部图片','good':'初始喜欢样本','like':'喜欢图片','notlike':'不喜欢图片','very_notlike':'很不喜欢图片','ai_like':'AI喜欢 · 未复核','ai_notlike':'AI不喜欢 · 未复核'}

@router.get('')
def folders():
    """按配置目录及有效索引返回名称和图片数量，不触发学习。"""
    roots=service.folder_config();result=[]
    with connect() as conn,conn.cursor() as cur:
        for key,root in roots.items():
            cur.execute('SELECT COUNT(*) AS amount FROM image_items WHERE folder=%s AND root_path=%s AND state=%s',(key,str(root),service.STATES[key]))
            result.append({'key':key,'name':root.name,'label':LABELS.get(key,key),'count':cur.fetchone()['amount']})
    return {'folders':result}

@router.post('/{folder}/clear',status_code=202)
def clear_folder(folder:str):
    """快照提交所选目录原图清空，保留目录、模型、既有特征和标签。"""
    if folder not in service.STATES:raise HTTPException(422,'未知图片目录')
    root=service.folder_config()[folder];group=str(uuid.uuid4())
    with connect() as conn,conn.cursor() as cur:
        cur.execute('SELECT id FROM image_items WHERE folder=%s AND root_path=%s AND state=%s',(folder,str(root),service.STATES[folder]))
        rows=cur.fetchall()
        for row in rows:submit(cur,'image.cleanup',{'image_id':row['id'],'root':str(root),'folder':folder},group)
        conn.commit()
    return {'group_id':group if rows else None,'total':len(rows)}
