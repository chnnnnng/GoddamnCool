"""drpys 直链取链 API（需登录）。

与 /api/candidates/* 的「网盘分享候选」互补：本接口返回可直接播放的链接
（含请求头），不经过转存。凭据只在服务端使用，不回传前端。
"""
import logging
import re

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import config, db, settings
from .auth import require_user
from .play_urls.service import PlayUrlService
from .stream_service import fetch_meta, parse_video_id

log = logging.getLogger(__name__)
router = APIRouter()
service = PlayUrlService()


def _optional_int(raw, name: str, *, allow_zero: bool = False) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{name} 必须是整数")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是整数") from exc
    if value < 0 or (value == 0 and not allow_zero):
        raise ValueError(f"{name} 必须大于 0")
    return value


def _optional_float(raw, name: str) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{name} 必须是数字")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是数字") from exc
    if value <= 0:
        raise ValueError(f"{name} 必须大于 0")
    return value


def _optional_bool(raw, name: str) -> bool | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return bool(raw)
    if isinstance(raw, str):
        value = raw.strip().lower()
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
    raise ValueError(f"{name} 必须是布尔值")


@router.post("/api/play-urls/search")
async def play_urls_search(request: Request):
    """取直链。body: {kw, vtype?, id?, sources?, subs?, limit?, source_item_limit?,
    max_links?, max_sites?, workers?, timeout?, check?, only_ok?, use_cache?}。

    vtype/id 非空时先用 TMDB 双语名做取链关键词（kw 优先）；独立搜索仅用 kw。
    """
    user, err = require_user(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "请求体必须是 JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"detail": "请求体必须是 JSON 对象"}, status_code=400)

    kw = str(body.get("kw") or body.get("keyword") or "").strip()
    vtype = str(body.get("vtype") or "")
    video_id = str(body.get("id") or "")
    keywords: list = []
    if video_id and vtype in ("movie", "series"):
        imdb_id, _, _ = parse_video_id(video_id)
        meta = await fetch_meta(imdb_id, vtype, config.DB_PATH)
        if meta is None or not meta.title:
            return JSONResponse({"detail": "影片元数据获取失败，请稍后重试"},
                                status_code=404)
        keywords.extend([meta.name_zh, meta.title, meta.name_en])
    if kw:
        keywords.insert(0, kw)
    unique: list = []
    seen: set = set()
    for value in keywords:
        value = str(value or "").strip()
        if not value:
            continue
        key = re.sub(r"\s+", "", value).lower()
        if key not in seen:
            seen.add(key)
            unique.append(value)
    if not unique:
        return JSONResponse({"detail": "请输入搜索关键词或影片 ID"}, status_code=400)

    try:
        limit = _optional_int(body.get("limit"), "limit")
        source_item_limit = _optional_int(body.get("source_item_limit"),
                                          "source_item_limit")
        max_links = _optional_int(body.get("max_links"), "max_links")
        max_sites = _optional_int(body.get("max_sites"), "max_sites", allow_zero=True)
        workers = _optional_int(body.get("workers"), "workers")
        timeout = _optional_float(body.get("timeout"), "timeout")
        check = _optional_bool(body.get("check"), "check")
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)

    if not service.configured():
        return JSONResponse(
            {"detail": "drpys 直链取链未配置：请在 Admin 面板填写 DRPYS_API_PWD"},
            status_code=503)

    # 复用既有搜索配额；Pro / 管理员不限
    if user["role"] != "admin" and user["tier"] != "pro":
        quota = settings.get("LITE_DAILY_SEARCH_LIMIT")
        if db.get_search_count(config.DB_PATH, user["id"]) >= quota:
            return JSONResponse(
                {"detail": f"今日搜索次数已用完（{quota}/{quota}），升级 Pro 解除限制"},
                status_code=429)
    db.incr_search_count(config.DB_PATH, user["id"])

    try:
        result = await service.search_many(
            unique,
            sources=body.get("sources") or body.get("source") or [],
            subs=body.get("subs") or body.get("sub") or [],
            limit=limit, source_item_limit=source_item_limit,
            max_links=max_links, max_sites=max_sites,
            workers=workers, timeout=timeout, check=check,
            only_ok=bool(body.get("only_ok", False)),
            use_cache=bool(body.get("use_cache", True)),
        )
    except ValueError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=400)
    except Exception as exc:
        log.exception("drpys 取链失败")
        return JSONResponse({"detail": f"drpys 取链失败：{exc}"}, status_code=502)
    result["enabled"] = service.configured()
    return result
