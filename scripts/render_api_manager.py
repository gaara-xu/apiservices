"""从两端的接口契约生成内网接口目录。"""
import json
import sys
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'services/api'))
from app.main import app


def describe(schema, spec):
    """展开请求参数类型、嵌套字段及可选值。"""
    if '$ref' in schema:
        return describe(spec['components']['schemas'][schema['$ref'].split('/')[-1]], spec)
    if 'enum' in schema:
        return ' | '.join(map(str, schema['enum']))
    if 'anyOf' in schema:
        return ' | '.join(describe(s, spec) for s in schema['anyOf'])
    if 'properties' in schema:
        return '{ '+', '.join(k+('' if k in schema.get('required', []) else '?')+': '+describe(v,spec) for k,v in schema['properties'].items())+' }'
    if 'items' in schema:
        return '['+describe(schema['items'],spec)+']'
    return schema.get('type','任意 JSON 值')


EXTERNAL = {
    '110 服务': {'/api/v1/service-addresses', '/api/v1/home-assistant/humidifier/status', '/api/v1/home-assistant/humidifier/turn-off', '/api/v1/home-assistant/humidifier/turn-on', '/api/v1/system/metrics', '/api/v1/system/metrics/stream', '/api/v1/system/vpn', '/api/v1/system/vpn/nodes', '/api/v1/system/vpn/restart', '/api/v1/system/vpn/off', '/api/v1/system/vpn/nodes/{node_key}/switch', '/api/v1/system/vpn/nodes/test-stream', '/api/v1/dashboard/stream'},
    'Mac 语音合成 AI': set(),
    'Mac AI': {'/api/v1/preference/match-rate', '/api/v1/preference/detect'},
}


def render(title, address, spec, external):
    """按调用对象列出服务接口、用途与调用方法。"""
    rows=[]
    grouped={'定时任务':[], '服务维护':[], 'Docker 管理':[], '语音服务':[], '音乐服务':[], '接口统计':[]}
    for path, methods in spec['paths'].items():
        if (title == '110 服务' and path.startswith('/voice/') and path != '/voice/registration' or path in EXTERNAL[title] or path.startswith(('/api/v1/home-assistant/air-conditioner/', '/api/v1/agent-chat/', '/api/v1/music/', '/task/', '/deploy/', '/docker/', '/stats/api/'))) != external:
            continue
        for method, op in methods.items():
            fields=[]
            for item in op.get('parameters',[]):
                schema=item['schema']; default='，默认 '+str(schema['default']) if 'default' in schema else ''
                fields.append(f"{item['in']} · {item['name']}（{describe(schema,spec)}，{'必填' if item.get('required') else '可选'}{default}）")
            for mime, body in op.get('requestBody',{}).get('content',{}).items():
                fields.append(mime+'  '+describe(body['schema'],spec))
            if path.endswith('/upload') or path.endswith('/jobs/{job_id}') and method=='post' and title=='Mac AI':
                fields.append('application/octet-stream · 请求体为图片原始字节')
            target = grouped['语音服务'] if path.startswith('/voice/') else grouped['音乐服务'] if path.startswith('/api/v1/music/') else grouped['接口统计'] if path.startswith('/stats/api/') else grouped['定时任务'] if path.startswith('/task/') else grouped['服务维护'] if path.startswith('/deploy/') else grouped['Docker 管理'] if path.startswith('/docker/') else rows
            target.append('<details><summary><b>'+method.upper()+'</b> <code>'+escape(path)+'</code></summary><p>'+escape(op.get('description') or op['summary'])+'</p><pre>'+escape('\n'.join(fields) or '直接请求，无需参数。')+'</pre></details>')
    if external and title == '110 服务':
        rows.append('<details><summary><b>WS</b> <code>/api/v1/agent-chat/rooms/{room_id}/bridge</code></summary><p>Mac 每群一个连接。收到 task 时按 id 去重执行，断线重连会收到原任务；收到 stop 时先终止对应任务。完成或确认停止后发送 {"type":"done","id":任务ID,"text":"回复"}，收到 ack 后结束。回复中可 @ 另一智能体，最多执行三跳。</p></details>')
    for name, entries in grouped.items():
        if entries:
            rows.append('<h3>'+name+'</h3>'+''.join(entries))
    if not rows:
        return ''
    return '<section><h2>'+title+'</h2><p>'+address+'</p>'+''.join(rows)+'</section>'

page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>apiManger · 接口目录</title><style>body{color:#e7edf5;background:#10151d;font:15px/1.6 system-ui;margin:auto;padding:24px;max-width:1080px}a,b{color:#89d7b5}section{margin:28px 0}details{background:#1b2531;border-bottom:1px solid #354353;padding:12px}summary{cursor:pointer;overflow-wrap:anywhere}b{display:inline-block;min-width:52px}pre{white-space:pre-wrap;overflow-wrap:anywhere;color:#b6cada}h2{margin-bottom:0}</style><a href="/image-preference">← 图片首页</a><h1>接口目录</h1>'''
services = [
    ('Mac 语音合成 AI', 'Mac 启动后登记地址，由 110 调用。', json.loads((ROOT/'services/mac-tts/openapi.json').read_text())),
    ('110 服务', '服务地址为 http://192.168.3.110:8110 。', app.openapi()),
    ('Mac AI', '使用 110 的 GET /api/v1/services/image-preference/settings/ai 返回的 value.mac_url 作为服务地址。', json.loads((ROOT/'services/mac-ai/openapi.json').read_text())),
]
for external, heading in [(True, '对外服务接口 · 供其他内网项目调用'), (False, '内部使用接口 · 页面、调度与运维')]:
    page += '<h2>' + heading + '</h2>'
    for title, address, spec in services:
        page += render(title, address, spec, external)
(ROOT/'services/api/app/static/apiManger.html').write_text(page+'</html>')
