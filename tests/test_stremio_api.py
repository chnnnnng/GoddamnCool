"""Stremio 协议端点测试：manifest / catalog / meta / stream（纯在线直链）。

本分支不涉及网盘搜索或转存，stream 只由 drpys 直链产生。
"""
import os

# 必须在导入 app 之前设置（startup 校验）
os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")
os.environ.setdefault("ADMIN_TOKEN", "test-admin-token")
os.environ.setdefault("DB_PATH", "/tmp/quark_stremio_test.db")

from urllib.parse import unquote  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.stream_service as ss  # noqa: E402
import app.stremio_routes as stremio_routes  # noqa: E402
from app import config, db, settings  # noqa: E402
from app.auth import hash_password, new_stream_token  # noqa: E402
from app.main import app  # noqa: E402
from app.meta.base import VideoMeta  # noqa: E402
from app.stream_service import parse_video_id  # noqa: E402

client = TestClient(app)
client.__enter__()  # 触发 lifespan（db 初始化）

DRPYS_SETTINGS = {
    "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
    "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 3,
    "DRPYS_LIMIT": 2, "DRPYS_CHECK": False, "DRPYS_CACHE_TTL": 0,
}


class FakePlayUrlService:
    """替换真实 drpys 取链；记录调用参数。"""

    last_kwargs = None

    def __init__(self, links):
        self.links = links

    async def search_many(self, keywords, **kwargs):
        type(self).last_kwargs = kwargs
        return {"keyword": keywords[0], "links": self.links,
                "sources": ["源A"], "errors": [], "checked_sources": 0}


def _meta(d: dict) -> VideoMeta:
    return VideoMeta(d)


def patch_service(monkeypatch, links, meta_dict, drpys=None):
    """建临时库与 Pro 用户，替换路由 service 与 drpys 取链。

    返回 (svc, user)。drpys=False 表示关闭 drpys。
    """
    import uuid

    path = f"/tmp/qs_streamsvc_{uuid.uuid4().hex}.db"
    db.init(path)
    user = db.create_user(path, "u@test.io", hash_password("password123"),
                          "user", "pro", new_stream_token())
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(settings, "_cache", dict(DRPYS_SETTINGS, **(drpys or {})))

    async def fake_fetch_meta(*a, **k):
        if drpys is False:
            raise AssertionError("drpys 关闭时不应请求 TMDB")
        return _meta(meta_dict)

    monkeypatch.setattr(ss, "fetch_meta", fake_fetch_meta)
    if links is not None:
        monkeypatch.setattr(ss, "PlayUrlService",
                            lambda db_path: FakePlayUrlService(links))
    if drpys is False:
        # 关闭后 _drpys_available 直接为 False
        monkeypatch.setattr(settings, "_cache",
                            dict(DRPYS_SETTINGS, DRPYS_API_PWD="", **{}))

    svc = ss.StreamService(db_path=path)
    monkeypatch.setattr(stremio_routes, "service", svc)
    return svc, user


# ---------- parse_video_id ----------

def test_parse_video_id():
    assert parse_video_id("tt0848228") == ("tt0848228", None, None)
    assert parse_video_id("tt5636724:1:12") == ("tt5636724", 1, 12)


# ---------- manifest ----------

def test_manifest_schema(monkeypatch):
    _, user = patch_service(monkeypatch, [],
                            {"imdb_id": "tt0848228", "name": "The Avengers",
                             "type": "movie", "releaseInfo": "2012"})
    r = client.get(f"/s/{user['stream_token']}/manifest.json")
    assert r.status_code == 200
    m = r.json()
    for key in ("id", "version", "name", "description", "resources",
                "types", "idPrefixes"):
        assert key in m
    assert m["resources"] == ["catalog", "meta", "stream"]
    assert m["idPrefixes"] == ["tt"]
    assert "movie" in m["types"] and "series" in m["types"]
    assert any(c["id"] == "gdc.trending" for c in m["catalogs"])


def test_manifest_invalid_token_404():
    assert client.get("/s/deadbeef/manifest.json").status_code == 404


# ---------- stream ----------

