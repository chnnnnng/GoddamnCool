"""SQLite 存储：凭证（Fernet 加密）与转存任务（阶段 3 建记录，阶段 4 执行）。"""
import hashlib
import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from cryptography.fernet import Fernet

_lock = threading.Lock()
_fernet: Fernet | None = None

# 转存任务状态机（需求第 7 条六态）
TASK_STATUSES = ("PENDING", "SUBMITTING", "PROCESSING", "COMPLETED", "FAILED", "EXPIRED")


def _conn(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(db_path)
    c.row_factory = sqlite3.Row
    return c


def init(db_path: str, secret_key: str) -> None:
    global _fernet
    _fernet = Fernet(secret_key.encode())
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
                   key TEXT PRIMARY KEY,          -- 搜索结果/分享详情等缓存键
                   value TEXT NOT NULL,           -- JSON 序列化内容
                   expires_at REAL NOT NULL       -- unix ts，TTL 过期
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS name_issues (
                   name TEXT PRIMARY KEY,            -- 原始文件名（去重键）
                   source TEXT NOT NULL DEFAULT '',  -- 来源：sample 采样/search 搜索/task 任务
                   hits INTEGER NOT NULL DEFAULT 1,  -- 累计出现次数
                   first_seen TEXT DEFAULT (datetime('now', 'localtime')),
                   last_seen TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS api_calls (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   kind TEXT NOT NULL,                  -- pansou / tmdb / llm
                   endpoint TEXT NOT NULL DEFAULT '',   -- 细分：llm.chat / tmdb.movie / pansou.search
                   duration_ms INTEGER NOT NULL DEFAULT 0,
                   success INTEGER NOT NULL DEFAULT 1,  -- 1=成功 0=失败
                   error TEXT NOT NULL DEFAULT '',
                   meta TEXT NOT NULL DEFAULT '',       -- JSON 附加上下文（model / query 等）
                   created_at TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        c.execute("CREATE INDEX IF NOT EXISTS idx_api_calls_kind ON api_calls(kind)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_api_calls_created ON api_calls(created_at)")
        c.execute(
            """CREATE TABLE IF NOT EXISTS transfer_tasks (
                   id TEXT PRIMARY KEY,               -- uuid4 hex，防猜测遍历
                   video_type TEXT NOT NULL,          -- movie / series
                   imdb_id TEXT NOT NULL,
                   season INTEGER,
                   episode INTEGER,
                   title TEXT NOT NULL,               -- 影片标题（TMDB）
                   candidate_title TEXT NOT NULL,     -- 候选资源标题
                   share_url TEXT NOT NULL,
                   passcode TEXT NOT NULL DEFAULT '',
                   source TEXT NOT NULL DEFAULT '',
                   mode TEXT NOT NULL DEFAULT 'episode',  -- 阶段5：episode 指定集 / whole 整包 / picks 所选多集
                   picks TEXT NOT NULL DEFAULT '',    -- 阶段6：picks 模式所选文件 fid 列表（JSON，参与幂等键）
                   status TEXT NOT NULL DEFAULT 'PENDING',
                   error TEXT NOT NULL DEFAULT '',
                   target_fid TEXT NOT NULL DEFAULT '',   -- 阶段4：转存后文件 fid
                   result_json TEXT NOT NULL DEFAULT '',  -- 阶段4：定位到的文件信息
                   quark_task_id TEXT NOT NULL DEFAULT '', -- 阶段4：夸克侧任务 ID（重启恢复用）
                   attempts INTEGER NOT NULL DEFAULT 0,   -- 阶段4：瞬时错误已尝试次数
                   created_at TEXT DEFAULT (datetime('now', 'localtime')),
                   updated_at TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        # 迁移：旧库（阶段 3 建）缺阶段 4/5 新列时补齐
        cols = {r["name"] for r in c.execute("PRAGMA table_info(transfer_tasks)")}
        for col, decl in (("target_fid", "TEXT NOT NULL DEFAULT ''"),
                          ("result_json", "TEXT NOT NULL DEFAULT ''"),
                          ("quark_task_id", "TEXT NOT NULL DEFAULT ''"),
                          ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                          ("mode", "TEXT NOT NULL DEFAULT 'episode'"),
                          ("picks", "TEXT NOT NULL DEFAULT ''")):
            if col not in cols:
                c.execute(f"ALTER TABLE transfer_tasks ADD COLUMN {col} {decl}")
        # 多用户（阶段 8）：任务归属。'' 为旧版全局任务（无用户上下文）。
        if "user_id" not in cols:
            c.execute("ALTER TABLE transfer_tasks ADD COLUMN "
                      "user_id TEXT NOT NULL DEFAULT ''")
        c.execute(
            """CREATE TABLE IF NOT EXISTS users (
                   id TEXT PRIMARY KEY,              -- uuid4 hex
                   email TEXT NOT NULL UNIQUE,       -- 登录名（暂不做邮箱验证）
                   password_hash TEXT NOT NULL,      -- pbkdf2 迭代哈希
                   role TEXT NOT NULL DEFAULT 'user',    -- user / admin
                   tier TEXT NOT NULL DEFAULT 'lite',    -- lite（每日配额）/ pro
                   stream_token TEXT NOT NULL UNIQUE,    -- 每用户 Stremio Add-on 地址令牌
                   save_dir TEXT NOT NULL DEFAULT '',    -- 用户自己的转存保存目录（空=服务器默认）
                   tmdb_key_enc TEXT NOT NULL DEFAULT '',-- 已废弃：TMDB key 由管理员统一配置
                   disabled INTEGER NOT NULL DEFAULT 0,
                   created_at TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        # 迁移：旧库 users 缺 save_dir 列时补齐
        ucols = {r["name"] for r in c.execute("PRAGMA table_info(users)")}
        if "save_dir" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN save_dir TEXT NOT NULL DEFAULT ''")
        # 临时封禁（反滥用）：banned_until 为 unix ts，0 表示未封禁；
        # disabled 仍是管理员永久禁用，两者独立。
        if "banned_until" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN "
                      "banned_until REAL NOT NULL DEFAULT 0")
        if "ban_reason" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN "
                      "ban_reason TEXT NOT NULL DEFAULT ''")
        if "ban_count" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN "
                      "ban_count INTEGER NOT NULL DEFAULT 0")
        # 分级处罚：ban_level 1=短冷却 2=封禁 3=累犯重罚；
        # strike_count/last_strike_at 用于在窗口内累加违规次数。
        if "ban_level" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN "
                      "ban_level INTEGER NOT NULL DEFAULT 0")
        if "strike_count" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN "
                      "strike_count INTEGER NOT NULL DEFAULT 0")
        if "last_strike_at" not in ucols:
            c.execute("ALTER TABLE users ADD COLUMN "
                      "last_strike_at REAL NOT NULL DEFAULT 0")
        # 反滥用审计：每次触发封禁都留痕，便于事后复核误判与调参。
        c.execute(
            """CREATE TABLE IF NOT EXISTS abuse_events (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   user_id TEXT NOT NULL,
                   kind TEXT NOT NULL,               -- rate / heavy / ip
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
            """CREATE TABLE IF NOT EXISTS user_cookies (
                   user_id TEXT PRIMARY KEY,
                   cookie_enc TEXT NOT NULL,
                   updated_at TEXT DEFAULT (datetime('now', 'localtime'))
               )"""
        )
        c.execute(
            """CREATE TABLE IF NOT EXISTS daily_usage (
                   user_id TEXT NOT NULL,
                   day TEXT NOT NULL,                -- 'YYYY-MM-DD'（本地时区）
                   search_count INTEGER NOT NULL DEFAULT 0,
                   transfer_count INTEGER NOT NULL DEFAULT 0,
                   play_count INTEGER NOT NULL DEFAULT 0,
                   stremio_search_count INTEGER NOT NULL DEFAULT 0,
                   PRIMARY KEY (user_id, day)
               )"""
        )
        # 迁移：旧库 daily_usage 缺列时补齐
        dcols = {r["name"] for r in c.execute("PRAGMA table_info(daily_usage)")}
        if "transfer_count" not in dcols:
            c.execute("ALTER TABLE daily_usage "
                      "ADD COLUMN transfer_count INTEGER NOT NULL DEFAULT 0")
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
        c.execute(
            """CREATE TABLE IF NOT EXISTS file_parses (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   original_path TEXT NOT NULL DEFAULT '',  -- 含目录的原始文件路径（去重辅助）
                   original_name TEXT NOT NULL,              -- basename
                   parse_method TEXT NOT NULL,               -- rule / ai / ai_title_only
                   structured_info TEXT NOT NULL DEFAULT '{}',-- JSON：title/year/season/episode/resolution/source/codec/audio/group
                   canonical_name TEXT NOT NULL DEFAULT '',
                   source_scene TEXT NOT NULL,               -- search / inspect / ai_review / ai_parse / transfer
                   source_key TEXT NOT NULL DEFAULT '',      -- 分享 URL / 任务 ID / 候选 title 等
                   created_at TEXT DEFAULT (datetime('now', 'localtime')),
                   UNIQUE(original_path, source_scene)
               )"""
        )
        c.execute(
            """CREATE INDEX IF NOT EXISTS idx_file_parses_name_scene
               ON file_parses (original_name, source_scene)"""
        )
        c.execute(
            """CREATE INDEX IF NOT EXISTS idx_file_parses_canonical
               ON file_parses (canonical_name)"""
        )
        # file_index：一次成功的 Stremio 播放命中后写入的 O(1) 快路径映射。
        # 下次同 imdb_id+季集直接 fid→play，彻底绕开标盘搜索 + 标题匹配。
        # season/episode 为 NULL 表示 movie 或请求未指定集；partial unique index
        # 处理 NULL 多值等价冲突（SQLite 允许 UNIQUE 列存多个 NULL，
        # 用辅助列 _season_idx / _episode_idx 把 NULL 归一到 -1 解决）。
        c.execute(
            """CREATE TABLE IF NOT EXISTS file_index (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   user_id TEXT NOT NULL,
                   imdb_id TEXT NOT NULL,
                   vtype TEXT NOT NULL,
                   season INTEGER,
                   episode INTEGER,
                   _season_idx INTEGER NOT NULL,    -- season 为 NULL 时存 -1
                   _episode_idx INTEGER NOT NULL,   -- episode 为 NULL 时存 -1
                   fid TEXT NOT NULL,
                   filename TEXT NOT NULL DEFAULT '',
                   source TEXT NOT NULL DEFAULT 'task',
                   created_at TEXT DEFAULT (datetime('now', 'localtime')),
                   last_hit_at TEXT DEFAULT (datetime('now', 'localtime')),
                   hit_count INTEGER NOT NULL DEFAULT 1,
                   UNIQUE(user_id, imdb_id, vtype, _season_idx, _episode_idx)
               )"""
        )


def _encrypt(cookie: str) -> str:
    return _fernet.encrypt(cookie.encode()).decode()


def _decrypt(blob: str) -> str:
    return _fernet.decrypt(blob.encode()).decode()


# ---- 转存任务（阶段 3：创建与查询；阶段 4：状态机推进） ----

def find_active_task(db_path: str, *, share_url: str, imdb_id: str,
                     season: int | None, episode: int | None,
                     picks: list[str] | None, user_id: str) -> dict | None:
    """查找幂等键相同的活跃任务（供路由在配额校验前判断"本次是否为复用"）。"""
    picks_key = json.dumps(sorted(picks), ensure_ascii=False) if picks else ""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            """SELECT * FROM transfer_tasks
               WHERE share_url = ? AND imdb_id = ? AND user_id = ?
                 AND IFNULL(season, -1) = IFNULL(?, -1)
                 AND IFNULL(episode, -1) = IFNULL(?, -1)
                 AND picks = ?
                 AND status IN ('PENDING', 'SUBMITTING', 'PROCESSING')""",
            (share_url, imdb_id, user_id, season, episode, picks_key),
        ).fetchone()
    return dict(row) if row else None


def create_task(db_path: str, *, vtype: str, imdb_id: str, season: int | None,
                episode: int | None, title: str, candidate_title: str,
                share_url: str, passcode: str = "", source: str = "",
                mode: str = "episode", picks: list[str] | None = None,
                user_id: str = "") -> tuple[dict, bool]:
    """创建转存任务。幂等：同用户 + 同分享链接 + 同影片/集数 + 同 picks 存在活跃任务时直接复用。

    mode="whole" 表示整包转存（season/episode 记为 None）；
    mode="picks" 表示按所选 fid 列表转存（picks 排序后 JSON 作为幂等键的一部分）；
    user_id 为空串表示旧版全局任务（无用户上下文）；
    返回 (task, created)。
    """
    picks_key = json.dumps(sorted(picks), ensure_ascii=False) if picks else ""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            """SELECT * FROM transfer_tasks
               WHERE share_url = ? AND imdb_id = ? AND user_id = ?
                 AND IFNULL(season, -1) = IFNULL(?, -1)
                 AND IFNULL(episode, -1) = IFNULL(?, -1)
                 AND picks = ?
                 AND status IN ('PENDING', 'SUBMITTING', 'PROCESSING')""",
            (share_url, imdb_id, user_id, season, episode, picks_key),
        ).fetchone()
        if row:
            return dict(row), False
        task_id = uuid.uuid4().hex
        c.execute(
            """INSERT INTO transfer_tasks
                   (id, video_type, imdb_id, season, episode, title,
                    candidate_title, share_url, passcode, source, mode, picks,
                    user_id, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING')""",
            (task_id, vtype, imdb_id, season, episode, title,
             candidate_title, share_url, passcode, source, mode, picks_key,
             user_id),
        )
    return get_task(db_path, task_id), True


def get_task(db_path: str, task_id: str) -> dict | None:
    with _lock, _conn(db_path) as c:
        row = c.execute("SELECT * FROM transfer_tasks WHERE id = ?", (task_id,)).fetchone()
    return dict(row) if row else None


def list_tasks(db_path: str, limit: int = 50) -> list[dict]:
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            "SELECT * FROM transfer_tasks ORDER BY created_at DESC, id LIMIT ?",
            (limit,)).fetchall()
    return [dict(r) for r in rows]


