"""同一条 SSE 分别推送主机指标和米家加湿器快照。"""
import asyncio
import json
from contextlib import aclosing
from anyio import CancelScope
from datetime import datetime, timezone

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException
from pymysql import MySQLError
from fastapi import HTTPException

from .host_metrics import metric_events
from .humidifier import ENTITY, WATER_ENTITY, authorization

router = APIRouter(tags=['实时看板'])
PREFIX = 'sensor.xiaomi_cn_2091476279_p1200_'
WATER_STATUS = PREFIX + 'water_status_p_6_2'
DRY = PREFIX + 'fan_dry_time_p_6_4'
IDS = {ENTITY, WATER_ENTITY, WATER_STATUS, DRY}
listeners = set()
worker = None
latest = None
drying_active = None


def value(row):
    """将实体未知或离线的读数转为空值。"""
    state = row.get('state')
    return None if state in (None, 'unknown', 'unavailable') else state


def number(row):
    """解析设备数值，缺失时保留未知状态。"""
    try:
        return float(value(row))
    except (ValueError, TypeError):
        return None


def snapshot(states, now=None):
    """按本轮关机或缺水时间过滤旧倒计时，允许同一批上报的实体先后到达。"""
    device, water, level, dry = (states.get(k, {}) for k in (ENTITY, WATER_STATUS, WATER_ENTITY, DRY))
    power, water_state = value(device), value(water)
    low = None if water_state is None else water_state == 'Low-water'
    attrs = device.get('attributes', {})
    minutes = number(dry)
    trigger = device if power == 'off' else water
    eligible = power == 'off' or (power == 'on' and low and attrs.get('action') != 'humidifying')
    if eligible and dry.get('last_changed') and trigger.get('last_changed'):
        since = max(trigger['last_changed'], device['last_changed'])
        dry_start = datetime.fromisoformat(dry['last_changed'].replace('Z', '+00:00'))
        # 实测首条倒计时比关机早约 5 毫秒，允许两秒的上报乱序。
        if (datetime.fromisoformat(since.replace('Z', '+00:00')) - dry_start).total_seconds() > 2:
            minutes = None
    else:
        minutes = None
    # 使用实体实际报告时间，重连读到旧快照时也能识别过期数据。
    now = now or datetime.now(timezone.utc)
    stamps = [row.get('last_reported') or row.get('last_updated') for row in (device, water, level, dry)]
    reports = [datetime.fromisoformat(ts.replace('Z', '+00:00')) for ts in stamps if ts]
    stale = bool(reports and (now - max(reports)).total_seconds() >= 300)
    if minutes and minutes > 0 and dry.get('last_changed'):
        dry_time = datetime.fromisoformat(dry['last_changed'].replace('Z', '+00:00'))
        stale |= (now - dry_time).total_seconds() >= 150
    if stale:
        minutes = None
    if power not in ('on', 'off'):
        return dict(available=False, stale=stale, state=None, action=None, mode=None,
                    current_humidity=None, target_humidity=None, water_level=None,
                    water_level_unit=None, low_water=None, drying_minutes=None,
                    last_reported=device.get('last_reported') or device.get('last_updated'))
    return dict(stale=stale, available=True, state=power, action=attrs.get('action'),
                mode=attrs.get('mode'), current_humidity=attrs.get('current_humidity'),
                target_humidity=attrs.get('humidity'), water_level=number(level),
                water_level_unit=level.get('attributes', {}).get('unit_of_measurement'),
                low_water=low, drying_minutes=minutes if minutes and minutes > 0 else None,
                last_reported=device.get('last_reported') or device.get('last_updated'))


def publish(data, raw_minutes=None):
    """仅在进入烘干时播报一次，离线、读数过期及缺水变化均不重复触发。"""
    global latest, drying_active
    if latest != data:
        latest = data
        for event in listeners:
            event.set()
    if not data['available']:
        return
    if drying_active is None:
        # 初次连接时只建立基线，避免在烘干途中打开页面触发补播。
        if raw_minutes is not None:
            drying_active = raw_minutes > 0 and data['action'] != 'humidifying'
        return
    if data['stale']:
        return
    if data['drying_minutes']:
        entering = drying_active is False
        drying_active = True
        if entering:
            from .voice_maintenance import dispatch_voice_alert
            asyncio.create_task(asyncio.to_thread(
                dispatch_voice_alert, ['humidifier.drying', 'humidifier'], '加湿器已进入烘干模式'
            ))
    elif raw_minutes == 0 or (data['state'] == 'on' and data['action'] == 'humidifying' and not data['low_water']):
        drying_active = False


