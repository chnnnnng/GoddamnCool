"""SQLite 存储：元数据/直链缓存、用户、会话、播放配额、反滥用与配置。

本分支为纯在线流媒体插件：只保留 TMDB 元数据缓存、drpys 直链缓存、用户体系、
每日播放/目录搜索配额、反滥用记录与管理员运行时配置。不涉及网盘凭证、
分享搜索或转存任务。
"""
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

_lock = threading.Lock()


def _conn(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    return c


def init(db_path: str, secret_key: str | None = None) -> None:
    """建表与轻量迁移。secret_key 仅为兼容旧调用保留，当前不再加密网盘凭证。"""
    with _lock, _conn(db_path) as c:
        c.execute(
            """CREATE TABLE IF NOT EXISTS tmdb_cache (
                   imdb_id TEXT NOT NULL,
                   vtype TEXT NOT NULL,
                   data TEXT NOT NULL,            -- JSON：双语名/年份/季集
                   updated_at REAL NOT NULL       -- unix ts，用于 TTL 过期
               , PRIMARY KEY (imdb_id, vtype))"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS kv_cache (
                   key TEXT PRIMARY KEY,          -- 直链/目录/搜索缓存键
                   value TEXT NOT NULL,           -- JSON 序列化内容
                   expires_at REAL NOT NULL       -- unix ts，TTL 过期
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS api_calls (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   kind TEXT NOT NULL,                  -- drpys / tmdb
                   endpoint TEXT NOT NULL DEFAULT '',
                   duration_ms INTEGER NOT NULL DEFAULT 0,
                   success INTEGER NOT NULL DEFAULT 1,  -- 1=成功 0=失败
                   error TEXT NOT NULL DEFAULT '',
                   meta TEXT NOT NULL DEFAULT '',       -- JSON 附加上下文（keyword 等）
                   created_at TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_api_calls_kind ON api_calls(kind)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_api_calls_created ON api_calls(created_at)")
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                   id TEXT PRIMARY KEY,              -- uuid4 hex
                   email TEXT NOT NULL UNIQUE,       -- 登录名（暂不做邮箱验证）
                   password_hash TEXT NOT NULL,      -- pbkdf2 迭代哈希
                   role TEXT NOT NULL DEFAULT 'user',    -- user / admin
                   tier TEXT NOT NULL DEFAULT 'lite',    -- lite（每日配额）/ pro
                   stream_token TEXT NOT NULL UNIQUE,    -- 每用户 Stremio Add-on 地址令牌
                   disabled INTEGER NOT NULL DEFAULT 0,
                   created_at TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        # 迁移：旧库 users 缺反滥用/封禁列时补齐。
        ucols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        for col, decl in (
                ("banned_until", "REAL NOT NULL DEFAULT 0"),
                ("ban_reason", "TEXT NOT NULL DEFAULT ''"),
                ("ban_count", "INTEGER NOT NULL DEFAULT 0"),
                ("ban_level", "INTEGER NOT NULL DEFAULT 0"),
                ("strike_count", "INTEGER NOT NULL DEFAULT 0"),
                ("last_strike_at", "REAL NOT NULL DEFAULT 0")):
            if col not in ucols:
                c.execute(f"ALTER TABLE users ADD COLUMN {col} {decl}")
        # 反滥用审计：每次触发封禁都留痕，便于事后复核误判与调参。
        c.execute(
            """CREATE TABLE IF NOT EXISTS abuse_events (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   user_id TEXT NOT NULL,
                   kind TEXT NOT NULL,               -- rate / heavy / ip / combo
                   detail TEXT NOT NULL DEFAULT '',  -- 触发详情（阈值/计数）
                   ip TEXT NOT NULL DEFAULT '',      -- 触发请求的客户端 IP
                   created_at TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_abuse_events_created "
                  "ON abuse_events(created_at)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_abuse_events_user "
                  "ON abuse_events(user_id)")
        c.execute(
            """CREATE TABLE IF NOT EXISTS sessions (
                   token_hash TEXT PRIMARY KEY,      -- sha256(token) 十六进制
                   user_id TEXT NOT NULL,
                   expires_at REAL NOT NULL          -- unix ts
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS daily_usage (
                   user_id TEXT NOT NULL,
                   day TEXT NOT NULL,                -- 'YYYY-MM-DD'（本地时区）
                   play_count INTEGER NOT NULL DEFAULT 0,
                   stremio_search_count INTEGER NOT NULL DEFAULT 0,
                   PRIMARY KEY (user_id, day)
               )"""
        )
        # 迁移：旧库 daily_usage 只有搜索/转存列时补齐新列。
        dcols = {r["name"] for r in c.execute("PRAGMA table_info(daily_usage)")}
        if "play_count" not in dcols:
            c.execute("ALTER TABLE daily_usage "
                      "ADD COLUMN play_count INTEGER NOT NULL DEFAULT 0")
        if "stremio_search_count" not in dcols:
            c.execute("ALTER TABLE daily_usage "
                      "ADD COLUMN stremio_search_count INTEGER NOT NULL DEFAULT 0")
        c.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                   key TEXT PRIMARY KEY,             -- 管理员可编辑配置（白名单）
                   value TEXT NOT NULL               -- JSON 序列化
               )"""
        )


# ---- TMDB 元数据缓存 ----

def get_tmdb_meta(db_path: str, imdb_id: str, vtype: str,
                  ttl: float = 48 * 3600) -> dict | None:
    """读取 TMDB 元数据缓存（双语名/季集），TTL 过期返回 None。"""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT data, updated_at FROM tmdb_cache WHERE imdb_id = ? AND vtype = ?",
            (imdb_id, vtype),
        ).fetchone()
    if not row or time.time() - row["updated_at"] > ttl:
        return None
    try:
        return json.loads(row["data"])
    except ValueError:
        return None


def save_tmdb_meta(db_path: str, imdb_id: str, vtype: str, data: dict) -> None:
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO tmdb_cache (imdb_id, vtype, data, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(imdb_id, vtype) DO UPDATE SET
                   data = excluded.data, updated_at = excluded.updated_at""",
            (imdb_id, vtype, json.dumps(data, ensure_ascii=False), time.time()),
        )


