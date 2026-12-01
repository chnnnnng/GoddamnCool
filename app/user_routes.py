"""用户面板 API：修改密码、轮换 Add-on 令牌。

所有接口要求登录（X-Session-Token）。本分支不涉及网盘绑定或转存任务。
"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import config, db
from .auth import hash_password, new_stream_token, require_user, verify_password

router = APIRouter()


@router.post("/api/me/password")
async def change_password(request: Request):
    user, err = require_user(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "请求体必须是 JSON"}, status_code=400)
    old = body.get("old_password") or ""
    new = body.get("new_password") or ""
    full = db.get_user(config.DB_PATH, user["id"])
    if not full or not verify_password(old, full["password_hash"]):
        return JSONResponse({"detail": "原密码错误"}, status_code=400)
    if len(new) < 8:
        return JSONResponse({"detail": "新密码至少 8 位"}, status_code=400)
    db.update_user(config.DB_PATH, user["id"], password_hash=hash_password(new))
    return {"ok": True, "message": "密码已修改"}


@router.post("/api/me/token/rotate")
async def rotate_token(request: Request):
    user, err = require_user(request)
    if err:
        return err
    token = new_stream_token()
    db.update_user(config.DB_PATH, user["id"], stream_token=token)
    return {"ok": True,
            "addon_url": f"{config.BASE_URL}/s/{token}/manifest.json"}
