"""Stremio catalog / meta 能力测试。

覆盖：TMDB provider 的 trending/discover/search 列表（补 IMDb、剔除无 IMDb）、
VideoMeta→Stremio 转换、编排层缓存、manifest 与 catalog/meta 路由。
"""
import os

os.environ.setdefault("SECRET_KEY", "test-secret-key-0123456789abcdef0123456789")
os.environ.setdefault("ADMIN_TOKEN", "test-admin-token")
os.environ.setdefault("DB_PATH", "/tmp/quark_stremio_test.db")

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import app.config as config  # noqa: E402
from app import db  # noqa: E402
from app.auth import hash_password, new_stream_token  # noqa: E402
from app.main import app  # noqa: E402
from app.meta import service as meta_service  # noqa: E402
from app.meta import stremio  # noqa: E402
from app.meta.base import VideoMeta  # noqa: E402
from app.meta.tmdb import TMDBMetaProvider  # noqa: E402

client = TestClient(app)
client.__enter__()

SECRET = "test-secret-key-0123456789abcdef0123456789"


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "catalog.db")
    db.init(path, SECRET)
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(config, "TMDB_API_KEY", "test-key")
    return path


def make_user(path, email="c@test.io", tier="pro"):
    tok = new_stream_token()
    db.create_user(path, email, hash_password("password123"),
                   "user", tier, tok)
    return tok


# ---------- VideoMeta → Stremio ----------

def test_preview_and_meta_shape():
    vm = VideoMeta({"imdb_id": "tt4574334", "type": "series", "name": "怪奇物语",
                    "name_zh": "怪奇物语", "releaseInfo": "2016",
                    "poster_path": "/p.jpg", "backdrop_path": "/b.jpg",
                    "description": "小镇怪谈", "imdbRating": "8.6",
                    "genres": ["剧情", "悬疑"],
                    "videos": [{"season": 1, "episode": 1, "name": "第一章",
                                "released": "2016-07-15", "thumbnail": "http://t/x.jpg"}]})
    p = stremio.to_preview(vm)
    assert p["id"] == "tt4574334" and p["type"] == "series"
    assert p["poster"].endswith("/w500/p.jpg")
    assert p["background"].endswith("/w780/b.jpg")
    assert p["genres"] == ["剧情", "悬疑"]

    m = stremio.to_meta(vm)
    assert m["id"] == "tt4574334"
    assert m["behaviorHints"]["hasScheduledVideos"] is True
    v = m["videos"][0]
    assert v["id"] == "tt4574334:1:1"       # 与 stream 路由的视频 id 对齐
    assert v["title"] == "第一章" and v["season"] == 1 and v["episode"] == 1


def test_movie_meta_has_default_video_id():
    vm = VideoMeta({"imdb_id": "tt1", "type": "movie", "name": "某电影",
                    "runtime": "120"})
    m = stremio.to_meta(vm)
    assert m["runtime"] == "120" and m["behaviorHints"]["defaultVideoId"] == "tt1"
    assert "videos" not in m


# ---------- TMDB provider：catalog 列表 ----------

def make_provider_transport(records):
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        records.append((path, dict(request.url.params)))
        if path.startswith("/3/genre/"):
            return httpx.Response(200, json={"genres": [{"id": 18, "name": "剧情"},
                                                        {"id": 878, "name": "科幻"}]})
        if path.endswith("/external_ids"):
            tmdb_id = path.split("/")[3]
            return httpx.Response(200, json={"imdb_id": "tt100" if tmdb_id == "1" else ""})
        if path.startswith(("/3/trending/", "/3/discover/", "/3/search/")):
            return httpx.Response(200, json={"results": [
                {"id": 1, "title": "有IMDb", "poster_path": "/a.jpg",
                 "release_date": "2024-01-01", "vote_average": 8.1,
                 "genre_ids": [18], "overview": "简介"},
                {"id": 2, "title": "无IMDb", "release_date": "2023-01-01"},
            ], "total_pages": 1, "page": 1})
        return httpx.Response(404, json={})
    return httpx.MockTransport(handler)


