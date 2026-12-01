"""反滥用测试：频率/多地触发封禁、协议兼容响应、到期与管理员操作。"""
import sqlite3
import time
from urllib.parse import unquote

import pytest
from fastapi.testclient import TestClient

import app.abuse as abuse
import app.config as config
from app import db, settings
from app.auth import hash_password, new_session_token, new_stream_token
from app.main import app

client = TestClient(app)
client.__enter__()


@pytest.fixture()
def env(tmp_path, monkeypatch):
    path = str(tmp_path / "abuse.db")
    db.init(path, config.SECRET_KEY)
    monkeypatch.setattr(config, "DB_PATH", path)
    abuse.reset()
    # 默认全部关闭，各用例按需打开，避免互相干扰
    monkeypatch.setattr(settings, "_cache", {
        "ABUSE_GUARD_ENABLED": True,
        "ABUSE_BAN_HOURS": 6,
        "ABUSE_ESCALATE_HOURS": 168,
        "ABUSE_COOLDOWN_MINUTES": 10,
        "ABUSE_STRIKE_WINDOW": 86400,
        "ABUSE_RATE_LIMIT": 0,
        "ABUSE_HEAVY_LIMIT": 0,
        "ABUSE_IP_LIMIT": 0,
        "ABUSE_IP_WINDOW": 600,
        "ABUSE_COMBO_IP_LIMIT": 0,
        "ABUSE_COMBO_UA_LIMIT": 0,
        "LOGIN_MAX_FAILURES": 10,
        "LOGIN_WINDOW": 300,
        "LOGIN_BLOCK_MINUTES": 15,
    })
    yield path
    abuse.reset()


def make_user(path, email="u@test.io", role="user", tier="pro"):
    return db.create_user(path, email, hash_password("password123"), role,
                          tier, new_stream_token())


def set_limits(monkeypatch, **overrides):
    cache = dict(settings._cache)
    cache.update(overrides)
    monkeypatch.setattr(settings, "_cache", cache)


def stream(token, vid="tt1"):
    return client.get(f"/s/{token}/stream/movie/{vid}.json")


# ---------- 频率 ----------

def test_rate_limit_cooldown_then_ban(env, monkeypatch):
    """首次超限 10 分钟短冷却；冷却结束（窗口内）再犯升级为 6 小时封禁。"""
    set_limits(monkeypatch, ABUSE_RATE_LIMIT=3)
    user = make_user(env)
    tok = user["stream_token"]
    for _ in range(3):
        assert client.get(f"/s/{tok}/x.json").status_code == 404
    r = client.get(f"/s/{tok}/x.json")
    assert r.status_code == 403 and "限制" in r.json()["detail"]

    saved = db.get_user(env, user["id"])
    left = saved["banned_until"] - time.time()
    assert 0 < left <= 11 * 60
    assert saved["ban_count"] == 1 and saved["ban_level"] == 1
    assert "请求" in saved["ban_reason"]

    # 冷却结束但保留分级计数：再犯一次即升级为二级 6 小时封禁
    with sqlite3.connect(env) as c:
        c.execute("UPDATE users SET banned_until = ? WHERE id = ?",
                  (time.time() - 1, user["id"]))
    for _ in range(3):
        assert client.get(f"/s/{tok}/x.json").status_code == 404
    r = client.get(f"/s/{tok}/x.json")
    assert r.status_code == 403 and "封禁" in r.json()["detail"]

    saved = db.get_user(env, user["id"])
    assert saved["banned_until"] > time.time() + 5 * 3600
    assert saved["ban_count"] == 2 and saved["ban_level"] == 2

    # Stremio 取流：封禁期间返回合法空结果 + 可读状态，避免客户端报错
    r = stream(tok)
    assert r.status_code == 200 and r.json() == {"streams": []}
    assert "封禁" in unquote(r.headers["X-Addon-Status"])

    # manifest 始终放行，避免 Stremio 判定插件失效
    assert client.get(f"/s/{tok}/manifest.json").status_code == 200


def test_penalty_escalation(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_COOLDOWN_MINUTES=10, ABUSE_BAN_HOURS=6,
               ABUSE_ESCALATE_HOURS=168, ABUSE_STRIKE_WINDOW=86400)
    now = time.time()
    # 首次：一级短冷却
    assert abuse.next_penalty({}, now) == (1, 1, 600)
    # 窗口内第二次：二级 6 小时
    assert abuse.next_penalty({"last_strike_at": now - 60, "strike_count": 1},
                              now) == (2, 2, 6 * 3600)
    # 窗口内第三次：三级重罚
    assert abuse.next_penalty({"last_strike_at": now - 60, "strike_count": 2},
                              now) == (3, 3, 168 * 3600)
    # 超出窗口重新从一级开始
    assert abuse.next_penalty({"last_strike_at": now - 90000,
                               "strike_count": 5}, now) == (1, 1, 600)
    # 高置信度（多网络 + 多 UA）至少按二级处理
    assert abuse.next_penalty({}, now, high_confidence=True) == (1, 2, 6 * 3600)


