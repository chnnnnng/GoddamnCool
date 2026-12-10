"""健康检查、前端页面渲染与 m3u8 广告检测调试接口。"""
import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from . import config, db, settings
from .auth import require_admin
from .play_urls import ad_filter

router = APIRouter()


def page(name: str) -> Response:
    """返回前端静态页（候选页/任务页路由也复用）。管理页禁止缓存；
    页面内的 {{APP_NAME}} 占位符在返回前替换为配置的产品名称。"""
    html = (config.WEB_DIR / name).read_text(encoding="utf-8")
    return Response(
        html.replace("{{APP_NAME}}", settings.get("APP_NAME")),
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@router.get("/health")
async def health():
    return JSONResponse({"status": "ok", "version": config.ADDON_VERSION})

def _ad_cache_key(url: str) -> str:
    return f"m3u8ad:v1:{url}"


@router.post("/api/admin/m3u8-ad-detect")
async def admin_m3u8_ad_detect(request: Request):
    """管理员调试：检测某个 m3u8 是否含插播广告。"""
    _, err = require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = str((body or {}).get("url") or "").strip()
    if not url:
        return JSONResponse({"detail": "url 必填"}, status_code=400)
    force = bool((body or {}).get("force"))
    ttl = int(settings.get("M3U8_AD_DETECT_CACHE_TTL") or 0)
    cache_key = _ad_cache_key(url)
    if (not force) and ttl > 0:
        cached = db.get_cache(config.DB_PATH, cache_key)
        if isinstance(cached, dict):
            return {"ok": True, "cached": True, "result": cached}
    result = await ad_filter.inspect_m3u8_ad(url, headers=None, timeout=12.0)
    if ttl > 0 and isinstance(result, dict) and result.get("ok"):
        db.set_cache(config.DB_PATH, cache_key, result, ttl)
    return {"ok": True, "cached": False, "result": result}