# ---- 通用 KV 缓存（drpys 直链 / 目录 / 搜索，TTL 过期） ----

def get_cache(db_path: str, key: str) -> object | None:
    """读取缓存值（JSON 反序列化）；不存在或已过期返回 None。"""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT value, expires_at FROM kv_cache WHERE key = ?", (key,)).fetchone()
    if not row or row["expires_at"] < time.time():
        return None
    try:
        return json.loads(row["value"])
    except ValueError:
        return None


def set_cache(db_path: str, key: str, value, ttl: float) -> None:
    """写入缓存（TTL 秒），顺手清理全部过期项。ttl<=0 时为空操作。"""
    if ttl <= 0:
        return
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO kv_cache (key, value, expires_at) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET
                   value = excluded.value, expires_at = excluded.expires_at""",
            (key, json.dumps(value, ensure_ascii=False), time.time() + ttl),
        )
        c.execute("DELETE FROM kv_cache WHERE expires_at < ?", (time.time(),))


def clear_cache(db_path: str, prefix: str | None = None) -> int:
    """清 kv_cache 表。prefix=None 全清；否则只清前缀匹配的（如 'drpys:'）。"""
    with _lock, _conn(db_path) as c:
        if prefix:
            return c.execute(
                "DELETE FROM kv_cache WHERE key LIKE ?", (f"{prefix}%",)).rowcount
        return c.execute("DELETE FROM kv_cache").rowcount


def get_cache_info(db_path: str) -> dict:
    """各前缀缓存条目数（admin 面板展示）。"""
    out: dict[str, int] = {}
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            """SELECT CASE
                      WHEN key LIKE 'drpys:%' THEN '直链缓存'
                      WHEN key LIKE 'gdc:catalog:%' THEN '目录缓存'
                      WHEN key LIKE 'gdc:sq:%' THEN '搜索去重'
                      ELSE '其他'
                   END AS grp, COUNT(*) AS n
                FROM kv_cache
                GROUP BY grp""").fetchall()
        for r in rows:
            out[r["grp"]] = r["n"]
    return out


# ---- API 调用统计（管理员页面展示 drpys / TMDB 用量） ----

def record_api_call(db_path: str, *, kind: str, endpoint: str = "",
                    duration_ms: int = 0, success: bool = True,
                    error: str = "", meta: dict | None = None) -> None:
    """记录一次外部 API 调用。后台任务，忽略失败（不能让统计影响主流程）。

    管理员可通过 settings.API_LOG_DETAILS 开关控制是否保存完整 request/response：
    - False（默认）：meta 只保留基础字段（keyword/imdb_id/vtype 等），节省空间
    - True：保留完整 request/response 摘要，单字段按 API_LOG_MAX_LEN 截断
    """
    meta = meta or {}
    try:
        from . import settings as _stg, config as _cfg
        _details = bool(_stg.get("API_LOG_DETAILS", default=_cfg.API_LOG_DETAILS))
        _max_len = int(_cfg.API_LOG_MAX_LEN or 0)
    except Exception:
        _details = False
        _max_len = 0

    if not _details:
        # 简略版：只保留基础字段，丢弃 request/response 等大字段
        _KEEP = {"model", "imdb_id", "vtype", "source", "keyword", "query",
                 "cache_hit", "items", "results", "total", "count", "ok", "dup_count"}
        meta = {k: v for k, v in meta.items()
                if k in _KEEP and not isinstance(v, (str, dict, list))
                   or (k in _KEEP and isinstance(v, str) and len(v) < 200)}
        # 保留顶层数字/短字符串，丢掉嵌套 request/response 整包
        meta.pop("request", None)
        meta.pop("response", None)
        meta.pop("error_detail", None)
    else:
        # 详细版：对长字符串截断到 API_LOG_MAX_LEN（0=不截断）
        if _max_len > 0:
            def _truncate(v):
                if isinstance(v, str) and len(v) > _max_len:
                    return v[:_max_len] + f"…[truncated {len(v) - _max_len} chars]"
                if isinstance(v, dict):
                    return {k: _truncate(x) for k, x in v.items()}
                if isinstance(v, list):
                    return [_truncate(x) for x in v]
                return v
            meta = _truncate(meta)

    try:
        with _lock, _conn(db_path) as c:
            c.execute(
                """INSERT INTO api_calls (kind, endpoint, duration_ms, success, error, meta)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (kind, endpoint, int(duration_ms), 1 if success else 0,
                 str(error)[:500],
                 json.dumps(meta or {}, ensure_ascii=False)[:20000]),
            )
    except Exception:
        pass  # 统计失败不影响主流程


