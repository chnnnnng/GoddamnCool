"""反滥用：滑动窗口频率 + 多地网络检测，命中即临时封禁。

判定信号（任一命中即封禁，默认 6 小时，可由管理员在线调整）：

1. 高价请求频率：取流（/stream）、Stremio 搜索、网页搜索/解析/转存等
   会真正打上游的请求，1 分钟内超过上限；
2. 全部请求频率：兜底的洪泛保护，1 分钟内所有 /s/ 与 /api/ 请求超过上限；
3. 多地异常：同一账号在短时间内出现多个不同网络前缀（IPv4 /24、IPv6 /48）。

为什么用 IP 前缀而不是精确 IP：手机基站切换、IPv6 隐私地址轮换、双栈
（v4/v6 交替）都会造成同一用户 IP 变化，按精确 IP 计数误报率很高；按 /24、
/48 聚合后，正常单设备/单家庭仍只算一个网络，而账号被多人共享、跨地区
使用时会出现多个不同前缀。

封禁是账号级的：网页会话与 Stremio Add-on 令牌同时受限，到期自动恢复。
manifest 始终放行（避免 Stremio 直接判定插件失效）；stream/catalog/meta
返回合法空结果并附带 X-Addon-Status 说明。管理员账号永不参与判定。
"""
import ipaddress
import logging
import threading
import time
from collections import defaultdict, deque
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import JSONResponse

from . import config, db, settings

log = logging.getLogger(__name__)

# 单进程内存计数。当前部署为 uvicorn 单 worker；即使将来多 worker，
# 每个进程独立计数也只会更宽松，不会放大误判。
_lock = threading.Lock()
_req: dict[str, deque] = defaultdict(deque)      # 全部受控请求时间戳
_heavy: dict[str, deque] = defaultdict(deque)    # 高成本请求时间戳
_ips: dict[str, dict[str, float]] = defaultdict(dict)  # 用户 -> {网络前缀: 最近时间}

# 会真正打上游（PanSou/TMDB/网盘/夸克）的网页接口
_HEAVY_API = ("/api/candidates/", "/api/play-urls/")
_HEAVY_ME = frozenset({"/api/me/cookie", "/api/me/cookie/check"})
_MAX_USERS = 20000  # 防御性上限：异常流量下避免内存无限增长


def _cfg_int(key: str, default: int) -> int:
    try:
        value = settings.get(key)
        return default if value is None else int(value)
    except (TypeError, ValueError):
        return default


def enabled() -> bool:
    return bool(settings.get("ABUSE_GUARD_ENABLED"))


def ban_hours() -> float:
    """封禁时长（小时），限制在 1 小时 ~ 30 天，避免误配置。"""
    return max(1.0, min(float(_cfg_int("ABUSE_BAN_HOURS", 6)), 24 * 30))


def client_ip(request: Request) -> str:
    """取真实客户端 IP。

    Caddy 会把对端 IP 追加到 X-Forwarded-For 最右侧；左侧可能来自客户端
    伪造，不能采信，因此只取最后一个非空值。
    """
    xff = request.headers.get("x-forwarded-for", "")
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else ""


def ip_prefix(ip: str) -> str | None:
    """把 IP 归一到一个网络前缀；无法归属公网时返回 None（不计入多地判定）。"""
    try:
        addr = ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return None
    if (addr.is_loopback or addr.is_link_local or addr.is_multicast
            or addr.is_unspecified or addr.is_reserved):
        return None
    if addr.version == 4:
        if addr.is_private:  # 10/8、172.16/12、192.168/16 等
            return None
        return str(ipaddress.ip_network(f"{addr}/24", strict=False))
    if addr.is_private or addr.is_site_local:
        return None
    # IPv6 隐私地址在 /64 内轮换，按 /48 聚合到一个用户/家庭网络
    return str(ipaddress.ip_network(f"{addr}/48", strict=False))


def is_heavy(path: str, query: str = "") -> bool:
    """高成本请求：取流、搜索（含 Stremio 搜索）、解析/转存、网盘校验。"""
    if path.startswith("/s/"):
        if "/stream/" in path:
            return True
        if "/catalog/" in path and ("search=" in path or "search=" in query):
            return True
        return False
    if path in _HEAVY_ME:
        return True
    return path.startswith(_HEAVY_API)


def ban_message(user: dict) -> str:
    """未封禁返回空串；封禁中返回可直接展示的中文说明。"""
    until = float(user.get("banned_until") or 0)
    if until <= time.time():
        return ""
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(until))
    reason = (user.get("ban_reason") or "").strip()
    text = f"账号因异常请求被临时封禁至 {when}"
    if reason:
        text += f"（{reason}）"
    return text + "，如系误判请联系管理员。"


def ban_until(user: dict) -> float:
    until = float(user.get("banned_until") or 0)
    return until if until > time.time() else 0.0


