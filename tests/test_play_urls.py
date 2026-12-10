"""drpys 直链取链：纯函数、服务编排、API 与 Stremio 兜底（全部离线 Mock）。"""
import asyncio
import time
from urllib.parse import unquote

import httpx
import pytest
from fastapi.testclient import TestClient

import app.config as config
import app.stremio_routes as sr
import app.stream_service as ss
from app import db, settings
from app.meta.base import VideoMeta
from app.main import app
from app.play_urls import DirectPlayLink
from app.play_urls import client as dc
from app.play_urls.service import PlayUrlService, sort_links

client = TestClient(app)
client.__enter__()


# ---------- 移植保真：纯函数 ----------

def test_title_normalization_and_caps():
    assert dc.normalize_title("风骚律师: 第5季") == dc.normalize_title("风骚律师第五季")
    assert dc.title_score("庆余年第五季", "庆余年 第5季") == 0
    assert dc.link_caps(5, 2) == [3, 2]
    assert dc.link_caps(1, 3) == [1]


def test_strict_title_relevance_and_season_pack():
    """搜索相关性不能用「包含关键词」，否则衍生剧/推荐位会占满配额。"""
    assert dc.is_title_relevant("怪奇物语第1季", "怪奇物语", 2016)
    assert dc.is_title_relevant("怪奇物语 第1季 中文字幕", "怪奇物语", 2016)
    assert dc.is_title_relevant("Stranger Things S01E01 2016", "Stranger Things", 2016)
    assert not dc.is_title_relevant("怪奇物语：1985故事集", "怪奇物语", 2016)
    assert not dc.is_title_relevant("怪奇物语，1985故事集", "怪奇物语", 2016)
    assert not dc.is_title_relevant("暗黑第1季 [怪奇物语]", "怪奇物语", 2016)
    assert not dc.is_title_relevant("复仇者联盟1", "复仇者联盟5")
    # 剧集「第 N 季」的播出年晚于首播年属正常，不能连坐否决（否则后续季全被丢）
    assert dc.is_title_relevant("瑞克和莫蒂 第九季（2026） 10集全", "瑞克和莫蒂", 2013)
    assert dc.is_title_relevant(
        "瑞克和莫蒂 第九季 Rick and Morty Season 9 (2026) [1080P] [全10集]",
        "瑞克和莫蒂", 2013)
    assert dc.is_title_relevant("[美漫] 瑞克和莫蒂 第九季 [附前8季] 全10集",
                                "瑞克和莫蒂", 2013)
    # 片头的分类前缀（动画：/美剧：等）不是片名
    assert dc.is_title_relevant("动画：瑞克和莫蒂 第九季 10集全", "瑞克和莫蒂", 2013)
    # 但比首播年更早的年份（同名前作/衍生）仍要否决
    assert not dc.is_title_relevant("怪奇物语 (1985)", "怪奇物语", 2016)
    assert dc.is_season_pack("风骚律师 1-6季", "风骚律师")
    assert dc.is_season_pack("风骚律师 全六季", "风骚律师")
    assert not dc.is_season_pack("怪奇物语：1985故事集", "怪奇物语")


def test_extract_api_meta_ignores_release_date_as_quality():
    meta = dc.extract_api_meta(
        {"vod_remarks": "1968-04-02(华盛顿首映),1968-05-12(英国)",
         "year": "1968", "area": "美国 / 英国"},
        {"url": "https://media.test/v.m3u8", "quality": "枪版"},
    )
    assert meta == {"year": "1968", "area": "美国 / 英国", "quality": "枪版"}


def test_extract_api_meta_ignores_update_progress_as_quality():
    """vod_remarks 里的「全9集/更新至/已完结」是更新进度，不能当清晰度展示。"""
    assert dc.extract_api_meta({"vod_remarks": "全9集"}) == {}
    assert dc.extract_api_meta({"vod_remarks": "更新至12集"}) == {}
    assert dc.extract_api_meta({"vod_remarks": "已完结"}) == {}
    assert dc.extract_api_meta({"vod_remarks": "4KHDR&杜比视界"}) == {
        "quality": "4KHDR&杜比视界"}


def test_mirror_key_collapses_cdn_mirrors_of_same_episode():
    """同一源同一集的多条镜像 CDN 线路（仅域名/线路名不同）应归并成一条。"""
    def link(url, play_from, play_title="第01集"):
        return {"source": "荐片", "title": "怪奇物语 第一季",
                "play_title": play_title, "play_from": play_from, "url": url}

    mirrors = [link("https://cdn1.test/a.m3u8", "极速蓝光"),
               link("https://cdn2.test/b.m3u8", "高清线路1"),
               link("https://cdn3.test/c.m3u8", "LZ线路")]
    assert len(dc.collapse_mirrors(mirrors, per_key=1)) == 1
    # 「第01集修正」是同一集的重发写法，要和「第1集」归并
    fixed = link("https://cdn4.test/d.m3u8", "蓝光线路", "第01集修正")
    plain = link("https://cdn5.test/e.m3u8", "蓝光线路", "第1集")
    assert dc.mirror_key(fixed) == dc.mirror_key(plain)
    assert len(dc.collapse_mirrors([fixed, plain], per_key=1)) == 1


def test_mirror_key_keeps_distinct_episodes_and_4k_band():
    def link(url, play_title, play_from="线路1"):
        return {"source": "荐片", "title": "怪奇物语 第一季",
                "play_title": play_title, "play_from": play_from, "url": url}

    assert dc.mirror_key(link("https://c.test/1.m3u8", "第1集")) != \
        dc.mirror_key(link("https://c.test/2.m3u8", "第2集"))
    # 同源同集，但一个是真 4K、一个是高清/未知，必须各自成键，不能互相顶掉
    hd = link("https://c.test/hd.m3u8", "第1集", "高清线路")
    uhd = link("https://c.test/4k.m3u8", "第1集", "2160P 4K HDR")
    assert dc.mirror_key(hd) != dc.mirror_key(uhd)
    assert len(dc.collapse_mirrors([hd, uhd], per_key=1)) == 2


def test_collapse_mirrors_prefers_distinct_hosts():
    """取链阶段按主机去重：前几条都落在同一失效域名时，仍能保住其它能播的 CDN。"""
    def link(url):
        return {"source": "荐片", "title": "怪奇物语 第一季",
                "play_title": "第1集", "play_from": "线路", "url": url}

    links = [link("https://cdn1.test/a.m3u8"), link("https://cdn1.test/b.m3u8"),
             link("https://cdn2.test/c.m3u8"), link("https://cdn3.test/d.m3u8")]
    assert [x["url"] for x in dc.collapse_mirrors(links, per_key=2,
                                                  distinct_host=True)] == [
        "https://cdn1.test/a.m3u8", "https://cdn2.test/c.m3u8"]
    # 不开 distinct_host 就按顺序取满 per_key 条
    assert [x["url"] for x in dc.collapse_mirrors(links, per_key=2)] == [
        "https://cdn1.test/a.m3u8", "https://cdn1.test/b.m3u8"]


def test_is_netdisk_site_detects_pan_sources():
    """盘搜/推送代理这类网盘源要在取链名额里单独保底，普通在线源不算。"""
    from app.play_urls.service import _is_netdisk_site
    assert _is_netdisk_site({"name": "盘搜[盘](DS)", "api": "http://x/api"})
    assert _is_netdisk_site({"name": "push_agent(DS)", "api": "push://push_agent"})
    assert not _is_netdisk_site({"name": "网飞猫[优](DS)", "api": "http://x/api"})


def test_parse_play_items_and_direct_filter():
    vod = {"vod_play_from": "线路1$$$线路2",
           "vod_play_url": "第1集$p1#第2集$p2$$$完整版$p3"}
    assert dc.parse_play_items(vod) == [
        ("线路1", "第1集", "p1"), ("线路1", "第2集", "p2"),
        ("线路2", "完整版", "p3")]
    assert dc.is_direct_link({"url": "https://a", "parse": 0})
    assert dc.is_direct_link({"url": "https://a", "parse": "false"})
    assert not dc.is_direct_link({"url": "https://a", "parse": 1})
    assert not dc.is_direct_link({"url": "", "parse": 0})
    assert dc._strip_query_param("https://a/v?api_key=x&n=1", "API_KEY") == \
        "https://a/v?n=1"


def test_pick_direct_url_from_netdisk_play_response():
    """网盘播放响应是 [名称, 地址, ...] 扁平数组，要挑直链并去掉 #isVideo 片段。"""
    played = {"parse": 0, "url": [
        "无限super",
        "https://cdn.test/a.mp4#isVideo=true##fastPlayMode##threads=20#",
        "无限猫super",
        "https://drpys.test/mediaProxy?thread=6&url=x",
    ], "header": {"Cookie": "c=1"}}
    assert dc.iter_played_urls(played["url"]) == [
        ("无限super", "https://cdn.test/a.mp4#isVideo=true##fastPlayMode##threads=20#"),
        ("无限猫super", "https://drpys.test/mediaProxy?thread=6&url=x"),
    ]
    assert dc.pick_direct_url(played) == ("无限super", "https://cdn.test/a.mp4")
    assert dc.strip_url_fragment("https://a/b.mp4#x#y") == "https://a/b.mp4"
    # 单字符串 / 纯地址数组 / 对象数组都要兼容
    assert dc.pick_direct_url({"url": "https://cdn.test/s.mp4"}) == \
        ("", "https://cdn.test/s.mp4")
    assert dc.pick_direct_url({"url": ["https://cdn.test/x.mp4"]}) == \
        ("", "https://cdn.test/x.mp4")
    assert dc.pick_direct_url(
        {"url": [{"name": "原画", "url": "https://cdn.test/y.mp4"}]}) == \
        ("原画", "https://cdn.test/y.mp4")
    # 只剩 mediaProxy 时没有可直连的地址
    assert dc.pick_direct_url(
        {"url": ["猫", "https://drpys.test/mediaProxy?url=x"]}) is None