def get_api_stats(db_path: str) -> dict:
    """汇总统计（总数 + 成功/失败 + 平均耗时），按 kind 分组。"""
    out: dict[str, dict] = {}
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            """SELECT kind,
                      COUNT(*) AS total,
                      SUM(success) AS ok,
                      AVG(duration_ms) AS avg_ms,
                      MAX(duration_ms) AS max_ms,
                      MIN(duration_ms) AS min_ms
                 FROM api_calls
                GROUP BY kind""").fetchall()
        for r in rows:
            out[r["kind"]] = {
                "total": r["total"],
                "ok": int(r["ok"] or 0),
                "fail": r["total"] - int(r["ok"] or 0),
                "avg_ms": round(r["avg_ms"] or 0, 1),
                "max_ms": int(r["max_ms"] or 0),
                "min_ms": int(r["min_ms"] or 0),
            }
    return out


def get_api_stats_daily(db_path: str, days: int = 14) -> dict:
    """按日 × kind 分组的调用次数（前端图表用）。"""
    rows: list[dict] = []
    with _lock, _conn(db_path) as c:
        raw = c.execute(
            """SELECT substr(created_at, 1, 10) AS day,
                      kind,
                      COUNT(*) AS n,
                      AVG(duration_ms) AS avg_ms
                 FROM api_calls
                WHERE created_at >= datetime('now', 'localtime', ?)
                GROUP BY day, kind
                ORDER BY day ASC""",
            (f"-{days} days",)).fetchall()
        for r in raw:
            rows.append({
                "day": r["day"],
                "kind": r["kind"],
                "n": r["n"],
                "avg_ms": round(r["avg_ms"] or 0, 1),
            })
    return {"days": days, "series": rows}