def user_from_request(request: Request) -> dict | None:
    """从路径里的 Add-on 令牌或会话头解析用户（不触发鉴权异常）。"""
    path = request.url.path
    if path.startswith("/s/"):
        parts = path.split("/")
        token = parts[2] if len(parts) > 2 else ""
        return db.get_user_by_stream_token(config.DB_PATH, token) if token else None
    if not path.startswith("/api/"):
        return None
    token = (request.headers.get("x-session-token", "")
             or request.headers.get("authorization", ""))
    token = token.strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return db.get_session_user(config.DB_PATH, token) if token else None


def _add(bucket: dict[str, deque], uid: str, now: float, window: float) -> int:
    q = bucket[uid]
    cutoff = now - window
    while q and q[0] <= cutoff:
        q.popleft()
    q.append(now)
    return len(q)


def _evaluate(uid: str, now: float, ip: str,
              heavy: bool) -> tuple[str, str] | None:
    """在锁内调用：累计本次请求并判断是否触发封禁。"""
    rate_limit = _cfg_int("ABUSE_RATE_LIMIT", 300)
    heavy_limit = _cfg_int("ABUSE_HEAVY_LIMIT", 20)
    ip_limit = _cfg_int("ABUSE_IP_LIMIT", 4)
    ip_window = max(60, _cfg_int("ABUSE_IP_WINDOW", 600))

    if rate_limit > 0:
        n = _add(_req, uid, now, 60)
        if n > rate_limit:
            return "rate", f"1 分钟内请求 {n} 次，超过上限 {rate_limit} 次"
    if heavy and heavy_limit > 0:
        n = _add(_heavy, uid, now, 60)
        if n > heavy_limit:
            return "heavy", f"1 分钟内取流/搜索请求 {n} 次，超过上限 {heavy_limit} 次"

    prefix = ip_prefix(ip)
    if ip_limit > 0 and prefix:
        seen = _ips[uid]
        for key, ts in list(seen.items()):
            if now - ts > ip_window:
                seen.pop(key, None)
        seen[prefix] = now
        if len(seen) > ip_limit:
            minutes = max(1, ip_window // 60)
            return "ip", (f"{minutes} 分钟内出现 {len(seen)} 个不同网络地址，"
                          f"超过上限 {ip_limit} 个")
    return None


def _clear(uid: str) -> None:
    _req.pop(uid, None)
    _heavy.pop(uid, None)
    _ips.pop(uid, None)


def record(user: dict, request: Request) -> tuple[str, str] | None:
    """为已认证用户记账；返回触发原因 (kind, detail) 或 None。"""
    if not enabled():
        return None
    uid = user["id"]
    now = time.time()
    ip = client_ip(request)
    path = request.url.path
    query = request.url.query or ""
    with _lock:
        if len(_req) > _MAX_USERS and uid not in _req:
            # 极端流量兜底：整体清空，最坏退化为重新计数，不影响封禁正确性
            _req.clear()
            _heavy.clear()
            _ips.clear()
        trigger = _evaluate(uid, now, ip, is_heavy(path, query))
        if trigger:
            _clear(uid)
    return trigger


def apply_ban(user: dict, trigger: tuple[str, str],
              ip: str = "") -> tuple[str, float]:
    """落库封禁并返回 (展示文案, 解封时间)；DB 异常只记日志，不影响请求。"""
    kind, detail = trigger
    hours = ban_hours()
    try:
        until = db.ban_user(config.DB_PATH, user["id"], hours, detail, kind, ip)
    except Exception:  # 存储故障不应让整站不可用
        log.exception("反滥用封禁写入失败 user=%s", user.get("id"))
        return "", 0.0
    log.warning("反滥用封禁 user=%s email=%s kind=%s detail=%s ip=%s until=%s",
                user["id"], user.get("email", ""), kind, detail, ip,
                time.strftime("%Y-%m-%d %H:%M", time.localtime(until)))
    return ban_message({"banned_until": until, "ban_reason": detail}), until


def blocked_response(path: str, message: str, until: float = 0) -> JSONResponse:
    """封禁期间的协议兼容响应：Stremio 端给合法空结果，网页 API 给 403。"""
    headers = {"X-Addon-Status": quote(message or "账号已被临时封禁", safe=""),
               # 反滥用中间件在 CORS 之外，手动补上跨域头，否则 Stremio Web 无法读取
               "Access-Control-Allow-Origin": "*",
               "Access-Control-Expose-Headers": "X-Addon-Status"}
    if until:
        headers["Retry-After"] = str(max(1, int(until - time.time())))
    if path.startswith("/s/"):
        if "/stream/" in path:
            return JSONResponse({"streams": []}, headers=headers)
        if "/catalog/" in path:
            return JSONResponse({"metas": []}, headers=headers)
        if "/meta/" in path:
            return JSONResponse({"meta": {}}, headers=headers)
        return JSONResponse({"detail": message}, status_code=403, headers=headers)
    return JSONResponse({"detail": message, "banned_until": until},
                        status_code=403, headers=headers)


def reset() -> None:
    """清空内存计数（测试用）。"""
    with _lock:
        _req.clear()
        _heavy.clear()
        _ips.clear()