def list_tasks_by_user(db_path: str, user_id: str, limit: int = 50) -> list[dict]:
    """某用户的任务列表（创建时间倒序），用户面板展示用。"""
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            """SELECT * FROM transfer_tasks WHERE user_id = ?
               ORDER BY created_at DESC, id DESC LIMIT ?""",
            (user_id, limit)).fetchall()
    return [dict(r) for r in rows]


def count_tasks_grouped(db_path: str) -> dict[str, int]:
    """按 user_id 统计任务数（管理页用户列表用）。"""
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            "SELECT user_id, COUNT(*) AS n FROM transfer_tasks GROUP BY user_id"
        ).fetchall()
    return {r["user_id"]: r["n"] for r in rows}


def update_task_status(db_path: str, task_id: str, status: str, error: str = "") -> bool:
    """推进任务状态（阶段 4 使用）。status 必须为六态之一，返回是否更新成功。"""
    if status not in TASK_STATUSES:
        raise ValueError(f"非法任务状态: {status}")
    with _lock, _conn(db_path) as c:
        cur = c.execute(
            """UPDATE transfer_tasks
               SET status = ?, error = ?, updated_at = datetime('now', 'localtime')
               WHERE id = ?""",
            (status, error, task_id),
        )
    return cur.rowcount > 0


