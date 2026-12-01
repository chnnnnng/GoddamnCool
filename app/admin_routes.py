"""管理员 API：用户管理（建号/改级别/禁用/删除）与运行时配置修改。

自我保护：管理员不能禁用自己、不能修改自己的角色、不能删除自己，
避免误操作导致系统失去管理入口。
"""
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import config, db, settings
from . import llm
from .db import prune_api_calls  # noqa: F401  (供 admin 端点调用)
from .auth import hash_password, new_stream_token, require_admin

router = APIRouter()
# 回显打码 / 提交时视为“未修改”的密钥类配置
_MASKED_SECRET_KEYS = ("LLM_API_KEY", "PANSOU_PASSWORD",
                       "DRPYS_API_PWD", "DRPYS_ADMIN_PASS")


@router.get("/api/admin/users")
async def list_users(request: Request):
    _, err = require_admin(request)
    if err:
        return err
    counts = db.count_tasks_grouped(config.DB_PATH)
    users = []
    for u in db.list_users(config.DB_PATH):
        users.append({
            "id": u["id"], "email": u["email"], "role": u["role"],
            "tier": u["tier"], "disabled": bool(u["disabled"]),
            "banned_until": float(u.get("banned_until") or 0),
            "ban_reason": u.get("ban_reason") or "",
            "ban_count": int(u.get("ban_count") or 0),
            "ban_level": int(u.get("ban_level") or 0),
            "strike_count": int(u.get("strike_count") or 0),
            "created_at": u["created_at"], "stream_token": u["stream_token"],
            "save_dir": u.get("save_dir") or "",
            "quota_used": db.get_search_count(config.DB_PATH, u["id"]),
            "transfer_used": db.get_transfer_count(config.DB_PATH, u["id"]),
            "stremio_search_used": db.get_stremio_search_count(config.DB_PATH, u["id"]),
            "task_count": counts.get(u["id"], 0),
            "cookie_bound": db.load_user_cookie(config.DB_PATH, u["id"]) is not None,
        })
    return {"users": users}


@router.post("/api/admin/users")
async def create_user(request: Request):
    _, err = require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "请求体必须是 JSON"}, status_code=400)
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    tier = body.get("tier") or "lite"
    role = body.get("role") or "user"
    if not email or "@" not in email:
        return JSONResponse({"detail": "邮箱格式无效"}, status_code=400)
    if len(password) < 8:
        return JSONResponse({"detail": "密码至少 8 位"}, status_code=400)
    if tier not in ("lite", "pro"):
        return JSONResponse({"detail": "tier 必须是 lite 或 pro"}, status_code=400)
    if role not in ("user", "admin"):
        return JSONResponse({"detail": "role 必须是 user 或 admin"}, status_code=400)
    if db.get_user_by_email(config.DB_PATH, email):
        return JSONResponse({"detail": "该邮箱已注册"}, status_code=409)
    user = db.create_user(config.DB_PATH, email, hash_password(password),
                          role, tier, new_stream_token())
    return {"ok": True, "id": user["id"]}


@router.post("/api/admin/users/{user_id}")
async def modify_user(request: Request, user_id: str):
    admin, err = require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "请求体必须是 JSON"}, status_code=400)
    if not db.get_user(config.DB_PATH, user_id):
        return JSONResponse({"detail": "用户不存在"}, status_code=404)
    updates: dict = {}
    if "tier" in body:
        if body["tier"] not in ("lite", "pro"):
            return JSONResponse({"detail": "tier 必须是 lite 或 pro"}, status_code=400)
        updates["tier"] = body["tier"]
    if "role" in body:
        if body["role"] not in ("user", "admin"):
            return JSONResponse({"detail": "role 必须是 user 或 admin"}, status_code=400)
        if user_id == admin["id"] and body["role"] != "admin":
            return JSONResponse({"detail": "不能降低自己的管理员角色"}, status_code=400)
        updates["role"] = body["role"]
    if "disabled" in body:
        if not isinstance(body["disabled"], bool):
            return JSONResponse({"detail": "disabled 必须是布尔值"}, status_code=400)
        if user_id == admin["id"] and body["disabled"]:
            return JSONResponse({"detail": "不能禁用自己"}, status_code=400)
        updates["disabled"] = 1 if body["disabled"] else 0
    if "password" in body:
        if len(body["password"] or "") < 8:
            return JSONResponse({"detail": "密码至少 8 位"}, status_code=400)
        updates["password_hash"] = hash_password(body["password"])
    unban = body.get("unban") is True
    if unban:
        db.unban_user(config.DB_PATH, user_id)  # 解除反滥用临时封禁
    if not updates:
        if unban:
            return {"ok": True}
        return JSONResponse({"detail": "没有需要修改的字段"}, status_code=400)
    db.update_user(config.DB_PATH, user_id, **updates)
    if updates.get("disabled"):
        db.delete_user_sessions(config.DB_PATH, user_id)  # 禁用即踢下线
    return {"ok": True}