def fresh_provider():
    p = TMDBMetaProvider()
    p._host, p._host_ts, p._genres = "", 0.0, {}
    return p


async def test_provider_trending_backfills_imdb(tmp_db):
    records = []
    p = fresh_provider()
    metas = await p.trending("movie", db_path=tmp_db,
                             transport=make_provider_transport(records))
    assert [m.canonical_id for m in metas] == ["tt100"]   # 无 IMDb 的条目被剔除
    assert metas[0].genres == ["剧情"] and metas[0].imdb_rating == "8.1"
    assert any("/3/trending/movie/day" in path for path, _ in records)


async def test_provider_discover_passes_filters(tmp_db):
    records = []
    p = fresh_provider()
    metas = await p.discover("movie", sort="vote_average.desc", genre="18",
                             vote_count_gte=200, db_path=tmp_db,
                             transport=make_provider_transport(records))
    assert [m.canonical_id for m in metas] == ["tt100"]
    params = next(q for path, q in records if path == "/3/discover/movie")
    assert params["sort_by"] == "vote_average.desc"
    assert params["with_genres"] == "18"
    assert params["vote_count.gte"] == "200"


async def test_provider_search_returns_metas(tmp_db):
    records = []
    p = fresh_provider()
    metas = await p.search("series", "怪奇物语", db_path=tmp_db,
                           transport=make_provider_transport(records))
    assert [m.canonical_id for m in metas] == ["tt100"]
    params = next(q for path, q in records if path == "/3/search/tv")
    assert params["query"] == "怪奇物语"


async def test_provider_returns_empty_without_key(tmp_db, monkeypatch):
    monkeypatch.setattr(config, "TMDB_API_KEY", "")
    p = fresh_provider()
    assert await p.trending("movie", db_path=tmp_db) == []


# ---------- 编排层 ----------

class FakeProvider:
    configured = True

    def __init__(self):
        self.calls = 0
        self.meta_calls = 0

    async def trending(self, vtype, **kw):
        self.calls += 1
        return [VideoMeta({"imdb_id": "tt1", "type": vtype, "name": "热门片",
                           "releaseInfo": "2024"})]

    async def discover(self, vtype, **kw):
        self.calls += 1
        self.last = kw
        return [VideoMeta({"imdb_id": "tt2", "type": vtype, "name": "高分片",
                           "releaseInfo": "2023"})]

    async def search(self, vtype, keyword, **kw):
        self.calls += 1
        return [VideoMeta({"imdb_id": "tt3", "type": vtype, "name": keyword})]

    async def fetch_meta(self, source_id, vtype, db_path=None, source_kind="imdb"):
        self.meta_calls += 1
        if source_id != "tt1":
            return None
        return VideoMeta({"imdb_id": "tt1", "type": vtype, "name": "怪奇物语",
                          "releaseInfo": "2016",
                          "videos": [{"season": 1, "episode": 1, "name": "第1集"}]})


async def test_catalog_orchestration_caches(tmp_db, monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: fake)
    first = await meta_service.get_catalog("movie", "gdc.trending", db_path=tmp_db)
    assert first[0]["id"] == "tt1"
    again = await meta_service.get_catalog("movie", "gdc.trending", db_path=tmp_db)
    assert again == first
    assert fake.calls == 1                    # 第二次命中缓存，不再请求 provider


async def test_catalog_search_and_year(tmp_db, monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: fake)
    got = await meta_service.get_catalog("series", "gdc.search",
                                         extra={"search": "怪奇物语"}, db_path=tmp_db)
    assert got[0]["id"] == "tt3"
    year = await meta_service.get_catalog("movie", "gdc.year",
                                          extra={"genre": "2023"}, db_path=tmp_db)
    assert year[0]["id"] == "tt2"
    assert fake.last["year"] == "2023"