def test_pick_direct_url_skips_local_proxy_for_baidu():
    """百度播放响应含 CDN 直链 + mediaGo 本机代理线（127.0.0.1），只能取直链。"""
    played = {"parse": 0, "url": [
        "原画",
        "https://d.pcs.baidu.com/file/abc?fid=1#isVideo=true##fastPlayMode##threads=10#",
        "原代本",
        "http://127.0.0.1:7777/?thread=10&form=urlcode&randUa=1"
        "&url=https%3A%2F%2Fd.pcs.baidu.com%2Ffile%2Fabc",
    ], "header": {"User-Agent": "netdisk;P2SP;2.2.91.136;android-android;"}}
    assert dc.pick_direct_url(played) == \
        ("原画", "https://d.pcs.baidu.com/file/abc?fid=1")
    # 只有本机代理线时没有可返回的直链
    assert dc.pick_direct_url(
        {"url": ["原代本", "http://127.0.0.1:7777/?url=x"]}) is None
    # raw 兜底也不能把本机代理线当成地址返回
    assert dc.raw_played_url(
        {"url": ["原代本", "http://127.0.0.1:7777/?url=x"]}) == ""
    assert dc.raw_played_url({"url": "http://127.0.0.1:7777/?url=x"}) == ""
    assert dc._is_local_playback_url("http://localhost:7777/?url=x")
    assert dc._is_local_playback_url("http://[::1]:7777/")
    assert not dc._is_local_playback_url("https://d.pcs.baidu.com/file/abc")


def test_is_netdisk_link_recognizes_baidu_without_cookie():
    """百度直链没有 Cookie，只有 netdisk UA / pcs 主机，也要判定为网盘短缓存。"""
    assert dc.is_netdisk_link(
        {"url": "https://d.pcs.baidu.com/file/abc?fid=1",
         "headers": {"User-Agent": "netdisk;P2SP;2.2.91.136;android-android;"}})
    assert dc.is_netdisk_link(
        {"url": "https://appall01.baidupcs.com/file/abc", "headers": {}})
    assert dc.is_netdisk_link(
        {"url": "https://cdn.test/a.mp4", "headers": {"Cookie": "c=1"}})
    assert not dc.is_netdisk_link(
        {"url": "https://cdn.test/a.mp4",
         "headers": {"User-Agent": "Mozilla/5.0"}})
    assert not dc.is_netdisk_link({"url": "https://cdn.test/a.mp4"})


def test_push_share_url_and_raw_fallback():
    assert dc.push_share_url({"url": "push://https://pan.quark.cn/s/abc"}) == \
        "https://pan.quark.cn/s/abc"
    assert dc.push_share_url(
        {"url": ["线路", "push://https://pan.quark.cn/s/abc"]}) == \
        "https://pan.quark.cn/s/abc"
    assert dc.push_share_url({"url": "https://cdn.test/a.mp4"}) == ""
    assert dc.pick_direct_url({"url": "push://https://pan.quark.cn/s/abc"}) is None
    # 非 Stremio 调用仍保留 magnet 等地址，交给 playable_only 过滤
    assert dc.raw_played_url({"url": "magnet:?xt=urn:btih:abc"}) == \
        "magnet:?xt=urn:btih:abc"


# ---------- 服务编排（MockTransport） ----------

@pytest.fixture()
def service_env(tmp_path, monkeypatch):
    path = str(tmp_path / "play.db")
    db.init(path)
    monkeypatch.setattr(config, "DB_PATH", path)
    monkeypatch.setattr(settings, "_cache", {
        "DRPYS_ENABLED": True, "DRPYS_API_PWD": "secret",
        "DRPYS_BASE_URL": "http://drpys.test", "DRPYS_ADMIN_USER": "",
        "DRPYS_ADMIN_PASS": "", "DRPYS_CACHE_TTL": 0,
        "DRPYS_CHECK": False, "DRPYS_REPORT_USAGE": False,
        "DRPYS_TIMEOUT": 5.0, "DRPYS_LIMIT": 2, "DRPYS_MAX_LINKS": 4,
        "DRPYS_WORKERS": 2, "DRPYS_MAX_SITES": 0,
        "DRPYS_CHECK_TIMEOUT": 2.0, "DRPYS_STREAM_LINKS": 2,
        "DRPYS_SOURCE_ITEM_LIMIT": 6, "DRPYS_SUB": "you",
    })
    return path


def _drpys_handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    params = dict(request.url.params)
    if path == "/config":
        return httpx.Response(200, json={"sites": [
            {"name": "源A", "api": "http://drpys.test/api/a", "searchable": True},
            {"name": "源B", "api": "http://drpys.test/api/b", "searchable": True},
        ]})
    if path.startswith("/api/"):
        if params.get("ac") == "detail":
            return httpx.Response(200, json={"list": [{
                "vod_name": "庆余年 第5季",
                "vod_play_from": "线路1",
                "vod_play_url": "第1集$p1#第2集$p2",
                "headers": {"X-Detail": "1"},
            }]})
        if "play" in params:
            if params["play"] == "p2":
                return httpx.Response(200, json={"url": "https://media.test/2.mp4",
                                                 "parse": 1})
            return httpx.Response(200, json={
                "url": "https://media.test/1.mp4", "parse": 0,
                "headers": {"X-Play": "1"}})
        return httpx.Response(200, json={
            "list": [{"vod_id": "v1", "vod_name": "庆余年 第5季"}],
            "headers": {"X-Search": "1"}})
    return httpx.Response(404, json={"detail": "not found"})