_TASK_FIELDS = frozenset({"target_fid", "result_json", "quark_task_id",
                          "attempts", "error"})


def set_task_fields(db_path: str, task_id: str, **fields) -> bool:
    """更新任务的扩展字段（白名单校验），供 Worker 记录夸克任务 ID、定位结果等。"""
    bad = set(fields) - _TASK_FIELDS
    if bad:
        raise ValueError(f"非法任务字段: {bad}")
    sets = ", ".join(f"{k} = ?" for k in fields)
    with _lock, _conn(db_path) as c:
        cur = c.execute(
            f"""UPDATE transfer_tasks
                SET {sets}, updated_at = datetime('now', 'localtime')
                WHERE id = ?""",
            (*fields.values(), task_id),
        )
    return cur.rowcount > 0


def claim_task(db_path: str, task_id: str, from_status: str, to_status: str,
               error: str = "") -> bool:
    """原子状态认领：仅当当前状态为 from_status 时推进到 to_status。"""
    if to_status not in TASK_STATUSES:
        raise ValueError(f"非法任务状态: {to_status}")
    with _lock, _conn(db_path) as c:
        cur = c.execute(
            """UPDATE transfer_tasks
               SET status = ?, error = ?, updated_at = datetime('now', 'localtime')
               WHERE id = ? AND status = ?""",
            (to_status, error, task_id, from_status),
        )
    return cur.rowcount > 0


