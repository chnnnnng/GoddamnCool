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
        "ABUSE_RATE_LIMIT": 0,
        "ABUSE_HEAVY_LIMIT": 0,
        "ABUSE_IP_LIMIT": 0,
        "ABUSE_IP_WINDOW": 600,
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

def test_rate_limit_bans_and_stream_returns_empty(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_RATE_LIMIT=3)
    user = make_user(env)
    tok = user["stream_token"]
    for _ in range(3):
        assert client.get(f"/s/{tok}/x.json").status_code == 404
    r = client.get(f"/s/{tok}/x.json")
    assert r.status_code == 403 and "封禁" in r.json()["detail"]

    saved = db.get_user(env, user["id"])
    assert saved["banned_until"] > time.time() + 5 * 3600
    assert saved["ban_count"] == 1 and "请求" in saved["ban_reason"]

    # Stremio 取流：封禁期间返回合法空结果 + 可读状态，避免客户端报错
    r = stream(tok)
    assert r.status_code == 200 and r.json() == {"streams": []}
    assert "封禁" in unquote(r.headers["X-Addon-Status"])

    # manifest 始终放行，避免 Stremio 判定插件失效
    assert client.get(f"/s/{tok}/manifest.json").status_code == 200


def test_heavy_limit_only_counts_expensive_requests(env, monkeypatch):
    set_limits(monkeypatch, ABUSE_HEAVY_LIMIT=2)
    user = make_user(env)
    headers = {"X-Session-Token": ""}
    token = new_session_token()
    db.create_session(env, token, user["id"], 3600)
    headers["X-Session-Token"] = token
    # inspect 是高价接口（会打网盘）；空 body 立即 400，不真正打上游
    for _ in range(2):
        r = client.post("/api/candidates/inspect", json={}, headers=headers)
        assert r.status_code == 400
    # 廉价接口不计入 heavy
    assert client.get("/api/me/tasks", headers=headers).status_code == 200
    r = client.post("/api/candidates/inspect", json={}, headers=headers)
    assert r.status_code == 403 and "取流/搜索" in r.json()["detail"]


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