def get_api_stats_recent(db_path: str, limit: int = 30) -> list[dict]:
    """最近 N 条调用记录（管理页查看详情用）。"""
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            """SELECT id, kind, endpoint, duration_ms, success, error, meta, created_at
                 FROM api_calls
                ORDER BY id DESC LIMIT ?""",
            (limit,)).fetchall()
        return [dict(r) for r in rows]


def prune_api_calls(db_path: str, keep_days: int = 30) -> int:
    """清理 N 天前的旧记录，返回删除数。"""
    with _lock, _conn(db_path) as c:
        return c.execute(
            """DELETE FROM api_calls
               WHERE created_at < datetime('now', 'localtime', ?)""",
            (f"-{keep_days} days",)).rowcount


# ---- 用户体系（注册/登录/Add-on 令牌/配额） ----

_USER_FIELDS = frozenset({"role", "tier", "disabled", "password_hash",
                          "stream_token", "email"})


def create_user(db_path: str, email: str, password_hash: str, role: str,
                tier: str, stream_token: str) -> dict:
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO users (id, email, password_hash, role, tier, stream_token)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (uuid.uuid4().hex, email, password_hash, role, tier, stream_token),
        )
    return get_user_by_email(db_path, email)


def get_user(db_path: str, user_id: str) -> dict | None:
    with _lock, _conn(db_path) as c:
        row = c.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return dict(row) if row else None


def get_user_by_email(db_path: str, email: str) -> dict | None:
    with _lock, _conn(db_path) as c:
        row = c.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    return dict(row) if row else None


def get_user_by_stream_token(db_path: str, token: str) -> dict | None:
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT * FROM users WHERE stream_token = ?", (token,)).fetchone()
    return dict(row) if row else None


def list_users(db_path: str) -> list[dict]:
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            "SELECT * FROM users ORDER BY created_at, id").fetchall()
    return [dict(r) for r in rows]


def count_users(db_path: str) -> int:
    with _lock, _conn(db_path) as c:
        row = c.execute("SELECT COUNT(*) AS n FROM users").fetchone()
    return row["n"]


def update_user(db_path: str, user_id: str, **fields) -> bool:
    """更新用户字段（白名单校验）。返回用户是否存在。"""
    bad = set(fields) - _USER_FIELDS
    if bad:
        raise ValueError(f"非法用户字段: {bad}")
    sets = ", ".join(f"{k} = ?" for k in fields)
    with _lock, _conn(db_path) as c:
        cur = c.execute(f"UPDATE users SET {sets} WHERE id = ?",
                        (*fields.values(), user_id))
    return cur.rowcount > 0


def delete_user(db_path: str, user_id: str) -> bool:
    """删除用户及其会话/用量/风控记录。"""
    with _lock, _conn(db_path) as c:
        cur = c.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if cur.rowcount:
            c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            c.execute("DELETE FROM daily_usage WHERE user_id = ?", (user_id,))
            c.execute("DELETE FROM abuse_events WHERE user_id = ?", (user_id,))
    return cur.rowcount > 0


# ---- 反滥用：临时封禁与审计事件 ----