def list_tasks_by_status(db_path: str, statuses: list[str]) -> list[dict]:
    qs = ",".join("?" for _ in statuses)
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            f"SELECT * FROM transfer_tasks WHERE status IN ({qs}) "
            "ORDER BY created_at, id", statuses).fetchall()
    return [dict(r) for r in rows]


def get_tasks_for_video(db_path: str, vtype: str, imdb_id: str,
                        season: int | None, episode: int | None,
                        user_id: str | None = None) -> list[dict]:
    """按影片（含季集）查询任务，创建时间倒序——Stream 引导流展示进度用。

    整包任务（mode='whole'）覆盖该影片全部集数，一并返回。
    user_id=None 不过滤（兼容旧调用）；'' 仅旧版全局任务；其他值按用户隔离。"""
    sql = """SELECT * FROM transfer_tasks
             WHERE video_type = ? AND imdb_id = ?
               AND ((IFNULL(season, -1) = IFNULL(?, -1)
                     AND IFNULL(episode, -1) = IFNULL(?, -1)) OR mode = 'whole')"""
    params: list = [vtype, imdb_id, season, episode]
    if user_id is not None:
        sql += " AND user_id = ?"
        params.append(user_id)
    sql += " ORDER BY created_at DESC, id DESC LIMIT 5"
    with _lock, _conn(db_path) as c:
        rows = c.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


