"""本机 IndexTTS 服务，固定音色档案与共享模型分开保存。"""
import io
import json
import os
import asyncio
import socket
import urllib.request
from urllib.parse import urlsplit
from concurrent.futures import ThreadPoolExecutor
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from voice_style import spoken_reply
import soundfile as sf
from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field

ROOT = Path(os.environ.get('TTS_DIR') or Path(__file__).resolve().parents[3]/'语音合成')


def load_model():
    """在专属推理线程内导入 MLX 并创建离线模型。"""
    from mlx_indextts.generate_v2 import IndexTTSv2
    for name in ('gpt.safetensors','s2mel.safetensors','bigvgan.safetensors','vq2emb.safetensors',
                 'hf_cache/campplus_cn_common.bin','hf_cache/semantic_codec/model.safetensors',
                 'hf_cache/w2v-bert-2.0/model.safetensors'):
        if not (ROOT/'models'/name).is_file():
            raise RuntimeError(f'语音模型文件缺失：{name}')
    return IndexTTSv2(str(ROOT/'models'))


def register_address():
    """使用到 110 的实际局域网路由确定本机地址并登记语音端口。"""
    base = os.getenv('APISERVER_URL','http://192.168.3.110:8110').rstrip('/')
    target = urlsplit(base)
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as probe:
        probe.connect((target.hostname,target.port or 80))
        ip = probe.getsockname()[0]
    req = urllib.request.Request(base+'/voice/registration',method='PUT',
        data=json.dumps({'ip':ip,'port':8112}).encode(),headers={'Content-Type':'application/json'})
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req,timeout=5):
        pass


async def register_until_ready():
    """启动后登记，110 暂不可用时自动重试至成功。"""
    while True:
        try:
            await asyncio.to_thread(register_address)
            return
        except OSError:
            await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app):
    """保持模型加载与推理使用同一线程的 Metal 流，其他接口可并行响应。"""
    with ThreadPoolExecutor(max_workers=1) as pool:
        app.state.pool = pool
        app.state.model = await asyncio.get_running_loop().run_in_executor(pool,load_model)
        registration = asyncio.create_task(register_until_ready())
        try:
            yield
        finally:
            registration.cancel()
            await asyncio.gather(registration,return_exceptions=True)

app = FastAPI(title='Mac 语音合成 AI',lifespan=lifespan)


class Speech(BaseModel):
    text: str = Field(min_length=1,max_length=2000)
    voice_id: str = Field(default='jarvis',pattern=r'^[A-Za-z0-9_-]+$')


@app.get('/voice/health/ready')
def ready():
    """返回已加载的语音服务状态。"""
    return {'service':'mac-tts','ready':True}


@app.get('/voice/profiles')
def voices():
    """列出可用音色档案。"""
    return [json.loads(p.read_text()) for p in sorted((ROOT/'profiles').glob('*/profile.json'))]


@app.post('/voice/speech')
async def speech(body:Speech):
    """以指定音色合成文本，返回单声道 WAV。"""
    folder = ROOT/'profiles'/body.voice_id
    if not (folder/'profile.json').is_file():
        raise HTTPException(404,'音色不存在')
    if not body.text.strip():
        raise HTTPException(422,'文本为空')
    def synthesize():
        """在模型线程复用或生成音色特征并合成音频。"""
        speaker = folder/'speaker.npz'
        if not speaker.is_file():
            with tempfile.TemporaryDirectory(dir=folder) as tmp:
                staging = Path(tmp)/'speaker.npz'
                app.state.model.save_speaker(str(folder/'reference.wav'),str(staging))
                staging.replace(speaker)
        return app.state.model.generate(text=spoken_reply(body.text),reference_audio=str(speaker))
    audio = await asyncio.get_running_loop().run_in_executor(app.state.pool,synthesize)
    buf = io.BytesIO()
    sf.write(buf,audio,22050,format='WAV')
    return Response(buf.getvalue(),media_type='audio/wav')
