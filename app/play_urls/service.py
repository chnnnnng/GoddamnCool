"""drpys 直链取链编排：拉源 → 并发搜索 → 详情/播放解析 → 直链过滤 → 可选检查。

对外由 HTTP API 与 StreamService 兜底共用；所有外部凭据只在本层使用。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import httpx

from .. import config, db, settings
from . import client as dc
from .models import DirectPlayLink

log = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": "GoddamnCool-play-finder/1.0",
    "Accept": "application/json",
}

# 网盘源返回的是带签名的临时 CDN 直链（有效期约一天），缓存太久会返回过期链接。
_PAN_CACHE_TTL = 1800.0


def _find_push_agent(sites: list) -> tuple[str, str]:
    """找到 drpys 的推送代理源（push_agent），用于把 push:// 分享链接换成直链。"""
    for site in sites or []:
        api = str(site.get("api") or "")
        name = str(site.get("name") or site.get("key") or "")
        haystack = f"{api} {name}".lower()
        if "push_agent" in haystack or "推送" in name:
            return api, dc.normalize_extend(site.get("ext"))
    return "", ""


def _is_netdisk_site(site: dict) -> bool:
    """是否为网盘聚合源（如盘搜）：产出带签名的网盘直链，通常画质最好。

    这类源的搜索响应往往比在线源慢，容易被“谁先返回谁先取链”的顺序挤出名额，
    因此取链阶段会给它们保留名额，避免白等一场却把最有价值的结果丢掉。
    """
    if not isinstance(site, dict):
        return False
    text = " ".join(str(site.get(key) or "")
                    for key in ("name", "key", "api", "ext")).lower()
    return "盘" in text or "push://" in text


def _as_list(value) -> list:
    """字符串按单值处理，避免把字符串逐字符拆开。"""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return list(value)
    return [value]


def sort_links(links: list, keywords, source_order=None) -> list:
    """展示顺序：可播状态 → 匹配度（小=准）→ 画质 → 源顺序 → 大小 → 时长 → 格式。

    可达性检查开启时，已验证的链接优先；画质从标题/线路/元数据推断
    （4K/1080p/720p/蓝光等），避免只按文件大小把低清大文件排在前面。
    source_order 为 drpys /config 的源顺序（服务端按可用度排序），
    同画质时优先稳定源。
    """
    words = [str(word or "") for word in keywords if str(word or "").strip()]
    order = {str(name): index
             for index, name in enumerate(source_order or [])}

    def key(link: dict):
        check = link.get("check")
        check_rank = 0
        if isinstance(check, dict) and check.get("ok") is not None:
            check_rank = 1 if check.get("ok") is True else -1
        title = str(link.get("title") or "")
        play_title = str(link.get("play_title") or "")
        meta: dict = dict(link.get("meta") or {})
        if isinstance(check, dict):
            meta.update(check.get("meta") or {})
        text_quality = dc.quality_score(
            title, play_title, str(link.get("play_from") or ""),
            meta.get("quality"), meta.get("format"))
        # HLS master 声明的分辨率优先于标题/备注里的文字画质；
        # 枪版/抢先版仍然一票否决，避免「1080p 枪版」压过正常片源。
        actual_quality = dc.quality_from_resolution(meta.get("resolution"))
        if text_quality == -1:
            quality = -1
        elif actual_quality is not None:
            quality = actual_quality
        else:
            quality = text_quality
        fmt = dc.format_score(str(link.get("url") or ""),
                              str(meta.get("format") or ""))
        match = (min(dc.title_score(title, word) for word in words)
                 if words else 3)
        source_rank = order.get(str(link.get("source") or ""), len(order))
        # 同画质时，有 HLS 实际分辨率的链接优先于只靠文字标签的同分链接
        resolution_rank = 0 if actual_quality is not None else 1
        return (-check_rank, match, -quality, resolution_rank, source_rank,
                -dc.parse_size(meta.get("size")),
                -dc.parse_duration(meta.get("duration")),
                -fmt, str(link.get("url") or ""))

    return sorted(links, key=key)