@pytest.mark.asyncio
async def test_service_search_filters_parse_and_merges_headers(service_env):
    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(_drpys_handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("庆余年 第5季", limit=2, max_links=4)
    assert result["sources"] == ["源A", "源B"]
    # 两个源返回同一直链时只保留一条，避免 Stremio 展示重复流
    assert len(result["links"]) == 1
    assert {link["source"] for link in result["links"]} == {"源A"}
    link = result["links"][0]
    assert link["url"] == "https://media.test/1.mp4"
    assert link["play_title"] == "第1集"
    assert link["headers"] == {"X-Search": "1", "X-Detail": "1", "X-Play": "1"}
    assert result["errors"] == []


@pytest.mark.asyncio
async def test_service_search_source_filter_and_not_configured(service_env):
    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(_drpys_handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    one = await svc.search("庆余年", sources=["源B"], limit=1, max_links=1)
    assert one["sources"] == ["源B"]
    assert len(one["links"]) == 1

    settings._cache["DRPYS_API_PWD"] = ""
    off = await svc.search("庆余年", limit=1, max_links=1)
    assert off["links"] == []
    assert "未配置" in off["errors"][0]


@pytest.mark.asyncio
async def test_search_many_skips_english_fallback_when_chinese_enough(service_env):
    """中文名已产出足够可播链接时，不再跑命中率为零的英文名兜底（省时省带宽）。"""
    searched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "源A", "api": "http://drpys.test/api/a",
                 "searchable": True}]})
        if params.get("ac") == "detail":
            return httpx.Response(200, json={"list": [{
                "vod_name": "庆余年", "vod_play_from": "线路1",
                "vod_play_url": "第1集$p1#第2集$p2"}]})
        if "play" in params:
            return httpx.Response(200, json={
                "url": f"https://media.test/{params['play']}.mp4", "parse": 0})
        searched.append(params.get("wd", ""))
        return httpx.Response(200, json={
            "list": [{"vod_id": "v1", "vod_name": "庆余年"}]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search_many(["庆余年", "Joy of Life"], limit=1,
                                   max_links=4, check=False, ok_limit=1,
                                   season=1, episode=1, use_cache=False)
    assert result["links"]
    assert "Joy of Life" not in searched


@pytest.mark.asyncio
async def test_playable_only_skips_non_http_sources(service_env):
    """Stremio 兜底不能让 magnet/push 源占掉 DRPYS_LIMIT 的有效源名额。"""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "磁力源", "api": "http://drpys.test/api/a", "searchable": True},
                {"name": "直链源", "api": "http://drpys.test/api/b", "searchable": True},
            ]})
        if params.get("ac") == "detail":
            url = ("magnet:?xt=urn:btih:abc" if path.endswith("/a")
                   else "https://media.test/b.mp4")
            return httpx.Response(200, json={"list": [{
                "vod_name": "庆余年", "vod_play_from": "线路1",
                "vod_play_url": "正片$p1", "url": url,
            }]})
        if "play" in params:
            url = ("magnet:?xt=urn:btih:abc" if path.endswith("/a")
                   else "https://media.test/b.mp4")
            return httpx.Response(200, json={"url": url, "parse": 0})
        return httpx.Response(200, json={
            "list": [{"vod_id": "v1", "vod_name": "庆余年"}]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    script = await svc.search("庆余年", limit=1, max_links=4)
    assert script["sources"] == ["磁力源"]
    assert script["links"][0]["url"].startswith("magnet:")

    stremio = await svc.search("庆余年", limit=1, max_links=4,
                               playable_only=True)
    assert stremio["sources"] == ["直链源"]
    assert [link["url"] for link in stremio["links"]] == [
        "https://media.test/b.mp4"]


@pytest.mark.asyncio
async def test_push_netdisk_source_yields_cdn_direct_link(service_env):
    """夸克影视[盘] 这类源在播放阶段返回 push://<分享链接>，
    应转交 push_agent 解析成最终 CDN 直链并带上 header.Cookie。"""
    calls: list[str] = []
    push_timeouts: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        if path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "夸克影视[盘](DS)", "api": "http://drpys.test/api/pan",
                 "searchable": True},
                {"name": "推送代理(DS)", "api": "http://drpys.test/api/push_agent",
                 "searchable": False},
            ]})
        if path.endswith("/push_agent"):
            calls.append("push")
            timeout = request.extensions.get("timeout") or {}
            push_timeouts.append(float(timeout.get("read") or 0))
            if params.get("ac") == "vod":
                return httpx.Response(200, json={"list": [{
                    "vod_name": "奥德赛",
                    "vod_play_from": "Quark-share123",
                    "vod_play_url": "奥德赛.2026.mp4$tok123"}]})
            if "play" in params:
                return httpx.Response(200, json={
                    "parse": 0,
                    "url": ["无限super",
                            "https://cdn.quark.test/a.mp4#isVideo=true##threads=20#",
                            "无限猫super",
                            "http://drpys.test/mediaProxy?url=x"],
                    "header": {"Cookie": "b-user-id=abc; __pus=def"}})
            return httpx.Response(200, json={"list": []})
        if params.get("ac") == "detail":
            return httpx.Response(200, json={"list": [{
                "vod_name": "奥德赛", "vod_play_from": "夸克",
                "vod_play_url": "夸克网盘$push://https://pan.quark.cn/s/share123"}]})
        if "play" in params:
            calls.append("pan")
            return httpx.Response(200, json={
                "parse": 0, "url": "push://https://pan.quark.cn/s/share123"})
        return httpx.Response(200, json={
            "list": [{"vod_id": "v1", "vod_name": "奥德赛"}]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("奥德赛", limit=1, max_links=2, use_cache=False,
                              playable_only=True, timeout=1.0)
    assert result["sources"] == ["夸克影视[盘](DS)"]
    assert len(result["links"]) == 1
    link = result["links"][0]
    # push:// 已被换成不带 /mediaProxy 的直链，且去掉了 #isVideo 片段
    assert link["url"] == "https://cdn.quark.test/a.mp4"
    assert link["headers"]["Cookie"] == "b-user-id=abc; __pus=def"
    assert link["play_from"] == "Quark-share123"
    assert link["play_title"] == "奥德赛.2026.mp4"
    assert "push" in calls and "pan" in calls
    # 即使普通搜索超时只有 1s，push_agent 解析仍用放宽后的超时（否则会整批失败）
    assert push_timeouts and min(push_timeouts) >= dc.PUSH_RESOLVE_TIMEOUT


@pytest.mark.asyncio
async def test_push_netdisk_series_filters_episode(service_env):
    """网盘源的播放项标题只有“夸克网盘”、没有集号；按集取链时不能提前丢弃，
    应交给 push_agent 解析出文件列表后只保留目标集。"""

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "夸克影视[盘](DS)", "api": "http://drpys.test/api/pan",
                 "searchable": True},
                {"name": "推送代理(DS)", "api": "http://drpys.test/api/push_agent",
                 "searchable": False},
            ]})
        if request.url.path.endswith("/push_agent"):
            if params.get("ac") == "vod":
                return httpx.Response(200, json={"list": [{
                    "vod_name": "流人",
                    "vod_play_from": "Quark-shareabc",
                    "vod_play_url": "流人.S01E01.mp4$tok1#流人.S01E02.mp4$tok2"}]})
            play = str(params.get("play") or "")
            episode = 1 if play == "tok1" else 2
            return httpx.Response(200, json={
                "parse": 0,
                "url": ["无限super", f"https://cdn.quark.test/e{episode}.mp4"],
                "header": {"Cookie": "c=1"}})
        if params.get("ac") == "detail":
            return httpx.Response(200, json={"list": [{
                "vod_name": "流人", "vod_play_from": "夸克",
                "vod_play_url": "夸克网盘$push://https://pan.quark.cn/s/shareabc"}]})
        if "play" in params:
            return httpx.Response(200, json={
                "parse": 0, "url": "push://https://pan.quark.cn/s/shareabc"})
        return httpx.Response(200, json={
            "list": [{"vod_id": "v1", "vod_name": "流人 第一季"}]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("流人", season=1, episode=1, limit=1, max_links=5,
                              use_cache=False, playable_only=True, timeout=5.0)
    urls = [link["url"] for link in result["links"]]
    assert urls == ["https://cdn.quark.test/e1.mp4"]
    assert result["links"][0]["play_title"] == "流人.S01E01.mp4"


@pytest.mark.asyncio
async def test_season_title_lies_falls_back_to_file_season(service_env):
    """搜索结果标题写错季号也要能取到目标季：pansou 的「风骚律师 第一季」
    实际是 S01-S06 合集，按第 6 季取链时应回退到该条目并按文件级季号挑选。"""

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "盘搜[盘](DS)", "api": "http://drpys.test/api/pan",
                 "searchable": True},
                {"name": "推送代理(DS)", "api": "http://drpys.test/api/push_agent",
                 "searchable": False},
            ]})
        if request.url.path.endswith("/push_agent"):
            if params.get("ac") == "vod":
                return httpx.Response(200, json={"list": [{
                    "vod_name": "风骚律师",
                    "vod_play_from": "Quark-x",
                    "vod_play_url": "风骚律师.S01E02.mp4$tok1#风骚律师.S06E02.mp4$tok6"}]})
            play = str(params.get("play") or "")
            return httpx.Response(200, json={
                "parse": 0,
                "url": f"https://cdn.quark.test/{play}.mp4",
                "header": {"Cookie": "c=1"}})
        if params.get("ac") == "detail":
            return httpx.Response(200, json={"list": [{
                "vod_name": "风骚律师 第一季", "vod_play_from": "夸克",
                "vod_play_url": "夸克网盘$push://https://pan.quark.cn/s/shareabc"}]})
        if "play" in params:
            return httpx.Response(200, json={
                "parse": 0, "url": "push://https://pan.quark.cn/s/shareabc"})
        return httpx.Response(200, json={
            "list": [{"vod_id": "v1", "vod_name": "风骚律师 第一季"}]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("风骚律师", season=6, episode=2, limit=1, max_links=5,
                              use_cache=False, playable_only=True, timeout=5.0)
    assert [link["url"] for link in result["links"]] == \
        ["https://cdn.quark.test/tok6.mp4"]
    assert result["links"][0]["play_title"] == "风骚律师.S06E02.mp4"


@pytest.mark.asyncio
async def test_push_resolve_skips_wrong_season(service_env):
    """push_agent 详情含多季时，按目标季过滤，避免“要第 5 季却播第 1 季”。"""

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if params.get("ac") == "vod":
            return httpx.Response(200, json={"list": [{
                "vod_name": "流人", "vod_play_from": "Quark-x",
                "vod_play_url": "流人.S01E01.mp4$tok1#流人.S05E01.mp4$tok5"}]})
        play = str(params.get("play") or "")
        return httpx.Response(200, json={
            "parse": 0, "url": ["无限super", f"https://cdn.test/{play}.mp4"],
            "header": {"Cookie": "c=1"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 timeout=5.0) as client:
        got = await dc._resolve_push_played(
            client, "http://drpys.test/api/push_agent", "",
            "https://pan.quark.cn/s/x", 1.0, episode=1, season=5)
    assert got is not None
    flag, play_title, play_id, played = got
    assert play_title == "流人.S05E01.mp4"
    assert play_id == "tok5"
    assert dc.pick_direct_url(played) == ("无限super", "https://cdn.test/tok5.mp4")


@pytest.mark.asyncio
async def test_push_link_kept_raw_when_no_push_agent(service_env):
    """没有 push_agent 时，非 Stremio 调用仍保留 push:// 原始地址，
    playable_only 再把它过滤掉。"""

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "夸克影视[盘](DS)", "api": "http://drpys.test/api/pan",
                 "searchable": True}]})
        if params.get("ac") == "detail":
            return httpx.Response(200, json={"list": [{
                "vod_name": "奥德赛", "vod_play_from": "夸克",
                "vod_play_url": "夸克网盘$push://https://pan.quark.cn/s/share123"}]})
        if "play" in params:
            return httpx.Response(200, json={
                "parse": 0, "url": "push://https://pan.quark.cn/s/share123"})
        return httpx.Response(200, json={
            "list": [{"vod_id": "v1", "vod_name": "奥德赛"}]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    api = await svc.search("奥德赛", limit=1, max_links=2, use_cache=False)
    assert api["links"][0]["url"] == "push://https://pan.quark.cn/s/share123"

    stremio = await svc.search("奥德赛", limit=1, max_links=2, use_cache=False,
                               playable_only=True)
    assert stremio["links"] == []
    assert stremio["sources"] == []


@pytest.mark.asyncio
async def test_config_fetch_uses_default_sub_and_explicit_override(service_env):
    """搜索拉取 drpys /config 时默认带 sub=you；调用方显式 subs 时以请求为准。"""
    config_params: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/config":
            config_params.append(dict(request.url.params))
        return _drpys_handler(request)

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    await svc.search("庆余年", limit=1, max_links=1)
    assert config_params[-1].get("sub") == "you"

    await svc.search("庆余年", subs=["all"], limit=1, max_links=1)
    assert config_params[-1].get("sub") == "all"


@pytest.mark.asyncio
async def test_source_item_limit_is_independent_of_source_limit(service_env):
    """一个源命中多季时，只抓前 source_item_limit 条；DRPYS_LIMIT 不再压缩它。"""
    detail_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "源A", "api": "http://drpys.test/api/a", "searchable": True}]})
        if "play" in params:
            return httpx.Response(200, json={
                "url": f"https://media.test/{params['play']}.mp4", "parse": 0})
        if params.get("ac") == "detail":
            vod_id = params["ids"]
            detail_ids.append(vod_id)
            return httpx.Response(200, json={"list": [{
                "vod_name": f"庆余年 {vod_id}", "vod_play_from": "线路1",
                "vod_play_url": f"完整版${vod_id}"}]})
        return httpx.Response(200, json={"list": [
            {"vod_id": f"v{i}", "vod_name": f"庆余年 第{i}季"} for i in range(1, 9)]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("庆余年", limit=1, source_item_limit=6,
                              max_links=4, use_cache=False)
    assert detail_ids[:6] == [f"v{i}" for i in range(1, 7)]
    assert len(detail_ids) == 6          # 前 6 季都抓了，不受 limit=1 / max_links=4 影响
    assert len(result["links"]) == 4     # 输出仍受 max_links 约束
    assert result["sources"] == ["源A"]

    detail_ids.clear()
    await svc.search("庆余年", limit=2, source_item_limit=6,
                     max_links=4, use_cache=False)
    assert len(detail_ids) == 6          # 放宽 DRPYS_LIMIT 不改变单源抓取条目数


@pytest.mark.asyncio
async def test_season_filter_skips_other_shows_and_falls_back_to_pack(service_env):
    """按季取链：只抓片名匹配的关键词同季条目，避免同季无关剧集混入；
    源里没有明确季号时回退到“1-6季”这类合集条目。"""
    detail_ids: list[str] = []
    titles = {"s3": "风骚律师 第三季", "other": "皇家律师 第三季",
              "pack": "风骚律师 1-6季"}

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "源A", "api": "http://drpys.test/api/a", "searchable": True},
                {"name": "源B", "api": "http://drpys.test/api/b", "searchable": True}]})
        if "play" in params:
            return httpx.Response(200, json={
                "url": f"https://media.test/{params['play']}.mp4", "parse": 0})
        if params.get("ac") == "detail":
            vod_id = params["ids"]
            detail_ids.append(vod_id)
            return httpx.Response(200, json={"list": [{
                "vod_name": titles[vod_id], "vod_play_from": "线路1",
                "vod_play_url": f"第1集${vod_id}"}]})
        if request.url.path.endswith("/b"):
            return httpx.Response(200, json={"list": [
                {"vod_id": "other", "vod_name": "皇家律师 第三季"}]})
        return httpx.Response(200, json={"list": [
            {"vod_id": "other", "vod_name": "皇家律师 第三季"},
            {"vod_id": "pack", "vod_name": "风骚律师 1-6季"},
            {"vod_id": "s3", "vod_name": "风骚律师 第三季"},
        ]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    third = await svc.search("风骚律师", limit=2, max_links=4,
                             season=3, use_cache=False)
    assert detail_ids == ["s3"]              # 同季的《皇家律师》不抓
    assert third["sources"] == ["源A"]       # 只有无关剧的源直接跳过
    assert third["links"][0]["title"] == "风骚律师 第三季"

    detail_ids.clear()
    fourth = await svc.search("风骚律师", limit=1, max_links=4,
                              season=4, use_cache=False)
    assert detail_ids == ["pack"]            # 没有第 4 季条目 → 合集兜底
    assert fourth["links"][0]["title"] == "风骚律师 1-6季"


@pytest.mark.asyncio
async def test_season_fallback_prefers_unlabeled_over_other_seasons(service_env):
    """请求某季但源里没有该季条目时，优先抓未标季号的条目，不抓明确标了别的季的。

    剧集季的播出年晚于首播年属正常（如《瑞克和莫蒂》2013 首播、第九季 2026），
    这类条目要能通过片名过滤；但请求第 1 季时不能把它们当成第 1 季去解析。
    """
    detail_ids: list[str] = []
    titles = {"v2013": "瑞克和莫蒂 (2013)", "v9": "瑞克和莫蒂 第九季 (2026)"}

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "源A", "api": "http://drpys.test/api/a", "searchable": True}]})
        if "play" in params:
            return httpx.Response(200, json={
                "url": f"https://media.test/{params['play']}.mp4", "parse": 0})
        if params.get("ac") == "detail":
            vod_id = params["ids"]
            detail_ids.append(vod_id)
            return httpx.Response(200, json={"list": [{
                "vod_name": titles[vod_id], "vod_play_from": "线路1",
                "vod_play_url": f"第1集${vod_id}"}]})
        return httpx.Response(200, json={"list": [
            {"vod_id": "v9", "vod_name": "瑞克和莫蒂 第九季 (2026)"},
            {"vod_id": "v2013", "vod_name": "瑞克和莫蒂 (2013)"},
        ]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("瑞克和莫蒂", limit=2, max_links=4,
                              season=1, year=2013, use_cache=False)
    assert detail_ids == ["v2013"]           # 未标季号的整包优先，别的季不抓
    assert [link["title"] for link in result["links"]] == ["瑞克和莫蒂 (2013)"]


@pytest.mark.asyncio
async def test_season_fallback_to_all_when_no_unlabeled(service_env):
    """没有未标季号的条目时，仍退回抓全部片名相关条目（标题季号可能不可靠）。"""
    detail_ids: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "源A", "api": "http://drpys.test/api/a", "searchable": True}]})
        if "play" in params:
            return httpx.Response(200, json={
                "url": f"https://media.test/{params['play']}.mp4", "parse": 0})
        if params.get("ac") == "detail":
            detail_ids.append(params["ids"])
            return httpx.Response(200, json={"list": [{
                "vod_name": "风骚律师 第一季", "vod_play_from": "线路1",
                "vod_play_url": f"第1集${params['ids']}"}]})
        return httpx.Response(200, json={"list": [
            {"vod_id": "s1", "vod_name": "风骚律师 第一季"},
            {"vod_id": "s2", "vod_name": "风骚律师 第二季"},
        ]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    await svc.search("风骚律师", limit=2, max_links=4, season=3, use_cache=False)
    assert sorted(detail_ids) == ["s1", "s2"]


@pytest.mark.asyncio
async def test_strict_search_drops_spinoff_news_and_wrong_show(service_env):
    """怪奇物语回归：第 1 季只返回本剧真正条目，衍生剧/推荐位不得占源名额。"""
    detail_ids: list[str] = []
    play_ids: list[str] = []
    titles = {
        "s1": "怪奇物语第1季",
        "spin": "怪奇物语：1985故事集",
        "dark": "暗黑第1季 [怪奇物语]",
        "news": "[中国电影报道]《怪奇物语》幕后特辑",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [
                {"name": "小苹果", "api": "http://drpys.test/api/a", "searchable": True},
                {"name": "毒舌影视", "api": "http://drpys.test/api/b", "searchable": True},
            ]})
        if "play" in params:
            play_ids.append(params["play"])
            return httpx.Response(200, json={
                "url": f"https://media.test/{params['play']}.mp4", "parse": 0})
        if params.get("ac") == "detail":
            vod_id = params["ids"]
            detail_ids.append(vod_id)
            plays = "01$s1#02$s1e2" if vod_id == "s1" else f"01${vod_id}"
            return httpx.Response(200, json={"list": [{
                "vod_name": titles[vod_id], "vod_play_from": "线路1",
                "vod_play_url": plays}]})
        if request.url.path.endswith("/b"):
            items = [{"vod_id": "spin", "vod_name": titles["spin"]},
                     {"vod_id": "news", "vod_name": titles["news"]}]
        else:
            items = [{"vod_id": "dark", "vod_name": titles["dark"]},
                     {"vod_id": "spin", "vod_name": titles["spin"]},
                     {"vod_id": "s1", "vod_name": titles["s1"]}]
        return httpx.Response(200, json={"list": items})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("怪奇物语", limit=2, max_links=10, check=False,
                              season=1, year=2016, use_cache=False)
    assert detail_ids == ["s1"]
    assert result["sources"] == ["小苹果"]
    assert [link["title"] for link in result["links"]] == [
        "怪奇物语第1季", "怪奇物语第1季"]

    detail_ids.clear()
    play_ids.clear()
    episode_two = await svc.search("怪奇物语", limit=2, max_links=10, check=False,
                                   season=1, year=2016, episode=2, use_cache=False)
    assert detail_ids == ["s1"]
    assert play_ids == ["s1e2"]      # 非目标集不发起播放解析请求
    assert [link["play_title"] for link in episode_two["links"]] == ["02"]


@pytest.mark.asyncio
async def test_check_links_stops_after_enough_ok(monkeypatch):
    """凑够 Stremio 需要的条数就不再逐条探测，未检查的链接留给 only_ok 过滤。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    checked: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        checked.append(request.url.path)
        if "ok" in request.url.path:
            return httpx.Response(206)
        await asyncio.sleep(0.05)   # 坏链慢，验证达标后不再等待它们
        return httpx.Response(530)

    links = [DirectPlayLink(source="源A",
                            url=("https://media.test/ok.mp4" if i == 0
                                 else f"https://media.test/bad{i}.mp4"))
             for i in range(10)]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        count = await dc.check_links(check_client, links, 2.0, stop_after_ok=1)
    assert count < 10                 # 达标即停，不再等慢链全查完
    assert links[0].check["ok"] is True
    assert links[-1].check is None    # 末尾未检查，留给 only_ok 过滤


@pytest.mark.asyncio
async def test_check_links_on_ok_callback(monkeypatch):
    """每验证通过一条就回调一次，供超时前提前返回部分直链。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(206 if "ok" in request.url.path else 530)

    ok: list = []
    links = [DirectPlayLink(source="源A", url="https://media.test/ok.mp4"),
             DirectPlayLink(source="源A", url="https://media.test/bad.mp4")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        await dc.check_links(check_client, links, 2.0, stop_after_ok=2,
                             on_ok=ok.append)
    assert [link.url for link in ok] == ["https://media.test/ok.mp4"]


@pytest.mark.asyncio
async def test_check_links_probes_each_link(monkeypatch):
    """同源两条链接状态不同：逐条检查不得把 530 共享成 206。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    checked = []

    def handler(request: httpx.Request) -> httpx.Response:
        checked.append(request.url.path)
        return httpx.Response(206 if "ok" in request.url.path else 530)

    links = [DirectPlayLink(source="源A", url="https://media.test/ok.mp4"),
             DirectPlayLink(source="源A", url="https://media.test/bad.mp4")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        count = await dc.check_links(check_client, links, 2.0)
    assert count == 2
    assert len(checked) >= 2  # HEAD + 可能的 GET
    assert links[0].check["ok"] is True
    assert links[0].check["status"] == 206
    assert links[1].check["ok"] is False
    assert links[1].check["status"] == 530


@pytest.mark.asyncio
async def test_check_link_extracts_size_type_and_duration(monkeypatch):
    """探测时尽力读 Content-Range/Content-Type、m3u8 EXTINF 与 MP4 moov 时长。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    mvhd = bytearray(20)
    mvhd[12:16] = (1000).to_bytes(4, "big")
    mvhd[16:20] = (7320000).to_bytes(4, "big")  # 7320 秒 = 2:02:00
    mvhd_box = (len(mvhd) + 8).to_bytes(4, "big") + b"mvhd" + bytes(mvhd)
    mp4 = (len(mvhd_box) + 8).to_bytes(4, "big") + b"moov" + mvhd_box
    headers = {"Content-Range": "bytes 0-1023/5368709120",
               "Content-Type": "video/mp4"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers=headers)
        return httpx.Response(206, headers=headers, content=mp4)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client, "https://media.test/v.mp4", {}, 2.0)
    assert result["ok"] is True
    assert result["meta"] == {"size": "5.0GB", "format": "MP4",
                              "duration": "2:02:00"}


@pytest.mark.asyncio
async def test_check_link_m3u8_duration_and_partial_length(monkeypatch):
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    playlist_headers = {"Content-Type": "application/vnd.apple.mpegurl",
                        "Content-Length": "161700"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/a.ts", "/b.ts"):
            if request.method == "GET":
                return httpx.Response(206, headers={"Content-Length": "1024",
                                                    "Content-Type": "video/mp2t"},
                                      content=b"\x47" * 1024)
            return httpx.Response(200, headers={"Content-Length": "524288"})
        if request.method == "HEAD":
            return httpx.Response(200, headers=playlist_headers)
        return httpx.Response(206, headers=playlist_headers,
                              content=b"#EXTM3U\n#EXTINF:600,\na.ts\n"
                                      b"#EXTINF:600,\nb.ts\n"
                                      b"#EXT-X-ENDLIST\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client, "https://media.test/v.m3u8", {}, 2.0)
    assert result["ok"] is True
    # 播放列表 161.7KB 不冒充影片大小；抽样两个分片各 512KB → 估算总量约 1.0MB
    assert result["meta"] == {"format": "M3U8", "duration": "20:00",
                              "size": "约 1.0MB"}


@pytest.mark.asyncio
async def test_check_link_drops_truncated_m3u8_duration(monkeypatch):
    """播放列表超过读取上限时不可累加时长，否则会给出严重偏低的错误值。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    monkeypatch.setattr(dc, "_M3U8_META_LIMIT", 512)  # 缩小样本，保持测试快速
    long_playlist = (b"#EXTM3U\n"
                     + b"#EXTINF:600,\nsegment.ts\n" * 100)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200, headers={
                "Content-Type": "application/vnd.apple.mpegurl"})
        return httpx.Response(200, content=long_playlist)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client, "https://media.test/v.m3u8", {}, 2.0)
    assert result["ok"] is True
    assert "duration" not in result["meta"]


@pytest.mark.asyncio
async def test_check_link_master_playlist_uses_highest_resolution(monkeypatch):
    """master 里有多个变体时，优先选 RESOLUTION 最高的，并记录真实分辨率。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    master = (b"#EXTM3U\n"
              b"#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1280x720\n"
              b"low/index.m3u8\n"
              b"#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=3840x2160\n"
              b"high/index.m3u8\n"
              b"#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1920x1080\n"
              b"mid/index.m3u8\n")
    media = b"#EXTM3U\n#EXTINF:600,\nseg.ts\n#EXT-X-ENDLIST\n"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/index.m3u8":
            return httpx.Response(200, content=master)
        if path == "/high/index.m3u8":
            return httpx.Response(200, content=media)
        if path == "/high/seg.ts":
            if request.method == "GET":
                return httpx.Response(206, headers={"Content-Type": "video/mp2t"},
                                      content=b"\x47" * 1024)
            return httpx.Response(200, headers={"Content-Length": "524288"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/index.m3u8", {}, 2.0)
    assert result["ok"] is True
    assert result["meta"]["resolution"] == "3840x2160"
    assert result["meta"]["duration"] == "10:00"


@pytest.mark.asyncio
async def test_check_link_master_resolution_without_metadata(monkeypatch):
    """Stremio 用 metadata=False 只读 master/变体播放列表，不探测首分片。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    requested: list[tuple[str, str]] = []
    master = (b"#EXTM3U\n"
              b"#EXT-X-STREAM-INF:BANDWIDTH=800000,RESOLUTION=1920x1080\n"
              b"high/index.m3u8\n")
    media = b"#EXTM3U\n#EXTINF:600,\nseg.ts\n#EXT-X-ENDLIST\n"

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append((request.method, request.url.path))
        if request.url.path == "/index.m3u8":
            if request.method == "HEAD":
                return httpx.Response(200, headers={
                    "Content-Type": "application/vnd.apple.mpegurl"})
            return httpx.Response(200, content=master)
        if request.url.path == "/high/index.m3u8":
            return httpx.Response(200, content=media)
        if request.url.path == "/high/seg.ts":
            return httpx.Response(206, headers={"Content-Type": "video/mp2t"},
                                  content=b"\x47" * 1024)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/index.m3u8", {}, 2.0,
                                     metadata=False)
    assert result["ok"] is True
    assert result["meta"]["resolution"] == "1920x1080"
    assert result["meta"]["duration"] == "10:00"
    assert ("GET", "/high/index.m3u8") in requested
    # Stremio 路径不探测首片：慢 CDN（如 4K影视）的首片经常超过检查超时，
    # 探测会把正常片源误判为坏链，播放器自己会取片并重试。
    assert ("GET", "/high/seg.ts") not in requested


@pytest.mark.asyncio
async def test_check_link_master_playlist_uses_best_variant(monkeypatch):
    """master 列表没有 EXTINF，需递归进最高码率变体才能拿到时长/大小。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    master = (b"#EXTM3U\n"
              b"#EXT-X-STREAM-INF:BANDWIDTH=1000000\nhigh/index.m3u8\n")
    media = b"#EXTM3U\n#EXTINF:600,\nseg.ts\n#EXT-X-ENDLIST\n"

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/index.m3u8":
            return httpx.Response(200, content=master)
        if path == "/high/index.m3u8":
            return httpx.Response(200, content=media)
        if path == "/high/seg.ts":
            if request.method == "GET":
                return httpx.Response(206, headers={"Content-Type": "video/mp2t"},
                                      content=b"\x47" * 1024)
            return httpx.Response(200, headers={"Content-Length": "524288"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/index.m3u8", {}, 2.0)
    assert result["ok"] is True
    assert result["meta"] == {"duration": "10:00", "size": "约 512.0KB"}


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata,expect_ok", [(False, True), (True, False)])
async def test_check_link_first_segment_policy_by_metadata(monkeypatch, metadata,
                                                           expect_ok):
    """首个分片 502：普通 API 判死；Stremio 只读播放列表，交由播放器重试。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    master = (b"#EXTM3U\n"
              b"#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1920x1080\n"
              b"2000kb/hls/index.m3u8\n")
    media = (b"#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:4\n"
             b"#EXTINF:2.085,\n6Qta7pRJ.ts\n#EXT-X-ENDLIST\n")

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/20241011/QFGRoztl/index.m3u8":
            if request.method == "HEAD":
                return httpx.Response(200, headers={
                    "Content-Type": "application/vnd.apple.mpegurl"})
            return httpx.Response(200, content=master)
        if path == "/20241011/QFGRoztl/2000kb/hls/index.m3u8":
            return httpx.Response(200, content=media)
        if path.endswith("/6Qta7pRJ.ts"):
            return httpx.Response(502, headers={"Content-Type": "text/html"},
                                  content=b"<html><body>502 Bad Gateway</body></html>")
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/20241011/QFGRoztl/index.m3u8",
                                     {}, 2.0, metadata=metadata)
    assert result["ok"] is expect_ok
    if expect_ok:
        assert result["error"] is None
    else:
        assert "首个分片" in result["error"]


@pytest.mark.asyncio
async def test_check_link_rejects_html_first_segment(monkeypatch):
    """首个分片返回 HTML 错误页时，即使状态码 200 也不能算可播。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    playlist = b"#EXTM3U\n#EXTINF:6,\nseg.ts\n#EXT-X-ENDLIST\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v.m3u8":
            if request.method == "HEAD":
                return httpx.Response(200, headers={
                    "Content-Type": "application/vnd.apple.mpegurl"})
            return httpx.Response(200, content=playlist)
        return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"},
                              content=b"<html><body>not found</body></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/v.m3u8", {}, 2.0)
    assert result["ok"] is False
    assert "网页" in result["error"]


@pytest.mark.asyncio
async def test_check_link_segment_falls_back_without_range(monkeypatch):
    """个别 CDN 不支持 Range（416），改用普通 GET 仍能完成首分片校验。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    playlist = b"#EXTM3U\n#EXTINF:6,\nseg.ts\n#EXT-X-ENDLIST\n"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v.m3u8":
            if request.method == "HEAD":
                return httpx.Response(200, headers={
                    "Content-Type": "application/vnd.apple.mpegurl"})
            return httpx.Response(200, content=playlist)
        if request.headers.get("range"):
            return httpx.Response(416)
        return httpx.Response(200, headers={"Content-Type": "video/mp2t"},
                              content=b"\x47" * 1024)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/v.m3u8", {}, 2.0)
    assert result["ok"] is True


def test_sort_links_by_match_then_size_then_duration():
    links = [
        {"title": "乱世佳人", "meta": {"size": "9.0GB", "duration": "3:00:00"}},
        {"title": "奥德赛", "meta": {"size": "500.0MB", "duration": "2:00:00"}},
        {"title": "奥德赛", "meta": {"size": "2.0GB", "duration": "1:00:00"}},
        {"title": "奥德赛",
         "check": {"meta": {"size": "3.0GB", "duration": "3:00:00"}}},
    ]
    ordered = sort_links(links, ["奥德赛"])
    assert [link["title"] for link in ordered[-1:]] == ["乱世佳人"]  # 匹配度最差垫底
    assert [dc.parse_size((link.get("meta") or {}).get("size")
                          or (link.get("check") or {}).get("meta", {}).get("size"))
            for link in ordered[:3]] == [3 * 1024 ** 3, 2 * 1024 ** 3,
                                          500 * 1024 ** 2]


def test_sort_links_prefers_checked_and_higher_quality():
    links = [
        {"title": "奥德赛", "play_title": "720p",
         "url": "https://media.test/a.m3u8",
         "meta": {"size": "9.0GB"},
         "check": {"ok": True, "meta": {"format": "M3U8"}}},
        {"title": "奥德赛", "play_title": "1080p",
         "url": "https://media.test/b.m3u8",
         "meta": {"size": "2.0GB"},
         "check": {"ok": True, "meta": {"format": "M3U8"}}},
        {"title": "奥德赛", "play_title": "4K",
         "url": "https://media.test/c.m3u8",
         "meta": {"size": "1.0GB"},
         "check": {"ok": True, "meta": {"format": "M3U8"}}},
        {"title": "奥德赛", "play_title": "1080p",
         "url": "https://media.test/d.m3u8",
         "meta": {"size": "5.0GB"},
         "check": {"ok": False}},
    ]
    ordered = sort_links(links, ["奥德赛"])
    assert [link["url"] for link in ordered] == [
        "https://media.test/c.m3u8",   # 4K
        "https://media.test/b.m3u8",   # 1080p
        "https://media.test/a.m3u8",   # 720p
        "https://media.test/d.m3u8",   # 检查失败垫底
    ]


def test_sort_links_prefers_known_resolution_on_equal_quality():
    links = [
        {"title": "奥德赛", "play_title": "蓝光", "source": "源A",
         "url": "https://media.test/unknown.m3u8",
         "check": {"ok": True, "meta": {}}},
        {"title": "奥德赛", "play_title": "蓝光", "source": "源B",
         "url": "https://media.test/known.m3u8",
         "check": {"ok": True, "meta": {"resolution": "1920x1080"}}},
    ]
    ordered = sort_links(links, ["奥德赛"], source_order=["源A", "源B"])
    assert [link["url"] for link in ordered] == [
        "https://media.test/known.m3u8",
        "https://media.test/unknown.m3u8",
    ]


def test_sort_links_prefers_config_source_order_on_equal_quality():
    links = [
        {"title": "奥德赛", "source": "源B", "url": "https://media.test/b.m3u8"},
        {"title": "奥德赛", "source": "源A", "url": "https://media.test/a.m3u8"},
    ]
    ordered = sort_links(links, ["奥德赛"], source_order=["源A", "源B"])
    assert [link["source"] for link in ordered] == ["源A", "源B"]


def test_quality_from_resolution_maps_master_resolution():
    assert dc.quality_from_resolution("3840x2160") == 5
    assert dc.quality_from_resolution("1920X1080") == 4
    assert dc.quality_from_resolution("1920x800") == 4    # 1080p 宽银幕
    assert dc.quality_from_resolution("1440x1080") == 4   # 1080p 4:3
    assert dc.quality_from_resolution("1280x720") == 3
    assert dc.quality_from_resolution("1080x608") == 2    # 约 480p，不是 1080p
    assert dc.quality_from_resolution("854x480") == 2
    assert dc.quality_from_resolution("426x240") == 1
    assert dc.quality_from_resolution("") is None
    assert dc.quality_from_resolution(None) is None


def test_sort_links_actual_resolution_overrides_text_quality():
    links = [
        {"title": "奥德赛", "play_title": "4K 蓝光",
         "url": "https://media.test/down.m3u8",
         "check": {"ok": True, "meta": {"resolution": "854x480"}}},
        {"title": "奥德赛", "play_title": "720p",
         "url": "https://media.test/up.m3u8",
         "check": {"ok": True, "meta": {"resolution": "3840x2160"}}},
        {"title": "奥德赛", "play_title": "枪版",
         "url": "https://media.test/cam.m3u8",
         "check": {"ok": True, "meta": {"resolution": "1920x1080"}}},
    ]
    ordered = sort_links(links, ["奥德赛"])
    assert [link["url"] for link in ordered] == [
        "https://media.test/up.m3u8",     # 文字 720p，但实际 4K
        "https://media.test/down.m3u8",   # 文字 4K，但实际 480p
        "https://media.test/cam.m3u8",    # 枪版无论分辨率多高都垫底
    ]


def test_quality_score_ranks_resolution_and_penalizes_cam():
    assert dc.quality_score("复仇者联盟", "2160p") == 5
    assert dc.quality_score("复仇者联盟", "1080p") == 4
    assert dc.quality_score("复仇者联盟", "蓝光") == 4
    assert dc.quality_score("复仇者联盟", "720p") == 3
    assert dc.quality_score("复仇者联盟", "高清") == 3
    assert dc.quality_score("复仇者联盟", "枪版") == -1
    assert dc.quality_score("复仇者联盟", "TC抢先版") == -1
    assert dc.quality_score("复仇者联盟", "") == 0


def test_is_extra_feature_filters_trailers_and_extras():
    assert dc.is_extra_feature("预告片")
    assert dc.is_extra_feature("花絮")
    assert dc.is_extra_feature("片花")
    assert dc.is_extra_feature("制作特辑")
    assert not dc.is_extra_feature("正片")
    assert not dc.is_extra_feature("HD中字")
    assert not dc.is_extra_feature("第01集")


def test_is_playable_url_rejects_webpages_but_allows_proxy_paths():
    assert dc.is_playable_url("https://media.test/a.m3u8")
    assert dc.is_playable_url("https://media.test/play/123")     # 无后缀
    assert dc.is_playable_url("https://media.test/pan1.php?token=x.m3u8")
    assert not dc.is_playable_url("https://media.test/play/123.html")
    assert not dc.is_playable_url("https://media.test/a.HTM")
    assert not dc.is_playable_url("magnet:?xt=urn:btih:abc")


@pytest.mark.asyncio
async def test_check_link_rejects_html_pages(monkeypatch):
    """HEAD 200 但 Content-Type 是网页：不能当成可播放直链。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/play/123", {}, 2.0)
    assert result["ok"] is False
    assert "网页" in result["error"]


@pytest.mark.asyncio
async def test_check_link_rejects_fake_m3u8_html_body(monkeypatch):
    """后缀像 m3u8、HEAD 也返回 mpegurl，但正文是 HTML → 判为坏链。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200,
                                  headers={"Content-Type": "application/vnd.apple.mpegurl"})
        return httpx.Response(200, headers={"Content-Type": "text/html"},
                              content=b"<html><body>error</body></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/v.m3u8", {}, 2.0)
    assert result["ok"] is False
    assert "HLS" in result["error"]


@pytest.mark.asyncio
async def test_check_link_follows_redirect_and_rejects_webpage(monkeypatch):
    """302 落地页（如 APP 引导页）不能因为 3xx 就被当成可播放。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://app.test/landing"})
        return httpx.Response(200, headers={"Content-Type": "text/html"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/start", {}, 2.0)
    assert result["ok"] is False
    assert "网页" in result["error"]


@pytest.mark.asyncio
async def test_check_link_follows_redirect_to_playlist(monkeypatch):
    urls = []

    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        if request.url.path == "/start":
            return httpx.Response(301, headers={"Location": "/v.m3u8"})
        if request.method == "HEAD":
            return httpx.Response(200,
                                  headers={"Content-Type": "application/vnd.apple.mpegurl"})
        return httpx.Response(200,
                              headers={"Content-Type": "application/vnd.apple.mpegurl"},
                              content=b"#EXTM3U\n#EXTINF:1,\nseg.ts\n#EXT-X-ENDLIST\n")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/start", {}, 2.0)
    assert result["ok"] is True
    assert result["meta"].get("format") == "M3U8"
    assert any(url.endswith("/v.m3u8") for url in urls)


@pytest.mark.asyncio
async def test_check_link_rejects_redirect_to_private_host(monkeypatch):
    async def public(url):
        return "127.0.0.1" not in url

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1/admin"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/start", {}, 2.0)
    assert result["ok"] is False
    assert "重定向" in result["error"]


@pytest.mark.asyncio
async def test_check_link_accepts_extensionless_video(monkeypatch):
    """无后缀 CDN 地址只要 Content-Type 是视频就应通过。"""
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(206, headers={"Content-Type": "video/mp4"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/v/abc123", {}, 2.0,
                                     metadata=False)
    assert result["ok"] is True
    assert result["meta"].get("format") == "MP4"


def test_finalize_deduplicates_identical_urls():
    result = {
        "links": [
            {"title": "余罪", "url": "https://media.test/a.m3u8",
             "meta": {"quality": "1080p"}},
            {"title": "余罪", "url": "https://media.test/a.m3u8",
             "meta": {"quality": "720p"}},
            {"title": "余罪", "url": "https://media.test/b.m3u8"},
        ]
    }
    out = PlayUrlService._finalize(result, only_ok=False, keyword="余罪")
    assert [link["url"] for link in out["links"]] == [
        "https://media.test/a.m3u8", "https://media.test/b.m3u8"]


@pytest.mark.asyncio
async def test_check_link_strips_emby_api_key_on_403(monkeypatch):
    async def public(url):
        return True

    monkeypatch.setattr(dc, "_is_public_http_url", public)
    urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(403 if "api_key" in request.url.params else 206)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                 follow_redirects=False) as check_client:
        result = await dc.check_link(check_client,
                                     "https://media.test/v.m3u8?api_key=abc",
                                     {"X-Emby-Token": "token"}, 2.0)
    assert result["ok"] is True
    assert result["status"] == 206
    assert any("api_key" not in url for url in urls)


# ---------- Stremio 兜底 ----------

class _FakePlayUrlService:
    last_kwargs = None

    def __init__(self, links):
        self.links = links

    async def search_many(self, keywords, **kwargs):
        type(self).last_kwargs = kwargs
        return {"keyword": keywords[0], "links": self.links,
                "sources": ["源A"], "errors": [], "checked_sources": 0}


@pytest.mark.asyncio
async def test_stremio_fallback_filters_episode(service_env, monkeypatch):
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 2}))
    links = [
        {"source": "源A", "title": "庆余年 第1集", "play_title": "第1集",
         "play_from": "线路1", "url": "https://media.test/1.mp4",
         "headers": {"Referer": "https://drpys.test"}, "check": None},
        {"source": "源A", "title": "庆余年 第2集", "play_title": "第2集",
         "url": "https://media.test/2.mp4", "headers": {}, "check": None},
    ]
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService(links))
    meta = VideoMeta({"imdb_id": "tt0000001", "name": "庆余年",
                      "name_zh": "庆余年", "name_en": "Joy of Life",
                      "type": "series"})
    svc = ss.StreamService(db_path=service_env)
    streams = await svc._drpys_streams(meta, "series", 1, 1)
    assert len(streams) == 1
    assert streams[0]["url"] == "https://media.test/1.mp4"
    assert streams[0]["behaviorHints"]["proxyHeaders"]["request"] == {
        "Referer": "https://drpys.test"}


@pytest.mark.asyncio
async def test_stremio_fallback_drops_failed_checks(service_env, monkeypatch):
    """开启可达性检查后，HTTP 530 的链接不得返回给 Stremio（同源另一条通过也不行）。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 3,
        "DRPYS_CHECK": True}))
    links = [
        {"source": "源A", "title": "奥德赛 第1集", "play_title": "第1集",
         "url": "https://media.test/ok.mp4", "headers": {},
         "check": {"ok": True, "status": 206, "error": None, "ms": 10}},
        {"source": "源A", "title": "奥德赛 第2集", "play_title": "第2集",
         "url": "https://media.test/530.mp4", "headers": {},
         "check": {"ok": False, "status": 530, "error": "HTTP 530", "ms": 10}},
    ]
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService(links))
    meta = VideoMeta({"name": "奥德赛", "name_zh": "奥德赛", "type": "movie"})
    streams = await ss.StreamService(db_path=service_env)._drpys_streams(
        meta, "movie", None, None)
    assert [s["url"] for s in streams] == ["https://media.test/ok.mp4"]


@pytest.mark.asyncio
async def test_stremio_fallback_shows_movie_name_and_metadata(service_env, monkeypatch):
    """流的标题/描述要显示实际匹配片名与 TMDB 期望片名，并展示可用元数据。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 3,
        "DRPYS_CHECK": True}))
    links = [{
        "source": "源A", "title": "奥德赛 2024", "play_title": "第1集",
        "play_from": "线路1", "url": "https://media.test/1.mp4", "headers": {},
        "meta": {"quality": "1080P", "year": "2024"},
        "check": {"ok": True, "status": 206,
                  "meta": {"duration": "2:02:00", "size": "5.0GB"}},
    }]
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService(links))
    meta = VideoMeta({"name": "奥德赛", "name_zh": "奥德赛", "type": "movie"})
    stream = (await ss.StreamService(db_path=service_env)._drpys_streams(
        meta, "movie", None, None))[0]
    text = stream["title"]
    assert text.splitlines()[0] == "奥德赛 2024 · 第1集"
    assert "影片：奥德赛 2024" in text
    assert "TMDB：奥德赛" in text
    assert "分集：第1集" in text
    assert "线路：线路1" in text
    assert "可达性" not in text  # 检查状态只用于过滤，不向用户展示
    assert "时长：2:02:00" in text and "大小：5.0GB" in text
    assert "清晰度/备注：1080P" in text and "年份：2024" in text
    # Stremio core 中 title 是 description 的 alias，绝不能同时下发
    assert "description" not in stream