def ban_user(db_path: str, user_id: str, hours: float, reason: str = "",
             kind: str = "", ip: str = "", strikes: int | None = None,
             level: int = 0) -> float:
    """临时处罚用户，返回结束时间（unix ts）。

    hours 为处罚时长；strikes/level 由反滥用分级逻辑传入（手动调用可省略）。
    重复处罚以最后一次为准，ban_count 累计触发次数。
    """
    now = time.time()
    until = now + max(1.0 / 60, float(hours)) * 3600
    with _lock, _conn(db_path) as c:
        c.execute(
            """UPDATE users SET banned_until = ?, ban_reason = ?,
                   ban_level = ?, ban_count = ban_count + 1,
                   strike_count = COALESCE(?, strike_count),
                   last_strike_at = ?
               WHERE id = ?""",
            (until, reason, int(level), strikes, now, user_id),
        )
        c.execute(
            """INSERT INTO abuse_events (user_id, kind, detail, ip)
               VALUES (?, ?, ?, ?)""",
            (user_id, kind, reason, ip),
        )
    return until


def unban_user(db_path: str, user_id: str) -> bool:
    """解除临时处罚，并清零分级计数（管理员人工放行视为重新开始）。"""
    with _lock, _conn(db_path) as c:
        cur = c.execute(
            """UPDATE users SET banned_until = 0, ban_reason = '',
                   ban_level = 0, strike_count = 0, last_strike_at = 0
               WHERE id = ?""",
            (user_id,))
    return cur.rowcount > 0


def list_abuse_events(db_path: str, limit: int = 50) -> list[dict]:
    """最近的反滥用触发记录（带邮箱，供管理页展示）。"""
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            """SELECT e.id, e.user_id, u.email, e.kind, e.detail, e.ip,
                      e.created_at
                 FROM abuse_events e LEFT JOIN users u ON u.id = e.user_id
                ORDER BY e.id DESC LIMIT ?""",
            (limit,)).fetchall()
        return [dict(r) for r in rows]


def prune_abuse_events(db_path: str, keep_days: int = 90) -> int:
    """清理 N 天前的反滥用记录，返回删除数。"""
    with _lock, _conn(db_path) as c:
        return c.execute(
            """DELETE FROM abuse_events
               WHERE created_at < datetime('now', 'localtime', ?)""",
            (f"-{keep_days} days",)).rowcount


# ---- 会话（token 明文不落库，仅存 sha256） ----

def create_session(db_path: str, token: str, user_id: str, ttl: float) -> None:
    from .auth import token_hash
    with _lock, _conn(db_path) as c:
        c.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
            (token_hash(token), user_id, time.time() + ttl),
        )


def get_session_user(db_path: str, token: str) -> dict | None:
    """按会话 token 取用户；过期/用户被禁用返回 None。"""
    from .auth import token_hash
    with _lock, _conn(db_path) as c:
        row = c.execute(
            """SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = ? AND s.expires_at > ? AND u.disabled = 0""",
            (token_hash(token), time.time()),
        ).fetchone()
    return dict(row) if row else None


def delete_session(db_path: str, token: str) -> None:
    from .auth import token_hash
    with _lock, _conn(db_path) as c:
        c.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))


def delete_user_sessions(db_path: str, user_id: str) -> None:
    with _lock, _conn(db_path) as c:
        c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))


# ---- 每日播放 / 目录搜索配额（本地时区按天计） ----