# ---- file_index：Stremio 命中快路径缓存 ----

def _se_idx(s: int | None) -> int:
    return -1 if s is None else s


def get_file_index(db_path: str, *, user_id: str, imdb_id: str,
                   vtype: str, season: int | None,
                   episode: int | None) -> dict | None:
    """查询 file_index 快路径；命中则同时刷 hit_count / last_hit_at。
    返回 {"fid", "filename", "source"} 或 None。"""
    uid = user_id or ""
    s_idx, e_idx = _se_idx(season), _se_idx(episode)
    with _lock, _conn(db_path) as c:
        row = c.execute(
            """SELECT fid, filename, source FROM file_index
               WHERE user_id = ? AND imdb_id = ? AND vtype = ?
                 AND _season_idx = ? AND _episode_idx = ?""",
            (uid, imdb_id, vtype, s_idx, e_idx),
        ).fetchone()
        if row is None:
            return None
        c.execute(
            """UPDATE file_index SET last_hit_at = datetime('now', 'localtime'),
                                      hit_count = hit_count + 1
               WHERE user_id = ? AND imdb_id = ? AND vtype = ?
                 AND _season_idx = ? AND _episode_idx = ?""",
            (uid, imdb_id, vtype, s_idx, e_idx),
        )
    return {"fid": row["fid"], "filename": row["filename"],
            "source": row["source"]}