class PlayUrlService:
    """drpys 取链服务。

    client_factory 仅供测试注入 httpx.MockTransport；签名为
    factory(*, timeout, follow_redirects, headers) -> httpx.AsyncClient。
    """

    def __init__(self, db_path: str | None = None, client_factory=None):
        self.db_path = db_path or config.DB_PATH
        self._client_factory = client_factory

    def _new_client(self, *, timeout: float, follow_redirects: bool = True,
                    headers: dict | None = None) -> httpx.AsyncClient:
        merged = dict(DEFAULT_HEADERS)
        if headers:
            merged.update(headers)
        kwargs = {"timeout": httpx.Timeout(timeout),
                  "follow_redirects": follow_redirects, "headers": merged}
        if self._client_factory:
            return self._client_factory(**kwargs)
        return httpx.AsyncClient(**kwargs)

    def configured(self) -> bool:
        """是否具备调用条件（总开关 + 地址 + API 密码）。"""
        return bool(settings.get("DRPYS_ENABLED")
                    and settings.get("DRPYS_BASE_URL")
                    and settings.get("DRPYS_API_PWD"))

    @staticmethod
    def _finalize(result: dict, only_ok: bool, keyword: str) -> dict:
        if only_ok:
            result["links"] = [
                link for link in result["links"]
                if isinstance(link.get("check"), dict)
                and link["check"].get("ok") is True
            ]
        result["links"] = sort_links(result["links"], [keyword],
                                     result.get("sources"))
        # 同一影片/集的镜像 CDN 线路（荐片等源常见十几条同内容链接）只留一条：
        # 排序后可播/高画质的排在最前，保留第一条即可，避免重复流刷屏。
        result["links"] = dc.collapse_mirrors(result["links"], per_key=1)
        # 多线路/多候选可能返回完全相同的地址，展示前去重（保留排序最靠前的一条）
        seen: set = set()
        unique: list = []
        for link in result["links"]:
            url = str(link.get("url") or "")
            if url and url in seen:
                continue
            seen.add(url)
            unique.append(link)
        result["links"] = unique
        return result

    async def _fetch_all_sites(self, client: httpx.AsyncClient, host: str,
                               pwd: str, admin_user: str, admin_pass: str,
                               timeout: float, subs: list) -> tuple[list, list]:
        sites: list = []
        seen: set = set()
        errors: list = []
        for sub in subs or [""]:
            try:
                fetched = await dc.fetch_sites(client, host, pwd, admin_user,
                                               admin_pass, timeout, sub)
            except Exception as exc:
                errors.append(f"订阅码 {sub} 拉取源列表失败：{exc}" if sub
                              else f"拉取源列表失败：{exc}")
                continue
            for site in fetched:
                key = (site.get("api"), dc.normalize_extend(site.get("ext")),
                       site.get("name"), site.get("key"))
                if key in seen:
                    continue
                seen.add(key)
                sites.append(site)
        return sites, errors

    async def _resolve_inline(self, check_client, task_queue: asyncio.Queue,
                              links: list, success_sources: list, *,
                              max_links: int, limit: int, check_timeout: float,
                              ok_limit: int | None, progress: list) -> None:
        """边收源边检查：源一结束取链就立即并发检查，通过即写入 progress。

        队列由调用方在创建取链任务时立即投递，因此不必等所有源搜索完才开始
        检查；慢源（如盘搜的网盘解析）不会再拖住快源已确认可播的结果，冷启动
        时客户端超时前更可能拿到部分直链。最终仍按 /config 源顺序归并。
        """
        by_rank: list[tuple[int, str, list]] = []
        drain_sem = asyncio.Semaphore(4)   # 限制并发检查的源数，避免探测洪峰
        stop_after = ok_limit if (ok_limit and ok_limit > 0) else 64

        async def drain(item):
            task, rank, name = item
            try:
                source_links = await task
            except BaseException as exc:
                if not isinstance(exc, asyncio.CancelledError):
                    log.info("取链失败（源 %s）：%s", name, exc)
                return
            if not source_links:
                return
            items = [DirectPlayLink(**link) if isinstance(link, dict) else link
                     for link in source_links]
            try:
                async with drain_sem:
                    await dc.check_links(check_client, items, check_timeout,
                                         stop_after_ok=stop_after, concurrency=16,
                                         on_ok=(lambda item: progress.append(
                                             item.to_dict()))
                                         if progress is not None else None)
            except Exception as exc:   # 单个源检查异常不影响其它源的结果
                log.info("链接检查失败（源 %s）：%s", name, exc)
            by_rank.append((rank, name, items))

        drains: list = []
        while True:
            item = await task_queue.get()
            if item is None:
                break
            drains.append(asyncio.create_task(drain(item)))
        await asyncio.gather(*drains, return_exceptions=True)
        for _rank, name, source_links in sorted(by_rank, key=lambda item: item[0]):
            success_sources.append(name)
            links.extend(source_links[:max(0, max_links - len(links))])
            if len(success_sources) >= limit:
                break

    async def search(self, keyword: str, *, sources=None, subs=None,
                     limit: int | None = None, source_item_limit: int | None = None,
                     max_links: int | None = None,
                     check: bool | None = None, only_ok: bool = False,
                     check_all: bool = False, timeout: float | None = None,
                     max_sites: int | None = None, workers: int | None = None,
                     use_cache: bool = True, playable_only: bool = False,
                     season: int | None = None, year: int | None = None,
                     episode: int | None = None,
                     ok_limit: int | None = None,
                     progress: list | None = None) -> dict:
        """按一个关键词取直链。

        limit 只限制有效源数量；source_item_limit 单独限制单源进一步抓取的
        搜索命中条目数（例如一部剧的不同季）。playable_only 只给 Stremio
        兜底用：排除 magnet/push 等播放器用不了的链接，且这类源不算有效源。
        season 用于剧集：只抓标题季号与目标季一致的搜索条目，避免第 1 季的
        十几集先把链接配额吃满，导致后续季永远取不到。year 用于排除同前缀
        衍生剧（如《怪奇物语：1985故事集》）。episode 只保留当前集链接，
        避免为整季几十条用不到的链接做检查。ok_limit 只检查到凑够指定条数
        可用链接，避免 Stremio 为用不到的结果空等。

        返回 {"keyword", "links", "sources", "errors", "checked_sources"}；
        links 为可直接播放的 dict（含 headers / check）。
        """
        limit = int(limit if limit is not None else settings.get("DRPYS_LIMIT"))
        source_item_limit = int(source_item_limit if source_item_limit is not None
                                else settings.get("DRPYS_SOURCE_ITEM_LIMIT"))
        max_links = int(max_links if max_links is not None
                        else settings.get("DRPYS_MAX_LINKS"))
        timeout = float(timeout if timeout is not None
                        else settings.get("DRPYS_TIMEOUT"))
        max_sites = int(max_sites if max_sites is not None
                        else settings.get("DRPYS_MAX_SITES"))
        workers = int(workers if workers is not None
                      else settings.get("DRPYS_WORKERS"))
        check = bool(check if check is not None else settings.get("DRPYS_CHECK"))
        check_timeout = float(settings.get("DRPYS_CHECK_TIMEOUT"))
        if (min(limit, source_item_limit, max_links, workers) <= 0
                or timeout <= 0 or check_timeout <= 0):
            raise ValueError(
                "limit/source-item-limit/max-links/workers/timeout/check-timeout 必须大于 0")
        if max_sites < 0:
            raise ValueError("max-sites 不能小于 0")

        source_keys = dc.parse_sources(_as_list(sources))
        sub_codes = dc.parse_subs(_as_list(subs))
        if not sub_codes:
            # 未显式指定订阅码时，统一使用配置的默认订阅码请求 drpys /config。
            default_sub = str(settings.get("DRPYS_SUB") or "").strip()
            sub_codes = dc.parse_subs(default_sub)
        ttl = float(settings.get("DRPYS_CACHE_TTL"))
        normalized_keyword = re.sub(r"\s+", "", keyword).lower()
        # v19：Stremio 检索只缓存“检查通过”的链接（v18 起），并且 v19 调整了
        # 可达性检查语义：HLS 只读播放列表前缀、不探测首片，避免慢 CDN 上的
        # 正常片源被 2s 超时误杀。旧版本写下的“某源缺失”缓存不能复用，作废。
        cache_key = (f"drpys:v19:{normalized_keyword}"
                     f"|{','.join(source_keys)}|{','.join(sub_codes)}"
                     f"|{limit}|{source_item_limit}|{max_links}|{int(check)}"
                     f"|p{int(playable_only)}|o{int(only_ok)}|c{int(check_all)}"
                     f"|s{season if season is not None else ''}"
                     f"|e{episode if episode is not None else ''}"
                     f"|y{year or ''}|k{ok_limit or 0}")
        if use_cache and ttl > 0:
            cached = db.get_cache(self.db_path, cache_key)
            if isinstance(cached, dict):
                log.info("drpys 取链命中缓存：%s", keyword)
                return self._finalize(cached, only_ok, keyword)

        result = {"keyword": keyword, "links": [], "sources": [],
                  "errors": [], "checked_sources": 0}
        started = time.monotonic()
        host = str(settings.get("DRPYS_BASE_URL") or "").rstrip("/")
        pwd = str(settings.get("DRPYS_API_PWD") or "")
        admin_user = str(settings.get("DRPYS_ADMIN_USER") or "")
        admin_pass = str(settings.get("DRPYS_ADMIN_PASS") or "")
        admin_auth = (admin_user, admin_pass) if admin_user else None
        checked_inline = False
        try:
            if not host or not pwd:
                result["errors"].append("drpys 未配置（需要 DRPYS_BASE_URL 与 DRPYS_API_PWD）")
            else:
                async with self._new_client(timeout=timeout) as client:
                    sites, fetch_errors = await self._fetch_all_sites(
                        client, host, pwd, admin_user, admin_pass, timeout, sub_codes)
                    result["errors"].extend(fetch_errors)
                    # 推送代理源通常不参与搜索，但解析 push:// 分享链接必须用它，
                    # 所以在按 searchable 过滤之前先取出来。
                    push_api, push_extend = _find_push_agent(sites)
                    if source_keys:
                        sites = [
                            site for site in sites
                            if any(key in json.dumps(site, ensure_ascii=False).lower()
                                   for key in source_keys)
                        ]
                    else:
                        sites = [site for site in sites if site.get("searchable")]
                        if max_sites:
                            sites = sites[:max_sites]
                    if not sites:
                        result["errors"].append("没有匹配的可用 drpys 源")
                    else:
                        links: list[DirectPlayLink] = []
                        success_sources: list[str] = []
                        caps = dc.link_caps(max_links, limit)
                        sem = asyncio.Semaphore(workers)

                        async def search_site(rank, site):
                            async with sem:
                                outcome = await dc.search_one(client, site, keyword, timeout)
                                return (rank, *outcome)

                        # 搜索按“谁先返回谁先处理”消费：慢源/无结果源不再阻塞整批，
                        # 快源一有候选就立刻并发取链，整体耗时接近最慢快源而不是最慢源。
                        site_tasks = [asyncio.create_task(search_site(rank, site))
                                      for rank, site in enumerate(sites)]
                        collect_tasks: dict[asyncio.Task, tuple[int, str]] = {}
                        # 网盘源（盘搜）搜索响应慢，在完成顺序里常被挤出取链名额；
                        # 记录它们，保证至少被消费到，不白等又不丢结果。
                        netdisk_ranks = {rank for rank, site in enumerate(sites)
                                         if _is_netdisk_site(site)}
                        collect_cap = min(8, max(limit + 2, limit * 2))
                        # Stremio 兜底路径开启「边收源边检查」：progress 非空且逐条
                        # 检查时，慢源不再拖到客户端超时还拿不到任何直链。
                        inline_check = bool(check and check_all
                                            and progress is not None)
                        inline_queue = asyncio.Queue() if inline_check else None
                        inline_runner = None
                        check_client = None
                        try:
                            if inline_queue is not None:
                                checked_inline = True
                                check_client = self._new_client(
                                    timeout=check_timeout,
                                    follow_redirects=False)
                                inline_runner = asyncio.create_task(
                                    self._resolve_inline(
                                        check_client, inline_queue, links,
                                        success_sources, max_links=max_links,
                                        limit=limit, check_timeout=check_timeout,
                                        ok_limit=ok_limit, progress=progress))
                            for finished in asyncio.as_completed(site_tasks):
                                rank, name, api, extend, items, error, resp_headers = \
                                    await finished
                                netdisk_ranks.discard(rank)
                                if error:
                                    result["errors"].append(f"{name} 搜索失败：{error}")
                                if items:
                                    # 源确实返回了条目（哪怕全被片名过滤掉），用于
                                    # 区分“真没搜到”和“搜到但没产出直链”的瞬时结果。
                                    result["had_items"] = True
                                candidates = dc.build_source_candidates(
                                    items, keyword, name, api, extend, resp_headers)
                                if candidates:
                                    index = len(collect_tasks)
                                    cap = caps[min(index, len(caps) - 1)]
                                    task = asyncio.create_task(dc.collect_source_links(
                                        client, candidates, timeout, cap,
                                        item_limit=source_item_limit,
                                        playable_only=playable_only, season=season,
                                        keyword=keyword, year=year, episode=episode,
                                        concurrency=4,
                                        push_api=push_api, push_extend=push_extend))
                                    collect_tasks[task] = (rank, name)
                                    if inline_queue is not None:
                                        # 立即投递：检查与后续源的搜索/取链并行，
                                        # 不再等慢源全部结束才开始首轮检查。
                                        inline_queue.put_nowait((task, rank, name))
                                # 适当多试几个源以覆盖“前几个源都是磁力/解析链”的情况，
                                # 但不再像原来那样为凑满 limit 个成功源而等遍全部慢源；
                                # 网盘源尚未消费时多等一会，确保它们拿到名额。
                                if (len(collect_tasks) >= collect_cap
                                        and not netdisk_ranks):
                                    break
                            if inline_runner is not None:
                                inline_queue.put_nowait(None)
                                await inline_runner
                            else:
                                # 并发取链，但按 /config 顺序合并，保证服务端排序语义；
                                # 取满 limit 个有效源后停止。
                                resolved = await asyncio.gather(*collect_tasks)
                                merged: list[tuple[int, str, list]] = sorted(
                                    ((collect_tasks[task][0], collect_tasks[task][1], links_)
                                     for task, links_ in zip(collect_tasks, resolved)),
                                    key=lambda item: item[0])
                                for _rank, name, source_links in merged:
                                    if not source_links:
                                        continue
                                    success_sources.append(name)
                                    links.extend(source_links[:max(0, max_links - len(links))])
                                    if len(success_sources) >= limit:
                                        break
                        finally:
                            if inline_runner is not None and not inline_runner.done():
                                inline_runner.cancel()
                            for task in site_tasks:
                                if not task.done():
                                    task.cancel()
                            for task in collect_tasks:
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(*site_tasks, *collect_tasks,
                                                 return_exceptions=True)
                            if inline_runner is not None:
                                await asyncio.gather(inline_runner,
                                                     return_exceptions=True)
                            if check_client is not None:
                                await check_client.aclose()
                        result["links"] = [link.to_dict() for link in links]
                        result["sources"] = success_sources

                        if links and settings.get("DRPYS_REPORT_USAGE"):
                            try:
                                await dc.report_source_usage(
                                    client, host, sorted(set(success_sources)),
                                    timeout, admin_auth)
                            except Exception as exc:
                                log.info("drpys 源可用度上报失败（不影响取链）：%s", exc)

                if check and result["links"] and not checked_inline:
                    async with self._new_client(timeout=check_timeout,
                                                follow_redirects=False) as check_client:
                        check_items = [DirectPlayLink(**link)
                                       for link in result["links"]]
                        # 边检查边把“已验证可播”的链接交给 progress，供调用方在
                        # 客户端超时前的最后一刻先拿到部分结果，而不是空手而归。
                        on_ok = (lambda item: progress.append(item.to_dict())) \
                            if progress is not None else None
                        if check_all:
                            # Stremio 兜底：少量流逐条检查，绝不让同源的另一条坏链漏过。
                            # 并发拉高到 16，让整批检查基本在一轮内完成，缩短冷启动等待。
                            result["checked_sources"] = await dc.check_links(
                                check_client, check_items, check_timeout,
                                stop_after_ok=ok_limit, concurrency=16,
                                on_ok=on_ok)
                        else:
                            result["checked_sources"] = await dc.check_links_by_source(
                                check_client, check_items, check_timeout)
                        result["links"] = [link.to_dict() for link in check_items]
                if progress is not None and not check:
                    # 未开启可达性检查时，直接把已拿到的直链作为可用结果暴露出去
                    progress.extend(result["links"])
        except Exception as exc:
            log.warning("drpys 取链失败：%s", exc)
            result["errors"].append(f"drpys 取链失败：{exc}")

        db.record_api_call(
            self.db_path, kind="drpys", endpoint="search",
            duration_ms=int((time.monotonic() - started) * 1000),
            success=bool(result["links"]),
            error="；".join(result["errors"])[:200],
            meta={"keyword": keyword[:50], "sources": len(result["sources"]),
                  "links": len(result["links"])})
        if use_cache and ttl > 0:
            cache_result = result
            if only_ok and check:
                # check=None / False 的链接不能写进长缓存：DNS 抖动或慢主机
                # 会让它暂时不可用，若缓存 TTL 是小时级，用户会在很久内都
                # 看不到这个源。只缓存真正验证通过的链接，其余走短 TTL。
                verified = [
                    link for link in result["links"]
                    if isinstance(link.get("check"), dict)
                    and link["check"].get("ok") is True
                ]
                cache_result = {**result, "links": verified}
            if cache_result["links"]:
                # 网盘直链是带签名的临时地址（夸克约 1 天，百度 expires=8h），
                # 缩短缓存避免返回过期链接。百度线路没有 Cookie，只看 Cookie 会
                # 漏判，所以用 is_netdisk_link 按 CDN 主机/netdisk UA 一起识别。
                has_pan = any(dc.is_netdisk_link(link)
                              for link in cache_result["links"])
                db.set_cache(self.db_path, cache_key, cache_result,
                             min(ttl, _PAN_CACHE_TTL) if has_pan else ttl)
            else:
                # 空结果也缓存（短 TTL）：中英文名并发兜底时，没人命中英文名
                # 的那个关键词本会每次重跑一遍完整取链，白白拖慢每次请求。
                # 但整体失败（drpys 未配置/异常）不缓存，避免故障期间被误伤。
                broken = any(error.startswith(("drpys 取链失败", "drpys 未配置"))
                             for error in result["errors"])
                if not broken:
                    # 源明明返回了条目却没能产出直链，多半是上游结果排序波动
                    # （如同一关键词两次搜索的结果集不同、混入同名衍生剧被片名
                    # 过滤）或瞬时校验失败；这种空结果只短缓存，尽快重查以免
                    # 把一次坏结果锁死十几分钟。完全没返回条目（如英文名在中文
                    # 标题里命不中）才长缓存，省去每次都重跑的完整取链。
                    empty_ttl = min(ttl, 120 if result.get("had_items") else 900)
                    db.set_cache(self.db_path, cache_key, cache_result, empty_ttl)
        return self._finalize(result, only_ok, keyword)

    async def search_many(self, keywords: list, **kwargs) -> dict:
        """多个关键词依次取链并去重合并（Stremio 双语名场景）。"""
        unique: list = []
        seen: set = set()
        for kw in keywords or []:
            kw = str(kw or "").strip()
            if not kw:
                continue
            key = re.sub(r"\s+", "", kw).lower()
            if key not in seen:
                seen.add(key)
                unique.append(kw)
        max_links = int(kwargs.pop("max_links", None) or settings.get("DRPYS_MAX_LINKS"))
        limit = int(kwargs.pop("limit", None) or settings.get("DRPYS_LIMIT"))
        ok_limit = kwargs.pop("ok_limit", None)
        merged = {"keyword": unique[0] if unique else "",
                  "links": [], "sources": [], "errors": [], "checked_sources": 0}
        seen_urls: set = set()
        # 够用就好：中/英文名对中文源基本只有中文名命中，英文名往往一条都搜
        # 不到却仍要花 2~3s（且与中文名并发时还要和它抢 drpyS 的上游配额，
        # 反而把整轮拖慢到二十秒）。改成串行并在已有足够可播链接时提前收工：
        # 中文名先跑，够数就不再做无谓的英文名兜底，省时也省带宽。
        target = max(1, min(int(ok_limit) if ok_limit else 1, 3))
        for kw in unique[:3]:
            part = await self.search(kw, max_links=max_links, limit=limit,
                                     ok_limit=ok_limit, **kwargs)
            for link in part["links"]:
                if link.get("url") in seen_urls:
                    continue
                seen_urls.add(link.get("url"))
                merged["links"].append(link)
            for source in part["sources"]:
                if source not in merged["sources"]:
                    merged["sources"].append(source)
            for error in part["errors"]:
                if error not in merged["errors"]:
                    merged["errors"].append(error)
            merged["checked_sources"] += part.get("checked_sources", 0)
            if len(merged["links"]) >= target:
                break
        merged["links"] = sort_links(
            merged["links"], unique, merged["sources"])[:max_links]
        return merged