async def test_catalog_disabled_and_unknown(tmp_db, monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: fake)
    monkeypatch.setattr(meta_service.settings, "_cache", {"CATALOG_ENABLED": False})
    assert await meta_service.get_catalog("movie", "gdc.trending", db_path=tmp_db) == []
    monkeypatch.setattr(meta_service.settings, "_cache", {})
    assert await meta_service.get_catalog("movie", "nope", db_path=tmp_db) == []


async def test_meta_service_strips_season_and_respects_toggle(tmp_db, monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: fake)
    meta = await meta_service.get_meta("series", "tt1:1:1", db_path=tmp_db)
    assert meta["id"] == "tt1" and meta["videos"][0]["id"] == "tt1:1:1"
    assert await meta_service.get_meta("series", "tt999", db_path=tmp_db) is None
    monkeypatch.setattr(meta_service.settings, "_cache", {"META_VIDEOS_ENABLED": False})
    meta2 = await meta_service.get_meta("series", "tt1", db_path=tmp_db)
    assert meta2["videos"] == []


# ---------- 路由 ----------

def test_manifest_exposes_catalog_and_meta(tmp_db, monkeypatch):
    tok = make_user(tmp_db)
    m = client.get(f"/s/{tok}/manifest.json").json()
    assert m["resources"] == ["catalog", "meta", "stream"]
    ids = {(c["type"], c["id"]) for c in m["catalogs"]}
    assert ("movie", "gdc.trending") in ids
    assert ("series", "gdc.search") in ids
    search = next(c for c in m["catalogs"]
                  if c["id"] == "gdc.search" and c["type"] == "series")
    assert search["extra"][0] == {"name": "search", "isRequired": True}


def test_catalog_route_path_and_query_extra(tmp_db, monkeypatch):
    tok = make_user(tmp_db)
    fake = FakeProvider()
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: fake)
    r = client.get(f"/s/{tok}/catalog/movie/gdc.trending.json")
    assert r.status_code == 200 and r.json()["metas"][0]["id"] == "tt1"

    # extra 走路径段
    r2 = client.get(f"/s/{tok}/catalog/series/gdc.search/search=怪奇物语.json")
    assert r2.json()["metas"][0]["id"] == "tt3"
    # extra 走查询串
    r3 = client.get(f"/s/{tok}/catalog/series/gdc.search.json",
                    params={"search": "怪奇物语"})
    assert r3.json()["metas"][0]["id"] == "tt3"


def test_catalog_invalid_user_returns_empty(tmp_db, monkeypatch):
    assert client.get("/s/deadbeef/catalog/movie/gdc.trending.json").json() == {"metas": []}


def test_meta_route(tmp_db, monkeypatch):
    tok = make_user(tmp_db)
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: FakeProvider())
    r = client.get(f"/s/{tok}/meta/series/tt1:1:1.json")
    assert r.status_code == 200
    meta = r.json()["meta"]
    assert meta["id"] == "tt1" and meta["videos"][0]["id"] == "tt1:1:1"
    # 未收录返回空 meta 而非报错
    assert client.get(f"/s/{tok}/meta/movie/tt404.json").json() == {"meta": {}}
    assert client.get("/s/deadbeef/meta/movie/tt1.json").status_code == 404


# ---------- Lite：Stremio 搜索配额 ----------

def _uid(path, tok):
    return db.get_user_by_stream_token(path, tok)["id"]


def test_stremio_search_quota_lite(tmp_db, monkeypatch):
    tok = make_user(tmp_db, "lite@test.io", tier="lite")
    from app import settings
    settings.set(tmp_db, {"LITE_DAILY_STREMIO_SEARCH_LIMIT": 2})
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: FakeProvider())
    for q in ("a", "b"):
        r = client.get(f"/s/{tok}/catalog/series/gdc.search.json",
                       params={"search": q})
        assert r.status_code == 200 and r.json()["metas"][0]["id"] == "tt3"
    # 第三次：超限 -> 空列表 + 提示头
    r = client.get(f"/s/{tok}/catalog/series/gdc.search.json",
                   params={"search": "c"})
    assert r.json() == {"metas": []}
    from urllib.parse import unquote
    assert "已用完" in unquote(r.headers.get("x-addon-status", ""))
    assert db.get_stremio_search_count(tmp_db, _uid(tmp_db, tok)) == 2