def incr_stremio_search_count(db_path: str, user_id: str) -> int:
    """当日 Stremio 搜索次数 +1，返回累计值。"""
    day = time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO daily_usage (user_id, day, stremio_search_count)
               VALUES (?, ?, 1)
               ON CONFLICT(user_id, day) DO UPDATE SET
                   stremio_search_count = stremio_search_count + 1""",
            (user_id, day),
        )
        row = c.execute(
            "SELECT stremio_search_count FROM daily_usage "
            "WHERE user_id = ? AND day = ?", (user_id, day),
        ).fetchone()
    return row["stremio_search_count"]


def get_stremio_search_count(db_path: str, user_id: str,
                             day: str | None = None) -> int:
    day = day or time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT stremio_search_count FROM daily_usage "
            "WHERE user_id = ? AND day = ?", (user_id, day)).fetchone()
    return row["stremio_search_count"] if row else 0


def get_stremio_search_total(db_path: str, user_id: str) -> int:
    """该用户历史累计 Stremio 搜索次数（全部日期求和）。"""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT COALESCE(SUM(stremio_search_count), 0) AS s FROM daily_usage "
            "WHERE user_id = ?", (user_id,)).fetchone()
    return row["s"] if row else 0


def _stremio_search_key(user_id: str, query: str) -> str:
    digest = hashlib.sha1(
        (query or "").strip().lower().encode("utf-8")).hexdigest()[:16]
    return f"gdc:sq:{user_id}:{digest}"


def stremio_search_recent(db_path: str, user_id: str, query: str) -> bool:
    """该用户最近（去重窗口内）是否已用相同关键词搜索过。"""
    if not (query or "").strip():
        return False
    return get_cache(db_path, _stremio_search_key(user_id, query)) is not None


def count_stremio_search(db_path: str, user_id: str, query: str,
                         window: float = 30.0) -> int:
    """记录一次 Stremio 搜索并返回当日累计次数。

    Stremio 一次搜索会同时请求电影/剧集两个 search 目录；用短期缓存
    (user_id + 关键词) 去重，避免同一次搜索被计成两次。window 秒内
    相同关键词只计一次。返回的是去重后的当日累计值。
    """
    if not (query or "").strip():
        return incr_stremio_search_count(db_path, user_id)
    key = _stremio_search_key(user_id, query)
    if get_cache(db_path, key) is not None:
        return get_stremio_search_count(db_path, user_id)
    set_cache(db_path, key, 1, window)
    return incr_stremio_search_count(db_path, user_id)


def incr_play_count(db_path: str, user_id: str) -> int:
    """当日播放次数 +1（Stremio 请求命中可用流时计），返回累计值。"""
    day = time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        # RETURNING 需要 SQLite 3.35+，降级到 3.34 兼容：先 upsert 再 SELECT。
        # 全局 _lock 保证两步之间无并发写入。
        c.execute(
            """INSERT INTO daily_usage (user_id, day, play_count) VALUES (?, ?, 1)
               ON CONFLICT(user_id, day) DO UPDATE SET
                   play_count = play_count + 1""",
            (user_id, day),
        )
        row = c.execute(
            "SELECT play_count FROM daily_usage WHERE user_id = ? AND day = ?",
            (user_id, day),
        ).fetchone()
    return row["play_count"]


def get_play_count(db_path: str, user_id: str, day: str | None = None) -> int:
    day = day or time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT play_count FROM daily_usage WHERE user_id = ? AND day = ?",
            (user_id, day)).fetchone()
    return row["play_count"] if row else 0


def get_play_total(db_path: str, user_id: str) -> int:
    """该用户历史累计播放次数（全部日期求和）。"""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT COALESCE(SUM(play_count), 0) AS s FROM daily_usage "
            "WHERE user_id = ?", (user_id,)).fetchone()
    return row["s"] if row else 0


# ---- 运行时可编辑配置（管理员面板） ----

def get_setting(db_path: str, key: str):
    with _lock, _conn(db_path) as c:
        row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if not row:
        return None
    try:
        return json.loads(row["value"])
    except ValueError:
        return None


def set_setting(db_path: str, key: str, value) -> None:
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO settings (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def all_settings(db_path: str) -> dict:
    with _lock, _conn(db_path) as c:
        rows = c.execute("SELECT key, value FROM settings").fetchall()
    out = {}
    for r in rows:
        try:
            out[r["key"]] = json.loads(r["value"])
        except ValueError:
            continue
    return out