@pytest.mark.asyncio
async def test_stream_rejects_wrong_show_even_if_cached_and_checked(
        service_env, monkeypatch):
    """Stremio 最后一道防线：缓存里是衍生剧也不能把它交给播放器。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 3,
        "DRPYS_CHECK": True}))
    links = [{
        "source": "毒舌影视", "title": "怪奇物语：1985故事集",
        "play_title": "第1集", "url": "https://media.test/1.mp4", "headers": {},
        "check": {"ok": True, "status": 200, "meta": {}},
    }]
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService(links))
    meta = VideoMeta({"name": "怪奇物语", "name_zh": "怪奇物语",
                      "name_en": "Stranger Things", "type": "series"})
    streams = await ss.StreamService(db_path=service_env)._drpys_streams(
        meta, "series", 1, 1)
    assert streams == []


def test_format_label_is_human_readable():
    assert dc.format_label("application/vnd.apple.mpegurl") == "M3U8"
    assert dc.format_label("video/mp4; codecs=avc1") == "MP4"
    assert dc.format_label("application/octet-stream") == ""


@pytest.mark.asyncio
async def test_stremio_fallback_maps_legacy_mime_in_check_meta(
        service_env, monkeypatch):
    """旧缓存的 content_type 仍需映射成用户能懂的格式名。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 3,
        "DRPYS_CHECK": True}))
    links = [{
        "source": "源A", "title": "奥德赛", "url": "https://media.test/1.m3u8",
        "headers": {}, "check": {"ok": True, "status": 200,
                                 "meta": {"content_type": "application/vnd.apple.mpegurl"}},
    }]
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService(links))
    meta = VideoMeta({"name": "奥德赛", "type": "movie"})
    desc = (await ss.StreamService(db_path=service_env)._drpys_streams(
        meta, "movie", None, None))[0]["title"]
    assert "格式：M3U8" in desc
    assert "application/vnd.apple.mpegurl" not in desc


