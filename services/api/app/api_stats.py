"""按北京时间统计匹配业务路由的 HTTP 接口访问次数，支持查看零访问接口。"""
import asyncio
from datetime import date, datetime, timedelta, timezone
import logging
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.routing import APIRoute
from starlette.routing import Match

from .db import connect

router = APIRouter(prefix='/stats/api', tags=['接口访问统计'])

BEIJING_TZ = timezone(timedelta(hours=8))
_last_warn_at = 0.0


def beijing_today() -> date:
    """返回当前北京时间日期。"""
    return datetime.now(BEIJING_TZ).date()


def registered_apis(app) -> list[tuple[str, str]]:
    """收集应用内所有纳入接口规范的 HTTP (method, path) 路由模板。"""
    seen: set[tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        for method in (route.methods or ()):
            upper = method.upper()
            if upper in ('HEAD', 'OPTIONS'):
                continue
            seen.add((upper, route.path))
    return sorted(seen)


def match_business_route(app, scope) -> tuple[str, str] | None:
    """将当前 HTTP 请求匹配到对应的业务 APIRoute 路由模板，未匹配返回 None。"""
    method = str(scope.get('method') or '').upper()
    if not method or method in ('HEAD', 'OPTIONS'):
        return None
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        match, _ = route.matches(scope)
        if match == Match.FULL:
            return method, route.path
    return None


def record_visit(method: str, path: str, stat_date: date | None = None) -> None:
    """向 MySQL api_visit 表原子累加访问次数；失败时降级记录告警，不阻塞主业务。"""
    global _last_warn_at
    day = stat_date or beijing_today()
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute(
                'INSERT INTO api_visit(stat_date, method, path, count) VALUES(%s, %s, %s, 1) '
                'ON DUPLICATE KEY UPDATE count = count + 1',
                (day.isoformat(), method, path),
            )
            conn.commit()
    except Exception:
        now = time.monotonic()
        if now - _last_warn_at >= 60:
            _last_warn_at = now
            logging.exception('记录接口访问统计失败: %s %s', method, path)


async def api_visit_middleware(request: Request, call_next):
    """请求进入处理链时立即对匹配业务路由的请求计数一次。"""
    matched = match_business_route(request.app, request.scope)
    if matched:
        method, path = matched
        await asyncio.to_thread(record_visit, method, path)
    return await call_next(request)


def parse_date_param(raw: str | None, name: str) -> date | None:
    """校验 yyyy-MM-dd 日期参数，合法年份范围为 1000–9999，非法返回 HTTP 400。"""
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if len(text) != 10:
        raise HTTPException(400, f'参数 {name} 日期格式无效，应为 yyyy-MM-dd')
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        raise HTTPException(400, f'参数 {name} 日期无效') from None
    if not (1000 <= parsed.year <= 9999):
        raise HTTPException(400, f'参数 {name} 年份超出 1000–9999 范围')
    return parsed


def resolve_range(start_raw: str | None, end_raw: str | None) -> tuple[date, date]:
    """解析起止日期，默认近 7 天（含北京今天）；起止倒置返回 HTTP 400。"""
    end = parse_date_param(end_raw, 'endDate') or beijing_today()
    start = parse_date_param(start_raw, 'startDate') or (end - timedelta(days=6))
    if start > end:
        raise HTTPException(400, 'startDate 不能晚于 endDate')
    return start, end


def normalize_filters(method: str | None, path: str | None) -> tuple[str | None, str | None]:
    """规范化 method（转大写）与 path（精确区分大小写）。"""
    m = method.strip().upper() if method and method.strip() else None
    p = path if path and path.strip() else None
    return m, p


def query_counts_by_route(start: date, end: date, method: str | None, path: str | None) -> dict[tuple[str, str], int]:
    """查询区间内按 (method, path) 聚合的访问次数。"""
    clauses = ['stat_date >= %s', 'stat_date <= %s']
    params: list = [start.isoformat(), end.isoformat()]
    if method:
        clauses.append('method = %s')
        params.append(method)
    if path:
        clauses.append('path = %s')
        params.append(path)
    sql = f"SELECT method, path, SUM(count) AS total FROM api_visit WHERE {' AND '.join(clauses)} GROUP BY method, path"
    with connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    return {(row['method'], row['path']): int(row['total']) for row in rows}


def query_counts_by_day(start: date, end: date, method: str | None, path: str | None) -> dict[str, int]:
    """查询区间内按自然日聚合的访问次数。"""
    clauses = ['stat_date >= %s', 'stat_date <= %s']
    params: list = [start.isoformat(), end.isoformat()]
    if method:
        clauses.append('method = %s')
        params.append(method)
    if path:
        clauses.append('path = %s')
        params.append(path)
    sql = f"SELECT stat_date, SUM(count) AS total FROM api_visit WHERE {' AND '.join(clauses)} GROUP BY stat_date"
    with connect() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    result: dict[str, int] = {}
    for row in rows:
        day = row['stat_date']
        key = day.isoformat() if hasattr(day, 'isoformat') else str(day)
        result[key] = int(row['total'])
    return result


def filter_registered(apis: list[tuple[str, str]], method: str | None, path: str | None) -> list[tuple[str, str]]:
    """按 method 与 path 过滤已注册业务路由列表。"""
    return [
        (m, p) for m, p in apis
        if (not method or m == method) and (not path or p == path)
    ]


@router.get('/overview')
def api_overview(
    request: Request,
    startDate: str | None = None,
    endDate: str | None = None,
    method: str | None = None,
    path: str | None = None,
):
    """查询指定日期区间内的总调用次数、有访问接口数、已注册接口总数及零访问接口数。"""
    start, end = resolve_range(startDate, endDate)
    m, p = normalize_filters(method, path)
    counts = query_counts_by_route(start, end, m, p)
    reg = filter_registered(registered_apis(request.app), m, p)
    total_count = sum(counts.values())
    api_count = sum(1 for v in counts.values() if v > 0)
    zero_count = sum(1 for key in reg if counts.get(key, 0) == 0)
    return {
        'startDate': start.isoformat(),
        'endDate': end.isoformat(),
        'totalCount': total_count,
        'apiCount': api_count,
        'totalApiCount': len(reg),
        'zeroApiCount': zero_count,
    }


@router.get('/ranking')
def api_ranking(
    request: Request,
    startDate: str | None = None,
    endDate: str | None = None,
    method: str | None = None,
    path: str | None = None,
    page: int = 1,
    size: int = 20,
    includeZero: bool = True,
    onlyZero: bool = False,
):
    """查询接口调用排行；默认包含 0 访问接口（includeZero=true），支持 onlyZero=true 仅看零访问接口。"""
    if page < 1 or not (1 <= size <= 100):
        raise HTTPException(400, '分页参数无效：page 须 >= 1，size 须在 1–100 之间')
    start, end = resolve_range(startDate, endDate)
    m, p = normalize_filters(method, path)
    counts = query_counts_by_route(start, end, m, p)
    merged: dict[tuple[str, str], int] = dict(counts)
    if includeZero or onlyZero:
        for key in filter_registered(registered_apis(request.app), m, p):
            merged.setdefault(key, 0)
    items = [
        {'method': rm, 'path': rp, 'count': cnt}
        for (rm, rp), cnt in merged.items()
        if (cnt == 0 if onlyZero else (includeZero or cnt > 0))
    ]
    items.sort(key=lambda item: (-item['count'], item['method'], item['path']))
    offset = (page - 1) * size
    return items[offset:offset + size]


@router.get('/trend')
def api_trend(
    startDate: str | None = None,
    endDate: str | None = None,
    method: str | None = None,
    path: str | None = None,
):
    """查询指定日期区间内每日调用次数趋势，自动补齐零访问日期。"""
    start, end = resolve_range(startDate, endDate)
    m, p = normalize_filters(method, path)
    day_counts = query_counts_by_day(start, end, m, p)
    result = []
    cur_day = start
    while cur_day <= end:
        key = cur_day.isoformat()
        result.append({'date': key, 'count': day_counts.get(key, 0)})
        cur_day += timedelta(days=1)
    return result