def upsert_file_index(db_path: str, *, user_id: str, imdb_id: str,
                      vtype: str, season: int | None,
                      episode: int | None, fid: str, filename: str,
                      source: str = "matcher") -> None:
    """写入 file_index。同影片同季集已存在时覆盖 fid + 重置 hit_count=1。"""
    uid = user_id or ""
    s_idx, e_idx = _se_idx(season), _se_idx(episode)
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO file_index
                   (user_id, imdb_id, vtype, season, episode,
                    _season_idx, _episode_idx, fid, filename, source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id, imdb_id, vtype,
                            _season_idx, _episode_idx)
               DO UPDATE SET
                   fid = excluded.fid,
                   filename = excluded.filename,
                   source = excluded.source,
                   hit_count = 1,
                   created_at = datetime('now', 'localtime'),
                   last_hit_at = datetime('now', 'localtime')""",
            (uid, imdb_id, vtype, season, episode,
             s_idx, e_idx, fid, filename or "", source[:16]),
        )


def delete_file_index_for_user(db_path: str, user_id: str) -> int:
    """清理某用户全部 file_index（重新绑定 Cookie 时调用，防 fid 残留）。"""
    with _lock, _conn(db_path) as c:
        return c.execute(
            "DELETE FROM file_index WHERE user_id = ?", (user_id,)).rowcount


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


# ---- 名称解析问题名单（无标题文件名，管理员跟进） ----

def record_name_issue(db_path: str, name: str, source: str = "search") -> None:
    """记录无法解析出标题的文件名（去重累计，供管理员跟进名称解析器）。"""
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO name_issues (name, source) VALUES (?, ?)
               ON CONFLICT(name) DO UPDATE SET
                   source = excluded.source, hits = hits + 1,
                   last_seen = datetime('now', 'localtime')""",
            (name[:300], source[:16]),
        )


def list_name_issues(db_path: str, limit: int = 2000) -> list[dict]:
    """解析问题文件名清单（最近出现优先）。"""
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            """SELECT name, source, hits, first_seen, last_seen
               FROM name_issues ORDER BY last_seen DESC, hits DESC LIMIT ?""",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


# ---- 文件解析资料库（需求第 4 条：原始文件名 → 解析方式 → 结构化信息 → 规范名） ----

