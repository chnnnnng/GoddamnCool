"""TMDB 元数据源：CheckTMDB IP 直连 + SQLite 缓存。

原 app/tmdb.py 里的顶层函数全部迁入 TMDBMetaProvider 作为实例方法；
VideoMeta 统一在 meta/base.py 定义。"""
from __future__ import annotations

import asyncio
import datetime
import ipaddress
import logging
import time

import httpx

from .. import config, db, settings
from .base import MetaProvider, VideoMeta

log = logging.getLogger(__name__)

_LANG_ZH, _LANG_EN = "zh-CN", "en-US"
_HOST_REFRESH = 86400.0
# 最近一次可用的 CheckTMDB IP 持久化到 kv_cache，重启后直接复用，
# 避免每次冷启动都先踩一遍慢速/污染的域名。
_HOST_CACHE_KEY = "gdc:tmdb:host"
# 国内直连 TMDB 抖动大：连接阶段短超时，尽快回退到 CheckTMDB IP；
# 读取阶段给足时间，避免正常但较慢的响应被误杀。
_TIMEOUT = httpx.Timeout(connect=3.0, read=10.0, write=10.0, pool=6.0)
# catalog 富化（TMDB ID -> IMDb ID）并发度与单项限时：冷启动时若按低并发
# 串行补 ID，总耗时可能超过 Stremio 的请求超时，表现为“搜索 0 条”。
_ENRICH_CONCURRENCY = 20
_ENRICH_TIMEOUT = 6.0
# tmdb_cache 中 meta 数据的结构版本；缺失/过旧时视为 miss 重新拉取，
# 这样新增 genres/runtime/分集缩略图等字段后旧缓存会自动刷新。
META_VERSION = 2