async def receive(ws):
    """读取带超时的握手或初始化消息。"""
    return json.loads(await asyncio.wait_for(ws.recv(), 15))


async def subscribe():
    """先订阅再获取快照，同时传递原始倒计时以区分烘干结束和读数暂缺。"""
    headers = await asyncio.to_thread(authorization)
    async with connect('ws://127.0.0.1:8200/api/websocket', proxy=None, max_size=32*1024*1024) as ws:
        await receive(ws)
        await ws.send(json.dumps({'type':'auth','access_token':headers['Authorization'][7:]}))
        if (await receive(ws))['type'] != 'auth_ok':
            raise ValueError('认证失败')
        await ws.send(json.dumps({'id':1,'type':'subscribe_events','event_type':'state_changed'}))
        if not (await receive(ws)).get('success'):
            raise ValueError('订阅失败')
        await ws.send(json.dumps({'id':2,'type':'get_states'}))
        while True:
            msg = await receive(ws)
            if msg.get('id') == 2:
                states = {r['entity_id']:r for r in msg['result'] if r['entity_id'] in IDS}
                break
        publish(snapshot(states), number(states.get(DRY, {})))
        tick = asyncio.get_running_loop().time() + 5
        while True:
            remaining = tick - asyncio.get_running_loop().time()
            if remaining <= 0:
                publish(snapshot(states), number(states.get(DRY, {})))
                tick = asyncio.get_running_loop().time() + 5
                continue
            try:
                raw = await asyncio.wait_for(ws.recv(), remaining)
            except asyncio.TimeoutError:
                continue
            data = json.loads(raw).get('event', {}).get('data', {})
            if data.get('entity_id') in IDS:
                states[data['entity_id']] = data.get('new_state') or {}
                publish(snapshot(states), number(states.get(DRY, {})))


async def monitor():
    """在家庭自动化连接中断后发布离线状态并重新订阅。"""
    while True:
        try:
            await subscribe()
        except (OSError, asyncio.TimeoutError, WebSocketException, ValueError, KeyError, MySQLError, HTTPException):
            pass
        publish(snapshot({}))
        await asyncio.sleep(3)


def ensure_monitor():
    """只要存在看板连接或语音提醒订阅者，就确保加湿器状态监听在运行。"""
    global worker
    if worker is None or worker.done():
        worker = asyncio.create_task(monitor())


def maybe_stop_monitor():
    """仅在看板连接与语音提醒订阅者均为空时，才停止加湿器监听并重置烘干状态。"""
    global worker, latest, drying_active
    from .voice_maintenance import alert_subscribers
    if not listeners and not alert_subscribers:
        if worker is not None:
            worker.cancel()
        worker = latest = drying_active = None


async def frames():
    """复用主机采样及设备订阅，分别推送两类事件并在断线时释放资源。"""
    changed = asyncio.Event()
    listeners.add(changed)
    ensure_monitor()
    if latest is not None:
        changed.set()
    async with aclosing(metric_events()) as metrics:
        metric = asyncio.create_task(anext(metrics))
        device = asyncio.create_task(changed.wait())
        try:
            while True:
                ready, _ = await asyncio.wait([metric, device], return_when=asyncio.FIRST_COMPLETED)
                if device in ready:
                    changed.clear()
                    device = asyncio.create_task(changed.wait())
                    yield 'event: humidifier\ndata: '+json.dumps(latest)+'\n\n'
                if metric in ready:
                    frame = metric.result()
                    metric = asyncio.create_task(anext(metrics))
                    yield ('event: metrics\n' if frame.startswith('data:') else '') + frame
        finally:
            for task in (metric, device):
                task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(metric, device, return_exceptions=True)
            listeners.discard(changed)
            maybe_stop_monitor()


@router.get('/api/v1/dashboard/stream', response_class=StreamingResponse)
async def dashboard():
    """EventSource 单连接监听 metrics 和 humidifier 两类具名事件；设备事件为完整快照，drying_minutes 为正数时显示风干倒计时。"""
    return StreamingResponse(frames(), media_type='text/event-stream',
                             headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
