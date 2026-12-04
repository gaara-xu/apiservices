"""110 语音网关，注册、合成缓存与挂载目录文件管理。"""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import wave

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from .voice_style import spoken_reply
from .db import connect
from .service_addresses import MacAddress, save_address

router = APIRouter(prefix='/voice', tags=['语音服务'])
ROOT = Path('/resources/voice')
FILE_ROUTE = '/files/{file_id}'


class Speech(BaseModel):
    text: str = Field(min_length=1,max_length=2000)
    voice_id: str = Field(default='jarvis',pattern=r'^[A-Za-z0-9_-]+$',max_length=128)


@router.put('/registration')
def register(body:MacAddress):
    """登记 Mac 语音服务 IP 与端口，供网关拼接 /voice 上下文。"""
    with connect() as db, db.cursor() as cur:
        save_address(cur,'mac-tts',str(body.ip))
        cur.execute("""INSERT INTO service_settings(service,setting_key,value)
                       VALUES('mac-tts','port',%s) ON DUPLICATE KEY UPDATE value=VALUES(value)""",(str(body.port),))
        db.commit()
    return {'registered':True}


def upstream(method, path, **kwargs):
    """从同一数据库快照解析 Mac 地址，直连其语音接口。"""
    with connect() as db, db.cursor() as cur:
        cur.execute("""SELECT ip_address,value AS port FROM service_ip_config
            JOIN service_settings ON service='mac-tts' AND setting_key='port'
            WHERE service_name='mac-tts'""")
        row=cur.fetchone()
    if not row:
        raise HTTPException(503,'Mac 语音服务尚未登记')
    try:
        with httpx.Client(trust_env=False,timeout=600,base_url=f"http://{row['ip_address']}:{int(row['port'])}/voice/") as client:
            response=client.request(method,path,**kwargs)
    except httpx.HTTPError:
        raise HTTPException(503,'Mac 语音服务连接失败') from None
    if response.is_error:
        raise HTTPException(response.status_code,'Mac 语音服务返回错误：'+response.text[:200])
    return response


@router.get('/profiles')
def profiles():
    """列出 Mac 当前可用音色。"""
    return upstream('GET','profiles').json()


@router.get('/health/ready')
def ready():
    """经注册地址实时检查 Mac 模型就绪状态。"""
    return upstream('GET','health/ready').json()


@contextmanager
def locked(file_id):
    """跨请求和进程串行处理同一音频的生成、发布和删除。"""
    with connect() as db, db.cursor() as cur:
        cur.execute('SELECT GET_LOCK(%s,600) AS ok',(file_id,))
        if cur.fetchone()['ok']!=1:
            raise HTTPException(503,'等待相同音频操作超时')
        try:
            yield db,cur
        finally:
            cur.execute('SELECT RELEASE_LOCK(%s)',(file_id,))


def path_for(file_id):
    """将合法缓存摘要映射到固定挂载目录。"""
    if len(file_id)!=64 or any(c not in '0123456789abcdef' for c in file_id):
        raise HTTPException(404,'音频不存在')
    return ROOT/(file_id+'.wav')


@router.post('/speech')
def generate(body:Speech):
    """按音色和文本复用音频；缺失时调用 Mac，写入挂载目录并返回下载地址。"""
    text=spoken_reply(body.text)
    if not text:
        raise HTTPException(422,'文本为空')
    key=hashlib.sha256(json.dumps([body.voice_id,text],ensure_ascii=False).encode()).hexdigest()
    path=path_for(key)
    response={'file_id':key,'url':'/voice/files/'+key+'/audio'}
    with locked(key) as (db,cur):
        cur.execute('SELECT size_bytes FROM voice_files WHERE file_id=%s',(key,))
        row=cur.fetchone()
        if row and path.is_file() and path.stat().st_size==row['size_bytes']:
            return dict(response,cached=True)
        data=upstream('POST','speech',json={'voice_id':body.voice_id,'text':body.text}).content
        try:
            with wave.open(io.BytesIO(data)) as wav:
                if not wav.getnframes() or len(wav.readframes(wav.getnframes()))!=wav.getnframes()*wav.getnchannels()*wav.getsampwidth():
                    raise ValueError()
        except (wave.Error,EOFError,ValueError):
            raise HTTPException(502,'Mac 返回的 WAV 文件无效') from None
        ROOT.mkdir(parents=True,exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=ROOT,delete=False) as f:
            temp=Path(f.name)
            try:
                f.write(data)
                f.flush()
                os.replace(temp,path)
            finally:
                temp.unlink(missing_ok=True)
        cur.execute("""INSERT INTO voice_files(file_id,voice_id,speech_text,size_bytes)
            VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE size_bytes=VALUES(size_bytes)""",
            (key,body.voice_id,text,len(data)))
        db.commit()
    return dict(response,cached=False)


@router.get('/files')
def files(limit:int=Query(50,ge=1,le=200),offset:int=Query(0,ge=0)):
    """分页列出音频标识、音色、原文、语言、时长、大小、播放地址、绑定服务与生成时间。"""
    from .voice_maintenance import detect_language, load_config
    with connect() as db, db.cursor() as cur:
        cur.execute('SELECT * FROM voice_files ORDER BY created_at DESC,file_id LIMIT %s OFFSET %s',(limit,offset))
        rows = cur.fetchall()
    bindings: dict[str, list[str]] = {}
    try:
        for svc in load_config().get('services', []):
            fid = str(svc.get('file_id') or '')
            if fid:
                bindings.setdefault(fid, []).append(str(svc.get('service') or ''))
    except Exception:
        pass
    for row in rows:
        fid = row['file_id']
        row['url'] = f'/voice/files/{fid}/audio'
        row['language'] = detect_language(str(row.get('speech_text') or ''))
        row['bound_services'] = bindings.get(fid, [])
        duration = None
        try:
            with wave.open(str(path_for(fid)), 'rb') as wav:
                rate = wav.getframerate()
                if rate:
                    duration = round(wav.getnframes() / rate, 2)
        except Exception:
            pass
        row['duration_seconds'] = duration
    return rows


@router.get(FILE_ROUTE+'/audio')
def audio(file_id:str):
    """按文件标识读取已落盘 WAV，支持内联播放或保存。"""
    try:
        stream=path_for(file_id).open('rb')
    except FileNotFoundError:
        raise HTTPException(404,'音频不存在') from None
    def chunks():
        """以固定大小读取已打开的文件。"""
        with stream:
            while chunk:=stream.read(65536):
                yield chunk
    return StreamingResponse(chunks(),media_type='audio/wav',headers={'Content-Length':str(os.fstat(stream.fileno()).st_size)})


@router.delete(FILE_ROUTE)
def delete(file_id:str):
    """删除指定音频及其缓存记录，下一次相同请求重新合成。"""
    path=path_for(file_id)
    with locked(file_id) as (db,cur):
        cur.execute('DELETE FROM voice_files WHERE file_id=%s',(file_id,))
        if not cur.rowcount and not path.exists():
            raise HTTPException(404,'音频不存在')
        path.unlink(missing_ok=True)
        db.commit()
    return {'deleted':file_id}