def record_file_parse(db_path: str, *, original_path: str = "",
                      original_name: str, parse_method: str,
                      structured_info: dict, canonical_name: str = "",
                      source_scene: str, source_key: str = "") -> None:
    """写入一条文件解析记录（去重同 original_path+source_scene）。"""
    method = parse_method[:16]
    if method not in {"rule", "ai", "ai_title_only"}:
        method = "rule"
    scene = source_scene[:24]
    if scene not in {"search", "inspect", "ai_review", "ai_parse", "transfer"}:
        scene = "search"
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO file_parses (original_path, original_name,
                   parse_method, structured_info, canonical_name,
                   source_scene, source_key)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(original_path, source_scene) DO UPDATE SET
                   parse_method = excluded.parse_method,
                   structured_info = excluded.structured_info,
                   canonical_name = excluded.canonical_name,
                   source_key = excluded.source_key""",
            (original_path[:300], original_name[:300], method,
             json.dumps(structured_info, ensure_ascii=False),
             canonical_name[:300], scene, source_key[:200]),
        )


# ---- 通用 KV 缓存（搜索结果 / 分享详情，TTL 过期） ----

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
    """清 kv_cache 表。prefix=None 全清；否则只清前缀匹配的（如 'search:' / 'llm:'）。"""
    with _lock, _conn(db_path) as c:
        if prefix:
            return c.execute(
                "DELETE FROM kv_cache WHERE key LIKE ?", (f"{prefix}%",)).rowcount
        return c.execute("DELETE FROM kv_cache").rowcount


def get_chain_cache(db_path: str, cache_key: str) -> dict | None:
    """chain 层统一缓存读取。

    优先级：先读 ai_enhanced=True 的，没有再读 ai_enhanced=False 的。
    返回 None 表示都 miss；否则返回 {data, ai_enhanced}。"""
    with _lock, _conn(db_path) as c:
        rows = c.execute(
            "SELECT value, expires_at FROM kv_cache WHERE key LIKE ? ORDER BY expires_at DESC",
            (f"{cache_key}%",)).fetchall()
        for r in rows:
            if r["expires_at"] < time.time():
                continue
            try:
                obj = json.loads(r["value"])
            except Exception:
                continue
            return {"data": obj.get("data"), "ai_enhanced": bool(obj.get("ai_enhanced"))}
    return None


def set_chain_cache(db_path: str, cache_key: str, data: dict, *,
                    ai_enhanced: bool, ttl: float) -> None:
    """chain 层统一缓存写入。

    同时写两份 key（ai 后缀 / 普通后缀），让 Base/AISearchChain 各自按优先级匹配。
    ai_enhanced=True 时会把旧的普通缓存**替换**掉——用户明确升级到 AI 结果了。"""
    payload = json.dumps({"data": data, "ai_enhanced": ai_enhanced},
                         ensure_ascii=False)
    t = time.time() + ttl
    with _lock, _conn(db_path) as c:
        if ai_enhanced:
            # 写 ai 版本 + 覆盖普通版本（用 AI 结果替换旧普通结果）
            c.execute(
                """INSERT INTO kv_cache (key, value, expires_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                 expires_at = excluded.expires_at""",
                (cache_key + ":ai", payload, t))
            c.execute(
                """INSERT INTO kv_cache (key, value, expires_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                 expires_at = excluded.expires_at""",
                (cache_key, payload, t))
        else:
            # 只写普通版本（ai_enhanced=False）
            c.execute(
                """INSERT INTO kv_cache (key, value, expires_at) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                                                 expires_at = excluded.expires_at""",
                (cache_key, payload, t))
        c.execute("DELETE FROM kv_cache WHERE expires_at < ?", (time.time(),))


def get_cache_info(db_path: str) -> dict:
    """各前缀缓存条目数（admin 面板展示）。"""
    out: dict[str, int] = {}
    with _lock, _conn(db_path) as c:
        # 按前缀分组统计
        rows = c.execute(
            """SELECT CASE
                      WHEN key LIKE 'search:%' THEN '搜索缓存'
                      WHEN key LIKE 'llm:%'    THEN 'LLM 缓存'
                      WHEN key LIKE 'tmdb:%'   THEN 'TMDB 元数据缓存'
                      ELSE '其他'
                   END AS grp, COUNT(*) AS n
                FROM kv_cache
                GROUP BY grp""").fetchall()
        for r in rows:
            out[r["grp"]] = r["n"]
    return out


# ---- API 调用统计（管理员页面展示 PanSou/TMDB/LLM 用量） ----

def record_api_call(db_path: str, *, kind: str, endpoint: str = "",
                    duration_ms: int = 0, success: bool = True,
                    error: str = "", meta: dict | None = None) -> None:
    """记录一次外部 API 调用。后台任务，忽略失败（不能让统计影响主流程）。

    管理员可通过 settings.API_LOG_DETAILS 开关控制是否保存完整 request/response：
    - False（默认）：meta 只保留基础字段（model/imdb_id/vtype 等），节省空间
    - True：保留完整 prompt + response 摘要，单字段按 API_LOG_MAX_LEN 截断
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


# ---- 用户体系（阶段 8：注册/登录/隔离 Cookie/配额/运行时配置） ----

_USER_FIELDS = frozenset({"role", "tier", "disabled", "password_hash",
                          "stream_token", "email", "save_dir"})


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
    """删除用户及其会话/Cookie/用量记录（转存任务保留作审计）。"""
    with _lock, _conn(db_path) as c:
        cur = c.execute("DELETE FROM users WHERE id = ?", (user_id,))
        if cur.rowcount:
            c.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
            c.execute("DELETE FROM user_cookies WHERE user_id = ?", (user_id,))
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


# ---- 每用户网盘 Cookie ----

def save_user_cookie(db_path: str, user_id: str, cookie: str) -> None:
    with _lock, _conn(db_path) as c:
        c.execute(
            """INSERT INTO user_cookies (user_id, cookie_enc, updated_at)
               VALUES (?, ?, datetime('now', 'localtime'))
               ON CONFLICT(user_id) DO UPDATE SET
                   cookie_enc = excluded.cookie_enc,
                   updated_at = excluded.updated_at""",
            (user_id, _encrypt(cookie)),
        )


def load_user_cookie(db_path: str, user_id: str) -> str | None:
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT cookie_enc FROM user_cookies WHERE user_id = ?",
            (user_id,)).fetchone()
    return _decrypt(row["cookie_enc"]) if row else None


def delete_user_cookie(db_path: str, user_id: str) -> bool:
    with _lock, _conn(db_path) as c:
        cur = c.execute("DELETE FROM user_cookies WHERE user_id = ?", (user_id,))
    return cur.rowcount > 0


# ---- 每日搜索/转存配额（本地时区按天计） ----

def incr_search_count(db_path: str, user_id: str) -> int:
    """当日搜索次数 +1，返回累计值。"""
    day = time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        # RETURNING 需要 SQLite 3.35+，降级到 3.34 兼容：先 upsert 再 SELECT。
        # 全局 _lock 保证两步之间无并发写入。
        c.execute(
            """INSERT INTO daily_usage (user_id, day, search_count) VALUES (?, ?, 1)
               ON CONFLICT(user_id, day) DO UPDATE SET
                   search_count = search_count + 1""",
            (user_id, day),
        )
        row = c.execute(
            "SELECT search_count FROM daily_usage WHERE user_id = ? AND day = ?",
            (user_id, day),
        ).fetchone()
    return row["search_count"]


def get_search_count(db_path: str, user_id: str, day: str | None = None) -> int:
    day = day or time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT search_count FROM daily_usage WHERE user_id = ? AND day = ?",
            (user_id, day)).fetchone()
    return row["search_count"] if row else 0