def test_drpys_meta_line_ignores_unusable_values():
    assert ss._drpys_meta_line({
        "meta": {"quality": "4K"},
        "check": {"meta": {"size": "1.2GB", "duration": "", "year": None}},
    }) == "元数据：清晰度/备注：4K · 大小：1.2GB"
    assert ss._drpys_meta_line({"meta": {}, "check": None}) == ""


@pytest.mark.asyncio
async def test_stremio_fallback_off_without_password(service_env, monkeypatch):
    monkeypatch.setattr(settings, "_cache", {
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True, "DRPYS_API_PWD": ""})
    meta = VideoMeta({"name": "庆余年", "type": "series"})
    assert await ss.StreamService(db_path=service_env)._drpys_streams(
        meta, "series", 1, 1) == []


def _stremio_user(path, monkeypatch):
    """建一个 Pro 用户，并把路由 service 指向测试库。"""
    from app.auth import hash_password, new_stream_token

    user = db.create_user(path, "nocookie@test.io", hash_password("password123"),
                          "user", "pro", new_stream_token())
    monkeypatch.setattr(config, "BASE_URL", "http://app.test")
    monkeypatch.setattr(sr, "service", ss.StreamService(db_path=path))
    return user


@pytest.mark.asyncio
async def test_get_streams_returns_drpys(service_env, monkeypatch):
    """纯在线模式：get_streams 只查 drpys，不涉及任何网盘逻辑。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 2}))

    async def fake_fetch_meta(*args, **kwargs):
        return VideoMeta({"imdb_id": "tt0000001", "name": "庆余年",
                          "name_zh": "庆余年", "type": "movie"})

    monkeypatch.setattr(ss, "fetch_meta", fake_fetch_meta)
    links = [{"source": "源A", "title": "庆余年", "url": "https://media.test/1.mp4",
              "headers": {}, "check": None}]
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService(links))

    svc = ss.StreamService(db_path=service_env)
    streams, reason = await svc.get_streams("movie", "tt0000001")
    assert [s["url"] for s in streams] == ["https://media.test/1.mp4"]
    assert "在线直链" in reason
    assert _FakePlayUrlService.last_kwargs["playable_only"] is True


@pytest.mark.asyncio
async def test_get_streams_skips_meta_when_drpys_off(service_env, monkeypatch):
    """drpys 不可用时，连 TMDB 也不请求（零外部请求）。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True, "DRPYS_API_PWD": ""}))

    async def fail_meta(*args, **kwargs):
        raise AssertionError("drpys 关闭时不应请求 TMDB")

    monkeypatch.setattr(ss, "fetch_meta", fail_meta)
    svc = ss.StreamService(db_path=service_env)
    streams, reason = await svc.get_streams("movie", "tt0000001")
    assert streams == []
    assert "未配置" in reason


