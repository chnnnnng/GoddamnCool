"""Stremio 协议端点：每用户专属 Add-on /s/{stream_token}/...。

注册用户在控制面板获取专属 Add-on 地址；已绑定 Cookie 时用用户自己的网盘
播放/搜索/转存，任务按用户隔离；未绑定 Cookie 时不阻断 drpys 直链兜底，
绑定引导流附在直链之后。
"""
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import config, db, settings
from .stream_service import StreamService

router = APIRouter()
service = StreamService()


def _manifest() -> dict:
    # id/描述/图标均可由管理员在线配置（ADDON_ID 变更后 Stremio 视为新 Add-on）
    m = {
        "id": settings.get("ADDON_ID") or config.ADDON_ID,
        "version": config.ADDON_VERSION,
        "name": settings.get("APP_NAME"),
        "description": settings.get("ADDON_DESCRIPTION") or config.ADDON_DESCRIPTION,
        "contactEmail": config.ADDON_CONTACT_EMAIL,
        "resources": ["stream"],
        "types": ["movie", "series"],
        "catalogs": [],
        "idPrefixes": ["tt"],
    }
    icon = settings.get("ADDON_ICON")
    if icon:
        m["logo"] = icon
    return m


def _stream_response(streams: list[dict], status: str) -> JSONResponse:
    return JSONResponse(
        {"streams": streams},
        headers={"X-Addon-Status": quote(status or "ok", safe="")},
    )


def _binding_guide() -> list[dict]:
    """未绑定 Cookie 时附在 drpys 直链之后的引导流（不阻塞直链播放）。"""
    if not config.BASE_URL:
        return []
    return [{
        "name": f"{config.APP_NAME}\n未绑定网盘",
        "title": "请先绑定你的夸克网盘 Cookie",
        "description": "登录控制面板绑定个人网盘 Cookie 后即可播放",
        "externalUrl": f"{config.BASE_URL}/panel",
    }]


@router.get("/s/{stream_token}/manifest.json")
async def user_manifest(stream_token: str):
    user = db.get_user_by_stream_token(config.DB_PATH, stream_token)
    if not user or user["disabled"]:
        return JSONResponse({"detail": "Add-on 地址无效或账号已禁用"},
                            status_code=404)
    return _manifest()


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