def test_stream_movie_hit(monkeypatch):
    links = [{"source": "源A", "title": "The Avengers", "url":
              "https://media.test/1.mp4", "headers": {"Referer": "https://drpys.test"},
              "check": None}]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt0848228", "name": "The Avengers",
                             "name_zh": "复仇者联盟", "type": "movie",
                             "releaseInfo": "2012"})
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert r.status_code == 200
    data = r.json()
    assert set(data.keys()) == {"streams"}
    assert len(data["streams"]) == 1
    s = data["streams"][0]
    assert s["url"] == "https://media.test/1.mp4"
    assert s["behaviorHints"]["notWebReady"] is True
    assert s["behaviorHints"]["proxyHeaders"]["request"] == {
        "Referer": "https://drpys.test"}
    # stremio-core 的 description 是 title 的 alias，不能同时出现
    assert "title" in s and "description" not in s
    assert "在线直链" in unquote(r.headers["X-Addon-Status"])
    # 只查 http(s) 直链，magnet 等不占配额
    assert FakePlayUrlService.last_kwargs["playable_only"] is True


def test_stream_inserts_searching_notice_when_no_result(monkeypatch):
    """后台仍在取链且暂无结果时，置顶一条“正在搜索中”的提示流。"""
    svc, user = patch_service(
        monkeypatch, [], {"imdb_id": "tt0848228", "name": "The Avengers",
                          "name_zh": "复仇者联盟", "type": "movie",
                          "releaseInfo": "2012"})

    async def fake_progress(*args, **kwargs):
        return [], "正在搜索中，请稍后刷新", True

    monkeypatch.setattr(svc, "get_streams_with_progress", fake_progress)
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert r.status_code == 200
    streams = r.json()["streams"]
    assert len(streams) == 1
    assert "正在搜索中" in streams[0]["title"]
    assert "url" not in streams[0]
    assert "正在搜索中" in unquote(r.headers["X-Addon-Status"])


def test_stream_inserts_searching_notice_before_partial_results(monkeypatch):
    """已有部分结果但后台仍在取链时，提示流放在第一条，直链保持原顺序。"""
    svc, user = patch_service(
        monkeypatch, [], {"imdb_id": "tt0848228", "name": "The Avengers",
                          "name_zh": "复仇者联盟", "type": "movie",
                          "releaseInfo": "2012"})
    partial = {"url": "https://media.test/1.mp4",
               "name": "drpys · 源A", "title": "The Avengers"}

    async def fake_progress(*args, **kwargs):
        return [partial], "仍在搜索更多片源，已先返回 1 条在线直链，请稍后刷新", True

    monkeypatch.setattr(svc, "get_streams_with_progress", fake_progress)
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    streams = r.json()["streams"]
    assert len(streams) == 2
    assert "正在搜索中" in streams[0]["title"]
    assert streams[1]["url"] == "https://media.test/1.mp4"
    assert "请稍后刷新" in unquote(r.headers["X-Addon-Status"])


def test_stream_no_searching_notice_when_complete(monkeypatch):
    """后台已完成时不应出现提示流。"""
    links = [{"source": "源A", "title": "The Avengers",
              "url": "https://media.test/1.mp4", "headers": {}, "check": None}]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt0848228", "name": "The Avengers",
                             "type": "movie", "releaseInfo": "2012"})
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    streams = r.json()["streams"]
    assert len(streams) == 1
    assert all("正在搜索中" not in (s.get("title") or "") for s in streams)


def test_stream_without_headers_skips_stremio_proxy(monkeypatch):
    """没有请求头时不能发 proxyHeaders：否则 Stremio 会改写成
    127.0.0.1:11470/proxy/d=... 走本地代理，相对路径的 HLS 可能无法播放。"""
    links = [{"source": "源A", "title": "The Avengers",
              "url": "https://media.test/1.mp4", "headers": {}, "check": None}]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt0848228", "name": "The Avengers",
                             "type": "movie", "releaseInfo": "2012"})
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert r.status_code == 200
    s = r.json()["streams"][0]
    assert s["url"] == "https://media.test/1.mp4"
    assert "proxyHeaders" not in s["behaviorHints"]
    assert s["behaviorHints"]["notWebReady"] is True


