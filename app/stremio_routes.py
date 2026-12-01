"""Stremio 协议端点：每用户专属 Add-on /s/{stream_token}/...。

注册用户在控制面板获取专属 Add-on 地址；已绑定 Cookie 时用用户自己的网盘
播放/搜索/转存，任务按用户隔离；未绑定 Cookie 时不阻断 drpys 直链兜底，
绑定引导流附在直链之后。
"""
import asyncio
import logging
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import config, db, settings
from .meta import catalogs
from .meta import service as meta_service
from .stream_service import StreamService

router = APIRouter()
service = StreamService()
log = logging.getLogger(__name__)
# 详情页预热取链的后台任务引用（防止被 GC；完成后自动移除）
_prewarm_tasks: set[asyncio.Task] = set()


def _prewarm_streams(vtype: str, meta_id: str, user_id: str) -> None:
    """Stremio 打开详情后通常会很快请求 stream；提前把 drpys 取链跑起来，
    让真正的 stream 请求直接命中缓存，避免冷启动超过客户端超时。"""
    if vtype not in ("movie", "series") or not service._drpys_available():
        return
    video_id = meta_id
    if vtype == "series" and ":" not in meta_id:
        video_id = f"{meta_id}:1:1"  # 预取第一季第一集
    task = asyncio.create_task(
        service.get_streams(vtype, video_id, cookie="", user_id=user_id))
    _prewarm_tasks.add(task)

    def _done(finished: asyncio.Task) -> None:
        _prewarm_tasks.discard(finished)
        if finished.cancelled():
            return
        exc = finished.exception()   # 消费异常，避免 "never retrieved" 告警
        if exc is not None:
            log.warning("详情页取链预热失败：%s", exc)

    task.add_done_callback(_done)

_TYPE_LABEL = {"movie": "电影", "series": "剧集"}


def _manifest_catalogs() -> list[dict]:
    """按目录定义表生成 manifest.catalogs；关闭 catalog 时返回空。"""
    if not settings.get("CATALOG_ENABLED"):
        return []
    app_name = settings.get("APP_NAME")
    page_size = settings.get("CATALOG_PAGE_SIZE") or 20
    out: list[dict] = []
    for vtype in ("movie", "series"):
        for cid, definition in catalogs.CATALOGS.items():
            extra = []
            for name in definition.get("extras", ()):
                if name == "search":
                    extra.append({"name": "search", "isRequired": True})
                elif cid == "gdc.year" and name == "genre":
                    # Stremio 只识别 genre extra：像 tmdb-addon 一样用 genre 承载年份下拉
                    extra.append({"name": "genre", "isRequired": False,
                                  "options": catalogs.year_options()})
                else:
                    extra.append({"name": name, "isRequired": False,
                                  "options": catalogs.genre_options(vtype)})
            extra.append({"name": "skip", "isRequired": False})
            out.append({
                "type": vtype,
                "id": cid,
                "name": f"{app_name} · {definition['name']}{_TYPE_LABEL[vtype]}",
                "pageSize": page_size,
                "extra": extra,
            })
    return out


def _manifest() -> dict:
    # id/描述/图标均可由管理员在线配置（ADDON_ID 变更后 Stremio 视为新 Add-on）
    resources: list[str] = []
    if settings.get("CATALOG_ENABLED"):
        resources.append("catalog")
    if settings.get("META_ENABLED"):
        resources.append("meta")
    resources.append("stream")
    m = {
        "id": settings.get("ADDON_ID") or config.ADDON_ID,
        "version": config.ADDON_VERSION,
        "name": settings.get("APP_NAME"),
        "description": settings.get("ADDON_DESCRIPTION") or config.ADDON_DESCRIPTION,
        "contactEmail": config.ADDON_CONTACT_EMAIL,
        "resources": resources,
        "types": ["movie", "series"],
        "catalogs": _manifest_catalogs(),
        "idPrefixes": ["tt"],
    }
    icon = settings.get("ADDON_ICON")
    if icon:
        m["logo"] = icon
    return m


def _stream_response(streams: list[dict], status: str) -> JSONResponse:
    # 最后一道防御：stremio-core 反序列化 Stream 时 description 的 alias 就是
    # title，同一对象同时下发两字段会 duplicate field，导致整条流列表解析失败
    # （客户端显示“未找到流媒体”）。任何来源的流都不允许同时出现。
    safe = [
        {k: v for k, v in s.items() if k != "description"}
        if isinstance(s, dict) and "title" in s and "description" in s else s
        for s in streams
    ]
    return JSONResponse(
        {"streams": safe},
        headers={"X-Addon-Status": quote(status or "ok", safe="")},
    )


def _binding_guide() -> list[dict]:
    """未绑定 Cookie 时附在 drpys 直链之后的引导流（不阻塞直链播放）。"""
    if not config.BASE_URL:
        return []
    return [{
        "name": f"{config.APP_NAME}\n未绑定网盘",
        # 只发 title：Stremio core 的 description 字段 alias 就是 title，
        # 两者同时出现会 duplicate field 导致整条流列表解析失败。
        "title": "请先绑定你的夸克网盘 Cookie\n登录控制面板绑定个人网盘 Cookie 后即可播放",
        "externalUrl": f"{config.BASE_URL}/panel",
    }]


@router.get("/s/{stream_token}/manifest.json")
async def user_manifest(stream_token: str):
    user = db.get_user_by_stream_token(config.DB_PATH, stream_token)
    if not user or user["disabled"]:
        return JSONResponse({"detail": "Add-on 地址无效或账号已禁用"},
                            status_code=404)
    return _manifest()