def test_stremio_route_returns_drpys(service_env, monkeypatch):
    """Stremio 端点：直接返回 drpys 直链，不附加任何网盘引导流。"""
    user = _stremio_user(service_env, monkeypatch)
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret"}))

    async def fake_fetch_meta(*args, **kwargs):
        return VideoMeta({"imdb_id": "tt0000001", "name": "庆余年",
                          "name_zh": "庆余年", "type": "movie"})

    monkeypatch.setattr(ss, "fetch_meta", fake_fetch_meta)
    links = [{"source": "源A", "title": "庆余年", "url": "https://media.test/1.mp4",
              "headers": {}, "check": None}]
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService(links))

    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0000001.json")
    streams = r.json()["streams"]
    assert [s["url"] for s in streams] == ["https://media.test/1.mp4"]
    assert "在线直链" in unquote(r.headers["X-Addon-Status"])


def test_stremio_route_drpys_empty_reports_status(service_env, monkeypatch):
    """drpys 已开启但没找到可播放直链：返回空列表与准确状态。"""
    user = _stremio_user(service_env, monkeypatch)
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret"}))

    async def fake_fetch_meta(*args, **kwargs):
        return VideoMeta({"imdb_id": "tt0000001", "name": "庆余年",
                          "name_zh": "庆余年", "type": "movie"})

    monkeypatch.setattr(ss, "fetch_meta", fake_fetch_meta)
    monkeypatch.setattr(ss, "PlayUrlService", lambda db_path: _FakePlayUrlService([]))
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0000001.json")
    status = unquote(r.headers["X-Addon-Status"])
    assert "未找到" in status
    assert r.json()["streams"] == []