def test_stream_series_episode_match(monkeypatch):
    links = [
        {"source": "源A", "title": "余罪 第1集", "play_title": "第1集",
         "url": "https://media.test/1.mp4", "headers": {}, "check": None},
        {"source": "源A", "title": "余罪 第2集", "play_title": "第2集",
         "url": "https://media.test/2.mp4", "headers": {}, "check": None},
    ]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt5636724", "name": "余罪",
                             "name_zh": "余罪", "type": "series",
                             "releaseInfo": "2016"})
    r = client.get(f"/s/{user['stream_token']}/stream/series/tt5636724:1:1.json")
    assert r.status_code == 200
    assert [s["url"] for s in r.json()["streams"]] == ["https://media.test/1.mp4"]


def test_stream_series_wrong_episode_filtered(monkeypatch):
    links = [{"source": "源A", "title": "余罪 第2集", "play_title": "第2集",
              "url": "https://media.test/2.mp4", "headers": {}, "check": None}]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt5636724", "name": "余罪",
                             "name_zh": "余罪", "type": "series",
                             "releaseInfo": "2016"})
    r = client.get(f"/s/{user['stream_token']}/stream/series/tt5636724:1:1.json")
    assert r.json()["streams"] == []
    assert "未找到" in unquote(r.headers["X-Addon-Status"])


def test_stream_series_file_season_over_share_title(monkeypatch):
    """网盘分享标题季号不可靠时以实际文件标题为准：pansou 的「风骚律师 第一季」
    实际是 S01-S06 合集，第 6 季文件不应因分享标题写着“第一季”而被丢弃。"""
    links = [{"source": "盘搜[盘](DS)", "title": "风骚律师 第一季",
              "play_title": "Better_Call_Saul_S06E02.mp4",
              "url": "https://media.test/s6e2.mp4", "headers": {}, "check": None}]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt3032476", "name": "风骚律师",
                             "name_zh": "风骚律师", "type": "series",
                             "releaseInfo": "2015"})
    r = client.get(f"/s/{user['stream_token']}/stream/series/tt3032476:6:2.json")
    assert r.status_code == 200
    assert [s["url"] for s in r.json()["streams"]] == ["https://media.test/s6e2.mp4"]


def test_stream_wrong_title_filtered(monkeypatch):
    links = [{"source": "源A", "title": "Unrelated.Show.2020",
              "url": "https://media.test/x.mp4", "headers": {}, "check": None}]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt0848228", "name": "The Avengers",
                             "type": "movie", "releaseInfo": "2012"})
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert r.json()["streams"] == []


def test_stream_drops_failed_checks(monkeypatch):
    links = [{"source": "源A", "title": "The Avengers",
              "url": "https://media.test/bad.mp4", "headers": {},
              "check": {"ok": False}}]
    _, user = patch_service(monkeypatch, links,
                            {"imdb_id": "tt0848228", "name": "The Avengers",
                             "type": "movie", "releaseInfo": "2012"},
                            drpys={"DRPYS_CHECK": True})
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert r.json()["streams"] == []


def test_stream_no_drpys_returns_empty(monkeypatch):
    """drpys 关闭：返回空列表，不请求 TMDB，也不伪造引导流。"""
    _, user = patch_service(monkeypatch, None,
                            {"imdb_id": "tt0848228", "name": "The Avengers",
                             "type": "movie", "releaseInfo": "2012"},
                            drpys=False)
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert r.status_code == 200 and r.json() == {"streams": []}
    assert "未配置" in unquote(r.headers["X-Addon-Status"])


def test_stream_invalid_token(monkeypatch):
    patch_service(monkeypatch, [],
                  {"imdb_id": "tt0848228", "name": "The Avengers",
                   "type": "movie", "releaseInfo": "2012"})
    r = client.get("/s/no-such-token/stream/movie/tt0848228.json")
    assert r.status_code == 200 and r.json()["streams"] == []