def _parse_extra(extra_path: str | None, request: Request) -> dict:
    """解析 catalog 的 extra：同时兼容路径段与查询串两种传法。"""
    out: dict = {}
    if extra_path:
        raw = extra_path[:-5] if extra_path.endswith(".json") else extra_path
        out.update(dict(parse_qsl(raw, keep_blank_values=True)))
    for key, value in request.query_params.items():
        out.setdefault(key, value)
    return out


async def _catalog_response(stream_token: str, vtype: str, catalog_id: str,
                            extra_path: str | None, request: Request) -> JSONResponse:
    user = db.get_user_by_stream_token(config.DB_PATH, stream_token)
    if not user or user["disabled"] or vtype not in ("movie", "series"):
        return JSONResponse({"metas": []})
    extra = _parse_extra(extra_path, request)
    search = (extra.get("search") or "").strip()
    definition = catalogs.CATALOGS.get(catalog_id) or {}
    if search and definition.get("source") == "search":
        # Stremio 搜索配额：所有用户都计次（面板展示真实用量），
        # 仅 Lite 超限时返回空列表（Pro/管理员不限）。
        # 同一关键词的重复请求（一次搜索会同时打电影/剧集目录）不重复计次，
        # 也不因恰好到达上限而被误拒。
        unlimited = user["role"] == "admin" or user["tier"] == "pro"
        if not unlimited:
            limit = settings.get("LITE_DAILY_STREMIO_SEARCH_LIMIT")
            used = db.get_stremio_search_count(config.DB_PATH, user["id"])
            duplicate = db.stremio_search_recent(config.DB_PATH, user["id"], search)
            if not duplicate and used >= limit:
                status = f"今日 Stremio 搜索次数已用完（{limit}/{limit}），升级 Pro 解除限制"
                return JSONResponse({"metas": []},
                                    headers={"X-Addon-Status": quote(status, safe="")})
        db.count_stremio_search(config.DB_PATH, user["id"], search)
    metas = await meta_service.get_catalog(vtype, catalog_id, extra=extra,
                                           user_id=user["id"])
    return JSONResponse({"metas": metas})


@router.get("/s/{stream_token}/catalog/{vtype}/{catalog_id}.json")
async def user_catalog(stream_token: str, vtype: str, catalog_id: str,
                       request: Request):
    return await _catalog_response(stream_token, vtype, catalog_id, None, request)


@router.get("/s/{stream_token}/catalog/{vtype}/{catalog_id}/{extra:path}.json")
async def user_catalog_extra(stream_token: str, vtype: str, catalog_id: str,
                             extra: str, request: Request):
    return await _catalog_response(stream_token, vtype, catalog_id, extra, request)


@router.get("/s/{stream_token}/meta/{vtype}/{meta_id}.json")
async def user_meta(stream_token: str, vtype: str, meta_id: str):
    user = db.get_user_by_stream_token(config.DB_PATH, stream_token)
    if not user or user["disabled"]:
        return JSONResponse({"detail": "Add-on 地址无效或账号已禁用"}, status_code=404)
    if vtype not in ("movie", "series"):
        return JSONResponse({"meta": {}})
    meta = await meta_service.get_meta(vtype, meta_id)
    if meta:
        _prewarm_streams(vtype, meta_id, user["id"])
    return JSONResponse({"meta": meta or {}})


@router.get("/s/{stream_token}/stream/{vtype}/{video_id}.json")
async def user_stream(stream_token: str, vtype: str, video_id: str, request: Request):
    ua = request.headers.get("user-agent", "")
    user = db.get_user_by_stream_token(config.DB_PATH, stream_token)
    if not user:
        return _stream_response([], "Add-on 地址无效")
    if user["disabled"]:
        return _stream_response([], "账号已被禁用，请联系管理员")
    cookie = db.load_user_cookie(config.DB_PATH, user["id"])
    # 1. 规范化：CDN 只认 + 不认 %2B，先把存储 cookie 里的 %2B 还原为 +
    # 2. TV 端（Nuvio）会对 proxyHeaders 里的 Cookie 做 URL 解码，把 + 变成空格，
    #    导致 Video-Auth 失效。对 TV 端预编码 + → %2B，TV 解码后还原为 +；
    #    PC 端（okhttp）不解码，保持原始 +。
    if cookie:
        cookie = cookie.replace("%2B", "+")
        if any(x in ua.lower() for x in ["nuvio", "android tv", "androidtv"]):
            cookie = cookie.replace("+", "%2B")
    # Lite 用户每日 Stremio 在线播放配额（Pro/管理员不限）
    if user["role"] != "admin" and user["tier"] != "pro":
        slimit = settings.get("LITE_DAILY_STREAMING_LIMIT")
        if db.get_play_count(config.DB_PATH, user["id"]) >= slimit:
            return _stream_response(
                [], f"今日播放次数已用完（{slimit}/{slimit}），升级 Pro 解除限制")
    streams, status = await service.get_streams(
        vtype, video_id, cookie=cookie, user_id=user["id"])
    if streams:  # 命中可用流计一次播放（面板统计展示）
        db.incr_play_count(config.DB_PATH, user["id"])
    if not cookie:
        # 未绑定 Cookie 不再阻断 drpys 直链；引导流附在后面供用户选择绑定
        guide = _binding_guide()
        if not streams and not service._drpys_available():
            # drpys 已启用但暂时没找到可播放直链时，保留具体原因，
            # 避免错误地暗示“必须登录网盘才有流”。
            status = "未绑定网盘 Cookie，请在控制面板绑定"
        streams = streams + guide
    return _stream_response(streams, status)