def test_stremio_route_without_drpys_returns_empty(service_env, monkeypatch):
    """drpys 关闭：返回空列表，不触发 TMDB，也不伪造引导流。"""
    user = _stremio_user(service_env, monkeypatch)
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True, "DRPYS_API_PWD": ""}))

    async def fail_meta(*args, **kwargs):
        raise AssertionError("drpys 关闭时不应请求 TMDB")

    monkeypatch.setattr(ss, "fetch_meta", fail_meta)
    r = client.get(f"/s/{user['stream_token']}/stream/movie/tt0000001.json")
    assert r.json()["streams"] == []


class _SlowPlayUrlService:
    """模拟仍在后台取链的服务：先把已验证链接写进 progress，再迟迟不返回。"""

    def __init__(self, links):
        self.links = links

    async def search_many(self, keywords, **kwargs):
        progress = kwargs.get("progress")
        if progress is not None:
            progress.extend(self.links)
        await asyncio.sleep(0.2)
        return {"keyword": keywords[0] if keywords else "", "links": self.links,
                "sources": ["源A"], "errors": [], "checked_sources": len(self.links)}


@pytest.mark.asyncio
async def test_stremio_fallback_returns_partial_before_deadline(
        service_env, monkeypatch):
    """取链超过 Stremio 超时窗口时，先返回已确认可播的部分直链而不是空列表。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 3, "DRPYS_CHECK": True}))
    monkeypatch.setattr(ss, "DRPYS_STREAM_DEADLINE", 0.05)
    links = [{"source": "源A", "title": "奥德赛",
              "url": "https://media.test/1.mp4", "headers": {},
              "check": {"ok": True, "status": 206, "error": None, "ms": 1}}]
    monkeypatch.setattr(ss, "PlayUrlService",
                        lambda db_path: _SlowPlayUrlService(links))
    ss._drpys_inflight.clear()
    meta = VideoMeta({"imdb_id": "tt9999999", "name": "奥德赛",
                      "title": "奥德赛", "name_zh": "奥德赛", "type": "movie"})
    started = time.monotonic()
    streams = await ss.StreamService(db_path=service_env)._drpys_streams(
        meta, "movie", None, None)
    assert time.monotonic() - started < 0.2
    assert [s["url"] for s in streams] == ["https://media.test/1.mp4"]
    await asyncio.sleep(0.3)   # 让后台共享任务收尾，避免事件循环告警


@pytest.mark.asyncio
async def test_get_streams_with_progress_reports_searching(
        service_env, monkeypatch):
    """超时后先返回部分直链时，get_streams_with_progress 必须标记仍在搜索，
    供 Stremio 路由置顶“正在搜索中，请稍后刷新”提示。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 3, "DRPYS_CHECK": True}))
    monkeypatch.setattr(ss, "DRPYS_STREAM_DEADLINE", 0.05)
    links = [{"source": "源A", "title": "奥德赛",
              "url": "https://media.test/1.mp4", "headers": {},
              "check": {"ok": True, "status": 206, "error": None, "ms": 1}}]
    monkeypatch.setattr(ss, "PlayUrlService",
                        lambda db_path: _SlowPlayUrlService(links))
    ss._drpys_inflight.clear()

    async def fake_fetch_meta(*args, **kwargs):
        return VideoMeta({"imdb_id": "tt9999999", "name": "奥德赛",
                          "title": "奥德赛", "name_zh": "奥德赛",
                          "type": "movie"})

    monkeypatch.setattr(ss, "fetch_meta", fake_fetch_meta)
    svc = ss.StreamService(db_path=service_env)
    streams, status, searching = await svc.get_streams_with_progress(
        "movie", "tt9999999")
    assert searching is True
    assert "仍在搜索" in status
    assert [s["url"] for s in streams] == ["https://media.test/1.mp4"]
    await asyncio.sleep(0.3)