def test_stremio_search_dedup_movie_series(tmp_db):
    """同一次搜索会同时请求电影/剧集目录，30s 内相同关键词只计一次。"""
    tok = make_user(tmp_db, "lite@test.io", tier="lite")
    uid = _uid(tmp_db, tok)
    db.count_stremio_search(tmp_db, uid, "怪奇物语")
    db.count_stremio_search(tmp_db, uid, "怪奇物语")
    assert db.get_stremio_search_count(tmp_db, uid) == 1
    db.count_stremio_search(tmp_db, uid, "另一个词")
    assert db.get_stremio_search_count(tmp_db, uid) == 2


def test_stremio_search_dedup_at_limit_not_blocked(tmp_db, monkeypatch):
    """限额=1 时，同一次搜索的第二个目录请求不应被误判为超限。"""
    tok = make_user(tmp_db, "lite2@test.io", tier="lite")
    from app import settings
    settings.set(tmp_db, {"LITE_DAILY_STREMIO_SEARCH_LIMIT": 1})
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: FakeProvider())
    r1 = client.get(f"/s/{tok}/catalog/movie/gdc.search.json",
                    params={"search": "同一部"})
    r2 = client.get(f"/s/{tok}/catalog/series/gdc.search.json",
                    params={"search": "同一部"})
    assert r1.json()["metas"] and r2.json()["metas"]
    assert db.get_stremio_search_count(tmp_db, _uid(tmp_db, tok)) == 1
    # 新关键词在限额已满时被拒
    r3 = client.get(f"/s/{tok}/catalog/movie/gdc.search.json",
                    params={"search": "新词"})
    assert r3.json() == {"metas": []}


def test_stremio_search_quota_pro_unlimited(tmp_db, monkeypatch):
    tok = make_user(tmp_db, "pro@test.io", tier="pro")
    from app import settings
    settings.set(tmp_db, {"LITE_DAILY_STREMIO_SEARCH_LIMIT": 0})
    monkeypatch.setattr(meta_service, "get_meta_provider", lambda: FakeProvider())
    # Pro 不限：即使限额为 0 也照常返回并计次
    r = client.get(f"/s/{tok}/catalog/series/gdc.search.json",
                   params={"search": "任意"})
    assert r.json()["metas"][0]["id"] == "tt3"
    assert db.get_stremio_search_count(tmp_db, _uid(tmp_db, tok)) == 1


def test_daily_usage_migration_adds_stremio_column(tmp_path):
    """旧库 daily_usage 无 stremio_search_count 时，init 应自动补列且不丢旧数据。"""
    import sqlite3
    path = str(tmp_path / "old.db")
    c = sqlite3.connect(path)
    c.execute(
        """CREATE TABLE daily_usage (
               user_id TEXT NOT NULL, day TEXT NOT NULL,
               search_count INTEGER NOT NULL DEFAULT 0,
               transfer_count INTEGER NOT NULL DEFAULT 0,
               play_count INTEGER NOT NULL DEFAULT 0,
               PRIMARY KEY (user_id, day))"""
    )
    c.execute("INSERT INTO daily_usage (user_id, day, search_count) "
              "VALUES ('u1', '2026-01-01', 5)")
    c.commit()
    c.close()
    db.init(path, SECRET)
    # 旧 search_count/transfer_count 列不再使用；新列自动补齐且不丢旧数据
    assert db.get_stremio_search_count(path, "u1") == 0
    assert db.get_play_count(path, "u1", day="2026-01-01") == 0
    assert db.incr_stremio_search_count(path, "u1") == 1