def test_heavy_limit_only_counts_expensive_requests(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_HEAVY_LIMIT=2)
    user = make_user(env)
    token = new_session_token()
    db.create_session(env, token, user["id"], 3600)
    headers = {"X-Session-Token": token}
    # 取流是高价请求（会触发上游取链）；drpys 未配置时快速返回空流
    for _ in range(2):
        r = client.get(f"/s/{user['stream_token']}/stream/movie/tt1.json",
                       headers=headers)
        assert r.status_code == 200
    # 廉价接口不计入 heavy
    assert client.get("/api/auth/me", headers=headers).status_code == 200
    # 首次超限：Stremio 端返回合法空流 + 可读限制状态
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt1.json",
                   headers=headers)
    assert r.status_code == 200 and r.json() == {"streams": []}
    assert "限制" in unquote(r.headers["X-Addon-Status"])
    # 网页 API 同账号立即被拦截，并给出触发原因
    r = client.get("/api/auth/me", headers=headers)
    assert r.status_code == 429
    assert r.json()["ban_level"] == 1


# ---------- 多地 ----------

def test_multi_network_triggers_ban(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_IP_LIMIT=2)
    user = make_user(env)
    tok = user["stream_token"]
    for ip in ("1.1.1.1", "2.2.3.4"):
        r = client.get(f"/s/{tok}/x.json", headers={"X-Forwarded-For": ip})
        assert r.status_code == 404
    r = client.get(f"/s/{tok}/x.json", headers={"X-Forwarded-For": "3.3.3.3"})
    assert r.status_code == 403 and "网络" in r.json()["detail"]
    saved = db.get_user(env, user["id"])
    assert saved["ban_count"] == 1 and "网络" in saved["ban_reason"]


def test_same_network_and_private_ips_do_not_trigger(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_IP_LIMIT=2)
    user = make_user(env)
    tok = user["stream_token"]
    # 同 /24 的不同 IP、私网、testclient 不产生新前缀
    for ip in ("1.1.1.1", "1.1.1.99", "10.0.0.5", "192.168.1.7", ""):
        r = client.get(f"/s/{tok}/x.json", headers={"X-Forwarded-For": ip})
        assert r.status_code == 404
    assert db.get_user(env, user["id"])["banned_until"] == 0


def test_combo_multi_network_and_ua_triggers_ban(env, monkeypatch):
    """多个网络 + 多个客户端标识的共享特征：即使未超多地阈值也至少二级封禁。"""
    set_limits(monkeypatch, ABUSE_IP_LIMIT=0, ABUSE_COMBO_IP_LIMIT=3,
               ABUSE_COMBO_UA_LIMIT=3)
    user = make_user(env)
    tok = user["stream_token"]
    for ip, ua in (("1.1.1.1", "client-a/1.0"),
                   ("2.2.2.2", "client-b/1.0")):
        r = client.get(f"/s/{tok}/x.json",
                       headers={"X-Forwarded-For": ip, "User-Agent": ua})
        assert r.status_code == 404
    r = client.get(f"/s/{tok}/x.json",
                   headers={"X-Forwarded-For": "3.3.3.3",
                            "User-Agent": "client-c/1.0"})
    assert r.status_code == 403 and "疑似账号共享" in r.json()["detail"]
    saved = db.get_user(env, user["id"])
    assert saved["ban_level"] == 2
    assert saved["banned_until"] > time.time() + 5 * 3600
    assert saved["strike_count"] == 1  # 首次触发，但高置信度直接二级


def test_ip_prefix_normalization():
    assert abuse.ip_prefix("1.2.3.4") == "1.2.3.0/24"
    assert abuse.ip_prefix("1.2.3.200") == "1.2.3.0/24"
    assert abuse.ip_prefix("2408:8207:1234:5678::1") == "2408:8207:1234::/48"
    assert abuse.ip_prefix("127.0.0.1") is None
    assert abuse.ip_prefix("10.1.2.3") is None
    assert abuse.ip_prefix("192.168.1.2") is None
    assert abuse.ip_prefix("testclient") is None
    # CGNAT 是真实用户地址（非私网），保留用于多地判定
    assert abuse.ip_prefix("100.64.1.2") == "100.64.1.0/24"


# ---------- 豁免 / 到期 / 管理员 ----------

def test_admin_is_exempt(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_RATE_LIMIT=1, ABUSE_HEAVY_LIMIT=1)
    admin = make_user(env, "admin@test.io", role="admin", tier="pro")
    tok = admin["stream_token"]
    for _ in range(6):
        assert client.get(f"/s/{tok}/x.json").status_code == 404
    assert db.get_user(env, admin["id"])["banned_until"] == 0


