"""应用入口：python -m app.main 启动（HOST/PORT 见 .env）。"""
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from . import config, db, settings
from . import abuse
from .admin_routes import router as admin_router
from .auth_routes import router as auth_router
from .stremio_routes import router as stremio_router
from .user_routes import router as user_router
from .web_routes import router as web_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

app = FastAPI(title="GoddamnCool Streaming Add-on", version=config.ADDON_VERSION,
              docs_url=None, redoc_url=None)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
    expose_headers=["X-Addon-Status"],
)
# Stremio 在跨境链路上有 10s 超时，而回源 VPS 的线路会丢包，几 KB 的 JSON
# 也要占好几个包；压缩后通常一两个包就能送完，显著减少重传导致的十几秒停顿。
app.add_middleware(GZipMiddleware, minimum_size=1024)


class NoStoreStaticFiles(StaticFiles):
    """静态资源禁止缓存：管理页前端演进快，防浏览器用旧 JS 调新 API。"""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-store"
        return resp


@app.middleware("http")
async def abuse_guard(request, call_next):
    """反滥用入口：频率/多地检测，命中即临时封禁（manifest 始终放行）。"""
    path = request.url.path
    if (request.method == "OPTIONS"
            or not (path.startswith("/s/") or path.startswith("/api/"))):
        return await call_next(request)
    # manifest 极轻且决定插件是否可用：封禁期间也放行，避免 Stremio 直接判定失效
    if path.startswith("/s/") and path.endswith("/manifest.json"):
        return await call_next(request)
    user = abuse.user_from_request(request)
    if not user or user.get("role") == "admin":
        return await call_next(request)  # 未认证交给路由；管理员不参与反滥用
    if not abuse.enabled():
        return await call_next(request)  # 总开关关闭：停止检测，也不再拦截已有封禁
    message = abuse.ban_message(user)
    if message:
        return abuse.blocked_response(path, message, abuse.ban_until(user),
                                      abuse.ban_level(user))
    trigger = abuse.record(user, request)
    if trigger:
        message, until, level = abuse.apply_ban(
            user, trigger, abuse.client_ip(request))
        if message:
            return abuse.blocked_response(path, message, until, level)
    return await call_next(request)


app.include_router(stremio_router)
app.include_router(web_router)
app.include_router(auth_router)
app.include_router(user_router)
app.include_router(admin_router)
# 前端静态资源（前后端分离）：HTML 页面由路由以 FileResponse 提供（no-store），
# CSS/JS 经 /static 挂载提供。
app.mount("/static", NoStoreStaticFiles(directory=config.WEB_DIR), name="static")


@app.on_event("startup")
async def startup():
    errors = config.validate()
    if errors:
        raise RuntimeError("配置缺失: " + "; ".join(errors))
    db.init(config.DB_PATH, config.SECRET_KEY)
    settings.load(config.DB_PATH)  # 运行时可编辑配置（DB 覆盖值）入缓存


if __name__ == "__main__":
    import uvicorn

    # 公网入口在 VPS 的 Caddy，回源经 WireGuard。Caddy 会长期复用回源连接，
    # 若 uvicorn 默认 5s 就关连接，Caddy 下一次请求可能写到已关闭的连接上，
    # 表现为偶发 502（后端日志里没有该请求）。把回源 keep-alive 放到比 Caddy
    # 空闲回收更久，让 Caddy 先关，避免“打到死连接”。
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="info",
                timeout_keep_alive=120)