class TMDBMetaProvider(MetaProvider):
    """TMDB 元数据源。境内直连受 DNS 污染影响，失败时自动用 CheckTMDB 提供的 IP。"""

    def __init__(self):
        self._host = ""       # 当前 TMDB 访问主机（域名或 IP），进程内缓存
        self._host_ts = 0.0
        self._genres: dict[str, dict[int, str]] = {}  # vtype -> {genre_id: name}

    @property
    def configured(self) -> bool:
        key = settings.get("TMDB_API_KEY") or ""
        return bool(key.strip())

    # ---------- 内部：可达性 ----------

    @staticmethod
    def _load_host() -> str:
        try:
            host = db.get_cache(config.DB_PATH, _HOST_CACHE_KEY)
            return host if isinstance(host, str) else ""
        except Exception:
            return ""

    @staticmethod
    def _save_host(host: str) -> None:
        try:
            db.set_cache(config.DB_PATH, _HOST_CACHE_KEY, host, _HOST_REFRESH)
        except Exception:
            log.debug("保存 TMDB 主机缓存失败", exc_info=True)

    async def _api_get(self, client: httpx.AsyncClient, path: str,
                       params: dict | None = None) -> httpx.Response:
        global _HOST_REFRESH  # noqa: F841  (keep style consistent)
        if time.time() - self._host_ts >= _HOST_REFRESH:
            self._host = self._load_host() or config.TMDB_API_HOST
            self._host_ts = time.time()
        try:
            return await self._get(client, self._host, path, params)
        except (httpx.ConnectError, httpx.ConnectTimeout):
            if self._host != config.TMDB_API_HOST:
                # IP 直连偶发瞬时超时（跨境线路抖动）时先重试同一 IP 一次，
                # 不要立刻判死换线；否则每次抖动都要重新拉一遍 CheckTMDB。
                try:
                    return await self._get(client, self._host, path, params)
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    pass
            ip = await self._fetch_ip(client)
            if ip and ip != self._host:
                log.info("TMDB 连接失败，改用 CheckTMDB IP 直连: %s", ip)
                self._host, self._host_ts = ip, time.time()
                self._save_host(ip)
            elif self._host != config.TMDB_API_HOST:
                # 之前固定的 IP 也失效了：退回域名重新探测，避免 24h 内一直用坏 IP
                log.warning("TMDB 固定 IP 失效，回退域名: %s", self._host)
                self._host, self._host_ts = config.TMDB_API_HOST, time.time()
                self._save_host("")
            else:
                raise
        last_err: Exception = RuntimeError("unreachable")
        for _ in range(2):
            try:
                return await self._get(client, self._host, path, params)
            except (httpx.ConnectError, httpx.ConnectTimeout) as err:
                last_err = err
        raise last_err

    async def _get(self, client, host, path, params):
        base = config.TMDB_BASE if host == config.TMDB_API_HOST else f"https://{host}/3"
        kwargs = {"params": params}
        if host != config.TMDB_API_HOST:
            kwargs.update(headers={"Host": config.TMDB_API_HOST},
                          extensions={"sni_hostname": config.TMDB_API_HOST})
        return await client.get(f"{base}{path}", **kwargs)

    async def _fetch_ip(self, client):
        try:
            r = await client.get(config.CHECKTMDB_HOSTS_URL)
            r.raise_for_status()
            # hosts 表里 api.tmdb.org 和 api.themoviedb.org 都有，
            # 两个域名都要匹配（默认 host=api.tmdb.org，回退时可能用 api.themoviedb.org）
            known_hosts = {"api.tmdb.org", "api.themoviedb.org", config.TMDB_API_HOST}
            for line in r.text.splitlines():
                parts = line.split()
                if len(parts) < 2 or not any(h in parts[1:] for h in known_hosts):
                    continue
                try:
                    ipaddress.ip_address(parts[0])
                except ValueError:
                    continue
                return parts[0]
            log.warning("CheckTMDB hosts 中没有 %s 条目", config.TMDB_API_HOST)
        except Exception:
            log.warning("CheckTMDB hosts 获取失败（%s 将不可达）", config.TMDB_API_HOST,
                        exc_info=True)
        return ""

    # ---------- 内部：TMDB 端点 ----------

    async def _find(self, client, imdb_id, language):
        r = await self._api_get(client, f"/find/{imdb_id}",
                                {"external_source": "imdb_id", "language": language})
        r.raise_for_status()
        return r.json()

    async def _tv_episodes(self, client, tmdb_id):
        """拉取全部分集。用 append_to_response=season/N 按 ≤20 季批量化，
        把 N 次季请求压成 ceil(N/20) 次，降低被 TMDB 限流的概率。"""
        r = await self._api_get(client, f"/tv/{tmdb_id}", {"language": _LANG_ZH})
        r.raise_for_status()
        seasons = [s["season_number"] for s in r.json().get("seasons", [])
                   if s.get("season_number")]  # season 0（特别篇）跳过
        if not seasons:
            return []
        batches = [seasons[i:i + 20] for i in range(0, len(seasons), 20)]
        sem = asyncio.Semaphore(5)

        def parse(sn, e):
            if not e.get("episode_number"):
                return None
            return {"season": sn, "episode": e["episode_number"],
                    "name": e.get("name") or "",
                    "released": e.get("air_date") or "",
                    "thumbnail": (f"https://image.tmdb.org/t/p/w300{e['still_path']}"
                                  if e.get("still_path") else ""),
                    "overview": e.get("overview") or "",
                    "rating": (f"{e['vote_average']:.1f}"
                               if e.get("vote_average") else ""),
                    "runtime": e.get("runtime") or 0}

        async def one(batch):
            append = ",".join(f"season/{sn}" for sn in batch)
            async with sem:
                rs = await self._api_get(client, f"/tv/{tmdb_id}",
                                         {"language": _LANG_ZH,
                                          "append_to_response": append})
                rs.raise_for_status()
                data = rs.json()
            out = []
            for sn in batch:
                season = data.get(f"season/{sn}") or {}
                for e in season.get("episodes", []):
                    parsed = parse(sn, e)
                    if parsed:
                        out.append(parsed)
            return out

        per_batch = await asyncio.gather(*(one(b) for b in batches))
        return [v for eps in per_batch for v in eps]

    async def _external_ids(self, client, vtype: str, tmdb_id) -> dict:
        """TMDB search/find 结果不带 imdb_id，需要补调 external_ids。

        失败时直接抛出：调用方必须区分“确实没有 IMDb”与“这次请求失败”，
        否则会把失败当成空映射缓存起来，导致该条目长期消失。
        """
        kind_path = "movie" if vtype == "movie" else "tv"
        r = await self._api_get(client, f"/{kind_path}/{tmdb_id}/external_ids")
        r.raise_for_status()
        return r.json()

    async def _detail(self, client, vtype: str, tmdb_id) -> dict:
        """详情（含 genres/runtime/videos/credits/external_ids），失败抛异常。"""
        kind = "movie" if vtype == "movie" else "tv"
        r = await self._api_get(client, f"/{kind}/{tmdb_id}", {
            "language": _LANG_ZH,
            "append_to_response": "credits,external_ids,videos"})
        r.raise_for_status()
        return r.json()

    async def _detail_best_effort(self, client, vtype: str, tmdb_id) -> dict | None:
        try:
            return await self._detail(client, vtype, tmdb_id)
        except Exception as e:
            log.info("TMDB 详情补充失败 %s/%s: %s", vtype, tmdb_id, e)
            return None

    @staticmethod
    def _rating(vote) -> str:
        try:
            v = float(vote)
        except (TypeError, ValueError):
            return ""
        return f"{v:.1f}" if v > 0 else ""

    def _detail_extras(self, detail: dict | None, vtype: str, entry: dict,
                       date: str) -> dict:
        """从详情里挑出 Stremio 展示字段；detail 为空时回退到 find/search 条目。"""
        if not detail:
            return {"description": entry.get("overview") or "",
                    "genres": [],
                    "imdbRating": self._rating(entry.get("vote_average")),
                    "runtime": "", "status": ""}
        runtime = detail.get("runtime")
        if vtype != "movie":
            run_times = detail.get("episode_run_time") or []
            runtime = run_times[0] if run_times else runtime
        return {
            "description": detail.get("overview") or entry.get("overview") or "",
            "genres": [g.get("name") for g in (detail.get("genres") or [])
                       if g.get("name")],
            "imdbRating": self._rating(detail.get("vote_average")),
            "runtime": str(runtime) if runtime else "",
            "status": detail.get("status") or "",
        }

    # ---------- Stremio catalog 数据源 ----------

    async def _genre_names(self, client, vtype: str) -> dict[int, str]:
        """TMDB 类型列表（进程内缓存）：genre_id -> 中文名。"""
        if self._genres.get(vtype):
            return self._genres[vtype]
        kind = "movie" if vtype == "movie" else "tv"
        try:
            r = await self._api_get(client, f"/genre/{kind}/list", {"language": _LANG_ZH})
            r.raise_for_status()
            self._genres[vtype] = {g["id"]: g["name"]
                                   for g in r.json().get("genres", []) if g.get("id")}
        except Exception as e:
            log.warning("TMDB 类型列表获取失败 %s: %s", vtype, e)
            self._genres[vtype] = {}
        return self._genres[vtype]

    async def _imdb_for(self, client, vtype: str, tmdb_id,
                        db_path: str) -> str | None:
        """解析 TMDB ID → IMDb ID。

        确实没有 IMDb 时缓存空串；请求失败时返回 None 且**不写缓存**，
        这样下一次搜索会重试，而不是把该条目长期丢弃。
        """
        cache_id = f"map:{vtype}:{tmdb_id}"
        cached = db.get_tmdb_meta(db_path, cache_id, vtype, ttl=config.TMDB_META_TTL)
        if cached is not None:
            return cached.get("imdb_id") or ""
        try:
            ext = await self._external_ids(client, vtype, tmdb_id)
        except Exception as e:
            log.warning("补调 external_ids 失败 %s/%s: %s", vtype, tmdb_id, e)
            return None
        imdb_id = (ext.get("imdb_id") or "").strip()
        db.save_tmdb_meta(db_path, cache_id, vtype, {"imdb_id": imdb_id})
        return imdb_id

    async def _items_to_metas(self, client, vtype: str, items: list[dict],
                              db_path: str) -> list[VideoMeta]:
        """把 TMDB 列表结果转成 VideoMeta；补 IMDb ID，丢弃无 IMDb 的条目。"""
        genre_map = await self._genre_names(client, vtype)
        sem = asyncio.Semaphore(_ENRICH_CONCURRENCY)

        async def one(item: dict) -> VideoMeta | None:
            tmdb_id = item.get("id")
            if not tmdb_id:
                return None
            async with sem:
                try:
                    imdb_id = await asyncio.wait_for(
                        self._imdb_for(client, vtype, tmdb_id, db_path),
                        timeout=_ENRICH_TIMEOUT)
                except asyncio.TimeoutError:
                    log.warning("补充 IMDb ID 超时 %s/%s", vtype, tmdb_id)
                    return None
            if not imdb_id:
                return None
            date = item.get("release_date") or item.get("first_air_date") or ""
            names = [genre_map[g] for g in (item.get("genre_ids") or [])
                     if g in genre_map]
            return VideoMeta({
                "imdb_id": imdb_id, "type": vtype,
                "name": item.get("title") or item.get("name") or "",
                "name_zh": item.get("title") or item.get("name") or "",
                "releaseInfo": date[:4],
                "description": item.get("overview") or "",
                "imdbRating": self._rating(item.get("vote_average")),
                "genres": names,
                "poster_path": item.get("poster_path"),
                "backdrop_path": item.get("backdrop_path"),
            }, source_id=str(tmdb_id), source_kind="tmdb")

        results = await asyncio.gather(*(one(i) for i in items))
        return [m for m in results if m is not None]

    async def trending(self, vtype: str, *, language: str = _LANG_ZH, page: int = 1,
                       db_path: str | None = None, transport=None) -> list[VideoMeta]:
        key = settings.get("TMDB_API_KEY")
        if not key:
            return []
        path = db_path or config.DB_PATH
        kind = "movie" if vtype == "movie" else "tv"
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=transport,
                                     params={"api_key": key}) as client:
            r = await self._api_get(client, f"/trending/{kind}/day",
                                    {"language": language, "page": page})
            r.raise_for_status()
            return await self._items_to_metas(client, vtype,
                                              r.json().get("results") or [], path)

    async def discover(self, vtype: str, *, sort: str = "popularity.desc",
                       genre: str | None = None, year: str | None = None,
                       vote_count_gte: int | None = None,
                       recent: str | None = None,
                       language: str = _LANG_ZH, page: int = 1,
                       db_path: str | None = None, transport=None) -> list[VideoMeta]:
        key = settings.get("TMDB_API_KEY")
        if not key:
            return []
        path = db_path or config.DB_PATH
        kind = "movie" if vtype == "movie" else "tv"
        params: dict = {"language": language, "page": page, "sort_by": sort}
        if vote_count_gte:
            params["vote_count.gte"] = vote_count_gte
        if genre:
            params["with_genres"] = genre
        if year:
            params["primary_release_year" if vtype == "movie"
                   else "first_air_date_year"] = year
        if recent:
            today = datetime.date.today()
            start = today - datetime.timedelta(days=60)
            params[f"{recent}.gte"] = start.isoformat()
            params[f"{recent}.lte"] = today.isoformat()
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=transport,
                                     params={"api_key": key}) as client:
            r = await self._api_get(client, f"/discover/{kind}", params)
            r.raise_for_status()
            return await self._items_to_metas(client, vtype,
                                              r.json().get("results") or [], path)

    async def search(self, vtype: str, keyword: str, *, language: str = _LANG_ZH,
                     page: int = 1, db_path: str | None = None,
                     transport=None) -> list[VideoMeta]:
        key = settings.get("TMDB_API_KEY")
        kw = (keyword or "").strip()
        if not key or not kw:
            return []
        path = db_path or config.DB_PATH
        kind = "movie" if vtype == "movie" else "tv"
        async with httpx.AsyncClient(timeout=_TIMEOUT, transport=transport,
                                     params={"api_key": key}) as client:
            r = await self._api_get(client, f"/search/{kind}",
                                    {"query": kw, "language": language,
                                     "include_adult": "false", "page": page})
            r.raise_for_status()
            return await self._items_to_metas(client, vtype,
                                              r.json().get("results") or [], path)

    # ---------- 公共：元数据查询 ----------

    async def fetch_meta(self, source_id: str, vtype: str,
                         db_path: str | None = None,
                         source_kind: str = "imdb",
                         transport: httpx.AsyncTransport | None = None) -> VideoMeta | None:
        """按外部 ID 拉元数据。

        source_kind 决定查询路径：
          - "imdb":    /find/{imdb_id}?external_source=imdb_id（Stremio 默认传）
          - "tmdb":    /movie|tv/{tmdb_id} + external_ids 补拿 imdb_id
          - "keyword": 委托给 fetch_meta_by_keyword
        """
        # keyword 直接委托（已经实现好）
        if source_kind == "keyword":
            meta, _ = await self.fetch_meta_by_keyword(source_id, vtype, db_path)
            return meta

        t0 = time.monotonic()
        path = db_path or config.DB_PATH
        # 缓存 key 加 source_kind 前缀，避免 imdb_id "tt123" 和 tmdb_id "123" 撞车
        cache_id = f"{source_kind}:{source_id}"
        cached = db.get_tmdb_meta(path, cache_id, vtype, ttl=config.TMDB_META_TTL)
        if cached and cached.get("v") == META_VERSION:
            db.record_api_call(path, kind="tmdb", endpoint=f"fetch_meta.{vtype}.cache",
                               duration_ms=0, success=True,
                               meta={"source_id": source_id, "source_kind": source_kind,
                                     "vtype": vtype})
            return VideoMeta(cached, source_id=source_id, source_kind=source_kind)

        key = settings.get("TMDB_API_KEY")
        if not key:
            db.record_api_call(path, kind="tmdb", endpoint=f"fetch_meta.{vtype}",
                               duration_ms=0, success=False,
                               error="TMDB_API_KEY 未配置",
                               meta={"source_id": source_id, "source_kind": source_kind,
                                     "vtype": vtype})
            log.error("TMDB_API_KEY 未配置（请管理员在 /admin 配置页填写，或设置环境变量）")
            return None

        meta_rec = {"source_id": source_id, "source_kind": source_kind, "vtype": vtype}
        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, transport=transport,
                                         params={"api_key": key}) as client:
                if source_kind == "imdb":
                    zh, en = await asyncio.gather(
                        self._find(client, source_id, _LANG_ZH),
                        self._find(client, source_id, _LANG_EN),
                    )
                    key_map = "movie_results" if vtype == "movie" else "tv_results"
                    entry = (zh.get(key_map) or [None])[0]
                    if not entry:
                        db.record_api_call(path, kind="tmdb", endpoint=f"fetch_meta.{vtype}",
                                           duration_ms=int((time.monotonic() - t0) * 1000),
                                           success=False, error="TMDB 未收录",
                                           meta=meta_rec)
                        log.info("TMDB 未收录 %s (%s:%s)", source_id, source_kind, vtype)
                        return None
                    peer = (en.get(key_map) or [{}])[0]
                    tmdb_id = entry["id"]
                    imdb_id = source_id  # /find 按 imdb 查询，主键即 source_id

                elif source_kind == "tmdb":
                    kind_path = "movie" if vtype == "movie" else "tv"
                    zh_resp, en_resp = await asyncio.gather(
                        client.get(f"/{kind_path}/{source_id}", params={"language": _LANG_ZH}),
                        client.get(f"/{kind_path}/{source_id}", params={"language": _LANG_EN}),
                    )
                    zh_resp.raise_for_status()
                    en_resp.raise_for_status()
                    entry = zh_resp.json()
                    peer = en_resp.json()
                    tmdb_id = source_id
                    imdb_id = ""
                else:
                    log.warning("未知 source_kind=%s，按 imdb 处理", source_kind)
                    return None

                name_zh = (entry.get("title") or entry.get("name") or "").strip()
                name_en = (peer.get("title") or peer.get("name") or "").strip()
                # 详情补充：尽力补 genres/runtime/评分/简介；失败不影响基础元数据
                detail = await self._detail_best_effort(client, vtype, tmdb_id)
                if not imdb_id:
                    imdb_id = (((detail or {}).get("external_ids") or {}).get("imdb_id")
                               or "").strip()
                if not imdb_id:
                    ext = await self._external_ids(client, vtype, tmdb_id)
                    imdb_id = (ext.get("imdb_id") or "").strip()
                date = entry.get("release_date") or entry.get("first_air_date") or ""
                videos = (await self._tv_episodes(client, tmdb_id)) if vtype != "movie" else []
                poster_path = ((detail or {}).get("poster_path")
                               or entry.get("poster_path") or None)
                backdrop_path = ((detail or {}).get("backdrop_path")
                                 or entry.get("backdrop_path") or None)
                data = {"v": META_VERSION, "imdb_id": imdb_id, "type": vtype,
                        "name": name_zh or name_en,
                        "name_zh": name_zh, "name_en": name_en,
                        "releaseInfo": date[:4], "videos": videos,
                        "poster_path": poster_path, "backdrop_path": backdrop_path,
                        **self._detail_extras(detail, vtype, entry, date)}
            db.save_tmdb_meta(path, cache_id, vtype, data)
            dur_ms = int((time.monotonic() - t0) * 1000)
            db.record_api_call(path, kind="tmdb", endpoint=f"fetch_meta.{vtype}",
                               duration_ms=dur_ms, success=True,
                               meta={**meta_rec, "response": {
                                   "imdb_id": imdb_id, "name_zh": name_zh, "name_en": name_en,
                                   "year": date[:4], "videos": len(videos)}})
            return VideoMeta(data, source_id=source_id, source_kind=source_kind)
        except Exception as e:
            dur_ms = int((time.monotonic() - t0) * 1000)
            db.record_api_call(path, kind="tmdb", endpoint=f"fetch_meta.{vtype}",
                               duration_ms=dur_ms, success=False,
                               error=str(e)[:200], meta=meta_rec)
            log.warning("TMDB 查询失败: %s:%s %s", source_kind, vtype, source_id, exc_info=True)
            return None

    async def fetch_meta_by_keyword(self, keyword: str, vtype: str,
                                    db_path: str | None = None) -> tuple[VideoMeta | None, str]:
        t0 = time.monotonic()
        path = db_path or config.DB_PATH
        key = settings.get("TMDB_API_KEY")
        if not key:
            return None, ""
        kw = keyword.strip()
        if not kw:
            return None, ""

        _CACHE_KEY = f"kw:{vtype}:{kw.lower()}"
        _KW_TTL = 48 * 3600  # 关键词 → IMDb 映射缓存，与 TMDB 数据库缓存统一 48h
        cached = db.get_tmdb_meta(path, _CACHE_KEY, vtype, ttl=_KW_TTL)
        if cached:
            saved_imdb = cached.get("imdb_id") or ""
            if saved_imdb:
                video_meta = await self.fetch_meta(saved_imdb, vtype, path)
                if video_meta:
                    return video_meta, saved_imdb
            return None, ""

        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT, params={"api_key": key}) as client:
                search_path = "/search/movie" if vtype == "movie" else "/search/tv"
                r = await self._api_get(client, search_path, {
                    "query": kw,
                    "language": _LANG_ZH,
                    "include_adult": "false",
                    "page": 1,
                })
                r.raise_for_status()
                results = (r.json().get("results") or [])
                if not results:
                    db.save_tmdb_meta(path, _CACHE_KEY, vtype, {"imdb_id": ""})
                    return None, ""
                top = results[0]
                tmdb_id = top.get("id")
                if not tmdb_id:
                    return None, ""
                imdb_id = top.get("imdb_id") or ""
                # TMDB /search/movie 和 /search/tv 返回结果都不带 imdb_id，
                # 需要调 /{movie|tv}/{tmdb_id}/external_ids 补拿
                if not imdb_id:
                    kind = "movie" if vtype == "movie" else "tv"
                    r2 = await self._api_get(client, f"/{kind}/{tmdb_id}/external_ids")
                    r2.raise_for_status()
                    imdb_id = (r2.json().get("imdb_id") or "").strip()

                dur_ms = int((time.monotonic() - t0) * 1000)
                db.record_api_call(path, kind="tmdb", endpoint=f"search.{vtype}",
                                   duration_ms=dur_ms, success=True,
                                   meta={"keyword": kw, "tmdb_id": tmdb_id,
                                         "imdb_id": imdb_id})
                if not imdb_id:
                    db.save_tmdb_meta(path, _CACHE_KEY, vtype, {"imdb_id": ""})
                    return None, ""

                db.save_tmdb_meta(path, _CACHE_KEY, vtype, {"imdb_id": imdb_id})
                video_meta = await self.fetch_meta(imdb_id, vtype, path)
                return video_meta, imdb_id
        except Exception:
            log.warning("TMDB 关键词搜索失败: %s %s", vtype, kw, exc_info=True)
            db.record_api_call(path, kind="tmdb", endpoint=f"search.{vtype}",
                               duration_ms=int((time.monotonic() - t0) * 1000),
                               success=False, meta={"keyword": kw})
            return None, ""
