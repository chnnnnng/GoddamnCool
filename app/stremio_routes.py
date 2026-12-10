"""Stremio 协议端点：每用户专属 Add-on /s/{stream_token}/...。

注册用户在控制面板获取专属 Add-on 地址；播放源全部来自 drpys 在线直链，
不涉及任何网盘搜索、转存或网盘账号绑定。
"""
import asyncio
import logging
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import config, db, settings
from .meta import catalogs
from .meta import service as meta_service
from .stream_service import StreamService
from .play_urls import ad_filter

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
        service.get_streams(vtype, video_id, user_id=user_id))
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


def _searching_notice() -> dict:
    """后台仍在取链时插入的提示流：Stremio 里无法播放，仅用于告知稍后刷新。
    只带 name/title，不提供 url，避免客户端把它当直链去请求。"""
    return {
        "name": "drpys · 正在搜索中",
        "title": "正在搜索中，请稍后刷新\n还有片源未检查完，稍等片刻后重新打开本页即可看到更多结果。",
    }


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
        if key == "extra":
            # 部分 Stremio 客户端用 ?extra=search%3Dxxx 传参，需要再解一层
            out.update(dict(parse_qsl(value, keep_blank_values=True)))
        else:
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
    user = db.get_user_by_stream_token(config.DB_PATH, stream_token)
    if not user:
        return _stream_response([], "Add-on 地址无效")
    if user["disabled"]:
        return _stream_response([], "账号已被禁用，请联系管理员")
    # Lite 用户每日 Stremio 在线播放配额（Pro/管理员不限）
    if user["role"] != "admin" and user["tier"] != "pro":
        slimit = settings.get("LITE_DAILY_STREAMING_LIMIT")
        if db.get_play_count(config.DB_PATH, user["id"]) >= slimit:
            return _stream_response(
                [], f"今日播放次数已用完（{slimit}/{slimit}），升级 Pro 解除限制")
    streams, status, searching = await service.get_streams_with_progress(
        vtype, video_id, user_id=user["id"], stream_token=stream_token)
    if streams:  # 命中可用流计一次播放（面板统计展示）
        db.incr_play_count(config.DB_PATH, user["id"])
    if searching:
        # 部分结果 / 暂无结果但后台仍在取链：置顶一条友好提示，避免用户
        # 以为“这个源没启用”或“没有片源”而直接放弃。
        streams = [_searching_notice(), *streams]
    return _stream_response(streams, status)


@router.get("/s/{stream_token}/proxy/m3u8.m3u8")
async def proxy_clean_m3u8(stream_token: str, request: Request):
    """按用户 token 代理并清洗 m3u8 插播广告（高置信度）。"""
    user = db.get_user_by_stream_token(config.DB_PATH, stream_token)
    if not user or user["disabled"]:
        return JSONResponse({"detail": "Add-on 地址无效或账号已禁用"}, status_code=404)
    if not settings.get("M3U8_AD_FILTER_ENABLED"):
        return JSONResponse({"detail": "M3U8 去广告功能未开启"}, status_code=403)
    src = (request.query_params.get("src") or "").strip()
    if not src:
        return JSONResponse({"detail": "缺少 src"}, status_code=400)
    # 仅允许 http(s) m3u8
    lower = src.lower().split("?", 1)[0]
    if not (lower.startswith("http://") or lower.startswith("https://")) or not lower.endswith(".m3u8"):
        return JSONResponse({"detail": "src 必须是 http(s) m3u8 链接"}, status_code=400)
    result = await ad_filter.rewrite_m3u8_text(src, headers=None, timeout=12.0, min_confidence="high")
    if not result.get("ok"):
        return JSONResponse({"detail": "拉取或清洗失败", "error": result.get("error")}, status_code=502)
    body = result.get("media_playlist") or "#EXTM3U\n#EXT-X-ENDLIST\n"
    headers = {
        "Content-Type": "application/vnd.apple.mpegurl; charset=utf-8",
        "Cache-Control": "no-store",
        "X-Ad-Filter": "applied" if result.get("changed") else "no-change",
    }
    removed = result.get("removed_splices") or []
    if removed:
        headers["X-Ad-Removed-Segments"] = str(sum(1 for _ in removed))
    return Response(content=body, media_type="application/vnd.apple.mpegurl", headers=headers)