@router.delete("/api/admin/users/{user_id}")
async def remove_user(request: Request, user_id: str):
    admin, err = require_admin(request)
    if err:
        return err
    if user_id == admin["id"]:
        return JSONResponse({"detail": "不能删除自己"}, status_code=400)
    if not db.delete_user(config.DB_PATH, user_id):
        return JSONResponse({"detail": "用户不存在"}, status_code=404)
    return {"ok": True}


@router.get("/api/admin/config")
async def get_config(request: Request):
    _, err = require_admin(request)
    if err:
        return err
    items = []
    for key in settings.EDITABLE:
        value = settings.get(key)
        if key == "LLM_API_KEY":  # API Key 回显打码，不回传明文
            value = llm.masked_key(value)
        elif key in ("PANSOU_PASSWORD", "DRPYS_API_PWD", "DRPYS_ADMIN_PASS") and value:
            # 密码回显打码，不暴露任何字符
            value = "••••"
        items.append({"key": key, "value": value,
                      "meta": settings.SETTINGS_META.get(key, "")})
    return {"config": items}


@router.post("/api/admin/config")
async def set_config(request: Request):
    _, err = require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"detail": "请求体必须是 JSON"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"detail": "请求体必须是 JSON 对象"}, status_code=400)
    # 打码占位值（管理页原样提交）视为"未修改"，避免用掩码覆盖真实 Key/密码
    body = {k: v for k, v in body.items()
            if not (k in _MASKED_SECRET_KEYS and llm.is_masked(str(v)))}
    try:
        config_data = settings.set(config.DB_PATH, body)
    except ValueError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    return {"ok": True, "config": config_data}


@router.get("/api/admin/api-stats")
async def get_api_stats(request: Request):
    """管理员面板：PanSou / TMDB / LLM 三类 API 调用统计。"""
    admin, err = require_admin(request)
    if err:
        return err
    summary = db.get_api_stats(config.DB_PATH)
    daily = db.get_api_stats_daily(config.DB_PATH, days=14)
    recent = db.get_api_stats_recent(config.DB_PATH, limit=30)
    # meta 是 JSON 字符串，parse 成 dict 再返回（前端可直接 JSON.stringify 美化）
    import json as _json
    for r in recent:
        try: r["meta"] = _json.loads(r.get("meta") or "{}")
        except Exception: r["meta"] = {}
    # 总汇总
    total = sum(s["total"] for s in summary.values())
    total_ok = sum(s["ok"] for s in summary.values())
    return {
        "total": total,
        "total_ok": total_ok,
        "total_fail": total - total_ok,
        "summary": summary,
        "daily": daily,
        "recent": recent,
    }


@router.post("/api/admin/api-stats/prune")
async def prune_api_stats(request: Request):
    """清理旧 API 调用记录（默认保留 30 天）。"""
    admin, err = require_admin(request)
    if err:
        return err
    days = 30
    try:
        body = await request.json()
        days = int(body.get("keep_days", 30))
    except Exception:
        pass
    days = max(1, min(days, 365))
    removed = db.prune_api_calls(config.DB_PATH, keep_days=days)
    return {"removed": removed, "keep_days": days}


@router.get("/api/admin/abuse-events")
async def list_abuse_events(request: Request):
    """管理员：最近 50 条反滥用触发记录（便于复核误判、调整阈值）。"""
    admin, err = require_admin(request)
    if err:
        return err
    return {"events": db.list_abuse_events(config.DB_PATH, limit=50)}


@router.get("/api/admin/cache-info")
async def get_cache_info(request: Request):
    """管理员面板：kv_cache 各类缓存条目数。"""
    admin, err = require_admin(request)
    if err:
        return err
    return {"caches": db.get_cache_info(config.DB_PATH)}


@router.post("/api/admin/cache-clear")
async def clear_cache(request: Request):
    """清理缓存。body.prefix 可选（search/llm/tmdb/None 全清）。"""
    admin, err = require_admin(request)
    if err:
        return err
    try:
        body = await request.json()
        prefix = body.get("prefix") if isinstance(body, dict) else None
    except Exception:
        prefix = None
    if prefix not in (None, "search", "tmdb"):
        return JSONResponse({"detail": "prefix 可选值：search / tmdb / 空（全清）"},
                            status_code=400)
    if prefix == "search":
        # "清理搜索缓存" = 清所有搜索相关（普通搜索 + AI 搜索链里的 llm 调用缓存）
        removed = db.clear_cache(config.DB_PATH, prefix="search:")
        removed += db.clear_cache(config.DB_PATH, prefix="llm:")
    else:
        removed = db.clear_cache(config.DB_PATH, prefix=prefix)
    return {"removed": removed, "prefix": prefix or "(全部)"}