def test_ban_expires_automatically(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_RATE_LIMIT=1)
    user = make_user(env)
    tok = user["stream_token"]
    client.get(f"/s/{tok}/x.json")
    assert client.get(f"/s/{tok}/x.json").status_code == 403
    with sqlite3.connect(env) as c:
        c.execute("UPDATE users SET banned_until = ? WHERE id = ?",
                  (time.time() - 1, user["id"]))
    assert client.get(f"/s/{tok}/x.json").status_code == 404
    assert db.get_user(env, user["id"])["banned_until"] < time.time()


def test_banned_user_cannot_login(env):
    user = make_user(env, "banned@test.io")
    db.ban_user(env, user["id"], 6, "1 分钟内请求 400 次，超过上限 300 次", "rate")
    r = client.post("/api/auth/login",
                    json={"email": "banned@test.io", "password": "password123"})
    assert r.status_code == 403 and "封禁" in r.json()["detail"]


def test_admin_can_unban(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_RATE_LIMIT=1)
    admin = make_user(env, "admin2@test.io", role="admin")
    token = new_session_token()
    db.create_session(env, token, admin["id"], 3600)
    target = make_user(env, "target@test.io")
    client.get(f"/s/{target['stream_token']}/x.json")
    client.get(f"/s/{target['stream_token']}/x.json")
    assert db.get_user(env, target["id"])["banned_until"] > 0

    r = client.post(f"/api/admin/users/{target['id']}", json={"unban": True},
                    headers={"X-Session-Token": token})
    assert r.status_code == 200
    assert db.get_user(env, target["id"])["banned_until"] == 0
    assert client.get(f"/s/{target['stream_token']}/x.json").status_code == 404


def test_abuse_events_endpoint(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_RATE_LIMIT=1)
    admin = make_user(env, "admin3@test.io", role="admin")
    token = new_session_token()
    db.create_session(env, token, admin["id"], 3600)
    target = make_user(env, "event@test.io")
    client.get(f"/s/{target['stream_token']}/x.json")
    client.get(f"/s/{target['stream_token']}/x.json")
    r = client.get("/api/admin/abuse-events",
                   headers={"X-Session-Token": token})
    assert r.status_code == 200
    events = r.json()["events"]
    assert events and events[0]["email"] == "event@test.io"
    assert events[0]["kind"] == "rate" and events[0]["ip"]


def test_guard_can_be_disabled(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_GUARD_ENABLED=False, ABUSE_RATE_LIMIT=1)
    user = make_user(env)
    tok = user["stream_token"]
    for _ in range(5):
        assert client.get(f"/s/{tok}/x.json").status_code == 404
    assert db.get_user(env, user["id"])["banned_until"] == 0
    # 关闭总开关后，已有封禁也不再拦截（便于误判时紧急放行）
    db.ban_user(env, user["id"], 6, "测试", "rate")
    assert client.get(f"/s/{tok}/x.json").status_code == 404


# ---------- 登录防爆破 ----------

def test_login_bruteforce_blocked_by_ip(env, monkeypatch):
    set_limits(monkeypatch, LOGIN_MAX_FAILURES=2, LOGIN_WINDOW=300,
               LOGIN_BLOCK_MINUTES=15)
    make_user(env, "victim@test.io")
    bad = {"email": "victim@test.io", "password": "wrong-password"}
    ip = {"X-Forwarded-For": "8.8.8.8"}
    assert client.post("/api/auth/login", json=bad, headers=ip).status_code == 401
    assert client.post("/api/auth/login", json=bad, headers=ip).status_code == 401
    r = client.post("/api/auth/login", json=bad, headers=ip)
    assert r.status_code == 429 and "登录失败次数过多" in r.json()["detail"]
    assert int(r.headers["Retry-After"]) > 0

    # 封锁只针对来源 IP：其它 IP 仍可用正确密码登录
    r = client.post("/api/auth/login",
                    json={"email": "victim@test.io", "password": "password123"},
                    headers={"X-Forwarded-For": "9.9.9.9"})
    assert r.status_code == 200 and r.json()["token"]


def test_login_success_clears_ip_failures(env, monkeypatch):
    set_limits(monkeypatch, LOGIN_MAX_FAILURES=3, LOGIN_WINDOW=300)
    make_user(env, "ok@test.io")
    ip = {"X-Forwarded-For": "7.7.7.7"}
    bad = {"email": "ok@test.io", "password": "nope"}
    good = {"email": "ok@test.io", "password": "password123"}
    for _ in range(2):
        assert client.post("/api/auth/login", json=bad, headers=ip).status_code == 401
    assert client.post("/api/auth/login", json=good, headers=ip).status_code == 200
    # 成功登录已清零：再失败两次仍是 401，第三次失败才触发封锁
    for _ in range(2):
        assert client.post("/api/auth/login", json=bad, headers=ip).status_code == 401
    assert client.post("/api/auth/login", json=bad, headers=ip).status_code == 401
    assert client.post("/api/auth/login", json=bad, headers=ip).status_code == 429
