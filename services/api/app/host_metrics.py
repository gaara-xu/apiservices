"""提供 Linux 宿主机的实时资源读数。"""
import asyncio
import json
import os
import shutil
from fastapi.responses import StreamingResponse
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Response

router = APIRouter(tags=['Linux 监控'])


def cpu_sample():
    """读取所有 CPU 的累计时间，排除重复计入的 guest 时间。"""
    with open('/proc/stat') as stream:
        values = list(map(int, stream.readline().split()[1:9]))
    return sum(values), values[3] + values[4]


def disk_sample():
    """读取主分区磁盘占用，优先 /home，其次根分区 /。"""
    mount = '/home' if os.path.isdir('/home') else '/'
    usage = shutil.disk_usage(mount)
    percent = round(100 * usage.used / usage.total, 1) if usage.total else 0.0
    return {
        'disk_mount': mount,
        'disk_total_bytes': usage.total,
        'disk_used_bytes': usage.used,
        'disk_available_bytes': usage.free,
        'disk_percent': percent,
    }


def metrics_snapshot(previous, current):
    """根据两次 CPU 计数、当前内存与磁盘占用生成指标。"""
    total, idle = previous
    end, end_idle = current
    with open('/proc/meminfo') as stream:
        memory = {key: int(value.split()[0]) * 1024 for key, value in
                  (line.split(':', 1) for line in stream) if key in ('MemTotal', 'MemAvailable')}
    capacity = memory['MemTotal']
    available = memory['MemAvailable']
    busy = 100 * (1 - (end_idle - idle) / (end - total))
    return {'cpu_percent': round(max(0, min(100, busy)), 1),
            'memory_total_bytes': capacity, 'memory_available_bytes': available,
            'memory_used_bytes': capacity - available,
            'memory_percent': round(100 * (capacity - available) / capacity, 1),
            **disk_sample(),
            'sampled_at': datetime.now(timezone.utc).isoformat()}


@router.get('/api/v1/system/metrics')
async def host_metrics(response: Response):
    """GET 查询 110 宿主机 CPU 使用率（约半秒采样）、内存及主分区磁盘的总量、已用、可用字节数与使用率。"""
    response.headers['Cache-Control'] = 'no-store'
    try:
        total, idle = cpu_sample()
        await asyncio.sleep(0.5)
        end, end_idle = cpu_sample()
        return metrics_snapshot((total, idle), (end, end_idle))
    except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError):
        raise HTTPException(503, '暂时无法读取宿主机指标') from None


subscribers = set()
sampler = None


async def publish_metrics():
    """每秒采样一次并广播，每个连接仅缓存最新一帧。"""
    previous = None
    while True:
        try:
            current = cpu_sample()
            if previous is not None:
                frame = 'data: ' + json.dumps(metrics_snapshot(previous, current)) + '\n\n'
                for queue in subscribers:
                    if queue.full():
                        queue.get_nowait()
                    queue.put_nowait(frame)
            previous = current
        except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError):
            previous = None
        await asyncio.sleep(1)


async def metric_events():
    """注册当前连接，在最后一个订阅者断开时取消采样。"""
    global sampler
    queue = asyncio.Queue(maxsize=1)
    subscribers.add(queue)
    if sampler is None:
        sampler = asyncio.create_task(publish_metrics())
    try:
        yield ': connected\n\n'
        while True:
            yield await queue.get()
    finally:
        subscribers.remove(queue)
        if not subscribers:
            sampler.cancel()
            sampler = None


@router.get('/api/v1/system/metrics/stream', response_class=StreamingResponse,
            responses={200: {'content': {'text/event-stream': {}}}})
async def host_metrics_stream():
    """用 EventSource 订阅，onmessage 中 JSON.parse(event.data) 读取与单次查询相同的 CPU、内存和磁盘占用字段，每秒更新；离开页面时调用 close()。"""
    return StreamingResponse(metric_events(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})