def get_search_total(db_path: str, user_id: str) -> int:
    """该用户历史累计搜索次数（全部日期求和）。"""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT COALESCE(SUM(search_count), 0) AS s FROM daily_usage "
            "WHERE user_id = ?", (user_id,)).fetchone()
    return row["s"] if row else 0


# ---- Stremio 目录搜索配额（与网盘搜索分开计次） ----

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


def incr_transfer_count(db_path: str, user_id: str) -> int:
    """当日转存次数 +1（任务真正新建时计，幂等复用不计），返回累计值。"""
    day = time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        # RETURNING 需要 SQLite 3.35+，降级到 3.34 兼容：先 upsert 再 SELECT。
        c.execute(
            """INSERT INTO daily_usage (user_id, day, transfer_count)
               VALUES (?, ?, 1)
               ON CONFLICT(user_id, day) DO UPDATE SET
                   transfer_count = transfer_count + 1""",
            (user_id, day),
        )
        row = c.execute(
            "SELECT transfer_count FROM daily_usage WHERE user_id = ? AND day = ?",
            (user_id, day),
        ).fetchone()
    return row["transfer_count"]


def get_transfer_count(db_path: str, user_id: str, day: str | None = None) -> int:
    day = day or time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT transfer_count FROM daily_usage WHERE user_id = ? AND day = ?",
            (user_id, day)).fetchone()
    return row["transfer_count"] if row else 0


def get_transfer_total(db_path: str, user_id: str) -> int:
    """该用户历史累计转存次数（全部日期求和）。"""
    with _lock, _conn(db_path) as c:
        row = c.execute(
            "SELECT COALESCE(SUM(transfer_count), 0) AS s FROM daily_usage "
            "WHERE user_id = ?", (user_id,)).fetchone()
    return row["s"] if row else 0


def incr_play_count(db_path: str, user_id: str) -> int:
    """当日播放次数 +1（Stremio 请求命中可用流时计），返回累计值。"""
    day = time.strftime("%Y-%m-%d")
    with _lock, _conn(db_path) as c:
        # RETURNING 需要 SQLite 3.35+，降级到 3.34 兼容：先 upsert 再 SELECT。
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