@pytest.mark.asyncio
async def test_get_streams_with_progress_complete_not_searching(
        service_env, monkeypatch):
    """任务在截止线内完成时不应标记仍在搜索（避免误导用户反复刷新）。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 2, "DRPYS_CHECK": False}))
    links = [{"source": "源A", "title": "奥德赛",
              "url": "https://media.test/1.mp4", "headers": {}, "check": None}]
    monkeypatch.setattr(ss, "PlayUrlService",
                        lambda db_path: _FakePlayUrlService(links))
    ss._drpys_inflight.clear()

    async def fake_fetch_meta(*args, **kwargs):
        return VideoMeta({"imdb_id": "tt9999999", "name": "奥德赛",
                          "title": "奥德赛", "name_zh": "奥德赛",
                          "type": "movie"})

    monkeypatch.setattr(ss, "fetch_meta", fake_fetch_meta)
    svc = ss.StreamService(db_path=service_env)
    streams, status, searching = await svc.get_streams_with_progress(
        "movie", "tt9999999")
    assert searching is False
    assert "在线直链" in status
    assert [s["url"] for s in streams] == ["https://media.test/1.mp4"]


@pytest.mark.asyncio
async def test_empty_result_cached_with_short_ttl(service_env, monkeypatch):
    """空结果也做短期缓存，避免英文名兜底每次重跑完整取链。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_CACHE_TTL": 3600}))
    saved: list = []
    monkeypatch.setattr(db, "set_cache",
                        lambda path, key, value, ttl: saved.append((key, ttl, value)))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [{
                "name": "源A", "api": "http://drpys.test/api/a",
                "searchable": True}]})
        return httpx.Response(200, json={"list": []})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("不存在的片", use_cache=True)
    assert result["links"] == []
    assert saved and saved[0][2]["links"] == []
    assert saved[0][1] == 900


@pytest.mark.asyncio
async def test_transient_empty_result_cached_only_briefly(service_env, monkeypatch):
    """源返回了条目却没能产出直链（上游结果波动/同名衍生剧）时，空结果只短缓存，
    避免一次坏结果把该影片锁死十几分钟（pansou 同一关键词的结果会随渠道波动）。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_CACHE_TTL": 3600}))
    saved: list = []
    monkeypatch.setattr(db, "set_cache",
                        lambda path, key, value, ttl: saved.append((key, ttl, value)))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/config":
            return httpx.Response(200, json={"sites": [{
                "name": "源A", "api": "http://drpys.test/api/a",
                "searchable": True}]})
        # 有条目，但片名与关键词不符 → 全被过滤，产出 0 条直链
        return httpx.Response(200, json={"list": [
            {"vod_id": "v1", "vod_name": "毫不相干的另一部剧"}]})

    def factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)

    svc = PlayUrlService(service_env, client_factory=factory)
    result = await svc.search("不存在的片", use_cache=True)
    assert result["links"] == []
    assert saved and saved[0][2]["links"] == []
    assert saved[0][1] == 120


@pytest.mark.asyncio
async def test_stremio_payload_avoids_serde_duplicate_fields(service_env, monkeypatch):
    """Stremio core 用 serde 反序列化：Stream.description alias=title、
    Video.title alias=name。同一对象同时返回两字段会 duplicate field，
    导致整条流 / 整份分集列表解析失败（客户端显示“未找到流媒体”）。"""
    monkeypatch.setattr(settings, "_cache", dict(settings._cache, **{
        "DRPYS_ENABLED": True, "DRPYS_IN_STREMIO": True,
        "DRPYS_API_PWD": "secret", "DRPYS_STREAM_LINKS": 2}))
    links = [{"source": "源A", "title": "庆余年 第1集", "play_title": "第1集",
              "url": "https://media.test/1.mp4", "headers": {}, "check": None}]
    monkeypatch.setattr(ss, "PlayUrlService",
                        lambda db_path: _FakePlayUrlService(links))
    user = _stremio_user(service_env, monkeypatch)

    async def fake_fetch_meta(*args, **kwargs):
        return VideoMeta({"imdb_id": "tt0000001", "name": "庆余年",
                          "name_zh": "庆余年", "type": "series"})

    monkeypatch.setattr(ss, "fetch_meta", fake_fetch_meta)
    r = client.get(f"/s/{user['stream_token']}/stream/series/tt0000001:1:1.json")
    streams = r.json()["streams"]
    assert streams
    for stream in streams:
        assert not ("title" in stream and "description" in stream), stream

    # meta.videos：只发 title，不能同时发 name
    from app.meta.stremio import _video
    video = _video("tt0000001", {"season": 1, "episode": 2, "name": "第2集"})
    assert "name" not in video and video["title"] == "第2集"

    # 响应层兜底：外部/未来来源同时带上两字段时也要剔除 description
    import json
    resp = sr._stream_response([{"title": "标题", "description": "描述"},
                                {"description": "仅描述"}], "ok")
    got = json.loads(resp.body)["streams"]
    assert got == [{"title": "标题"}, {"description": "仅描述"}]