def test_stream_hit_counts_play(monkeypatch):
    """命中可用流时播放计次 +1；/stream 本身不返回配额字段。"""
    links = [{"source": "源A", "title": "The Avengers",
              "url": "https://media.test/1.mp4", "headers": {}, "check": None}]
    svc, user = patch_service(monkeypatch, links,
                              {"imdb_id": "tt0848228", "name": "The Avengers",
                               "type": "movie", "releaseInfo": "2012"})
    uid = user["id"]
    client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert db.get_play_count(svc.db_path, uid) == 2
    assert db.get_play_total(svc.db_path, uid) == 2


def test_stream_lite_quota_blocks(monkeypatch):
    """Lite 用户达到每日播放上限后返回空流与可读状态。"""
    links = [{"source": "源A", "title": "The Avengers",
              "url": "https://media.test/1.mp4", "headers": {}, "check": None}]
    svc, user = patch_service(monkeypatch, links,
                              {"imdb_id": "tt0848228", "name": "The Avengers",
                               "type": "movie", "releaseInfo": "2012"})
    db.update_user(svc.db_path, user["id"], tier="lite")
    monkeypatch.setattr(settings, "_cache",
                        dict(settings._cache, LITE_DAILY_STREAMING_LIMIT=1))
    first = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert len(first.json()["streams"]) == 1
    second = client.get(f"/s/{user['stream_token']}/stream/movie/tt0848228.json")
    assert second.json()["streams"] == []
    assert "播放次数已用完" in unquote(second.headers["X-Addon-Status"])


# ---------- meta / catalog 基础 ----------

def test_meta_invalid_token_404():
    assert client.get("/s/deadbeef/meta/movie/tt0848228.json").status_code == 404


def test_health():
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


# ---------- drpys 元数据行 ----------

def test_drpys_meta_line():
    line = ss._drpys_meta_line({
        "meta": {"quality": "1080p", "year": "2024"},
        "check": {"meta": {"content_type": "video/mp4",
                           "resolution": "1920x1080"}},
    })
    assert "清晰度/备注：1080p" in line
    assert "实际分辨率：1920x1080" in line
    assert "年份：2024" in line
    assert "格式：MP4" in line


def test_drpys_duration_matches_expected_movie_runtime():
    """星际穿越片长 169 分钟：只有 1:25:26 的残缺源应被过滤。"""
    meta = VideoMeta({"name": "星际穿越", "type": "movie", "runtime": "169"})
    link = {"title": "星际穿越", "play_title": "HD中字",
            "check": {"ok": True, "meta": {"duration": "1:25:26"}}}
    assert not ss._drpys_duration_matches(link, meta, "movie")
    link["check"]["meta"]["duration"] = "2:49:04"
    assert ss._drpys_duration_matches(link, meta, "movie")


def test_drpys_duration_keeps_multipart_and_unknown_sources():
    meta = VideoMeta({"name": "星际穿越", "type": "movie", "runtime": "169"})
    half = {"title": "星际穿越", "play_title": "正片(上)",
            "check": {"ok": True, "meta": {"duration": "1:25:26"}}}
    assert ss._drpys_duration_matches(half, meta, "movie")
    unknown = {"title": "星际穿越", "play_title": "HD中字",
               "check": {"ok": True, "meta": {}}}
    assert ss._drpys_duration_matches(unknown, meta, "movie")
    no_runtime = VideoMeta({"name": "星际穿越", "type": "movie"})
    assert ss._drpys_duration_matches(
        {"title": "星际穿越", "play_title": "HD中字",
         "check": {"ok": True, "meta": {"duration": "1:25:26"}}},
        no_runtime, "movie")
    assert ss._drpys_duration_matches(half, meta, "series")


def test_runtime_seconds_accepts_minutes_and_hours():
    assert ss._runtime_seconds(VideoMeta({"runtime": "169"})) == 169 * 60
    assert ss._runtime_seconds(VideoMeta({"runtime": "2:49:00"})) == 169 * 60
    assert ss._runtime_seconds(VideoMeta({"runtime": "2h 49m"})) == 169 * 60
    assert ss._runtime_seconds(VideoMeta({"runtime": ""})) == 0
