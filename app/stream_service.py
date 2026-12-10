"""Stream 业务编排：IMDb ID → MetaProvider 元数据 → drpys 直链 → Stremio Stream。

本分支不接入网盘账号绑定或转存任务：所有播放源都来自 drpys（在线网页源与网盘源），
最终交给播放器的都是可直接打开的 http(s) 直链（网盘源由 drpys 换取带签名的 CDN 地址）。
"""
import asyncio
import logging
import re

from . import config, settings
from .meta import get_meta_provider
from .meta.base import VideoMeta
from .name_parser import parser as name_parser
from .play_urls.client import (collapse_mirrors, format_label, is_playable_url,
                               is_title_relevant, parse_duration)
from .play_urls.service import PlayUrlService, sort_links
from .play_urls import ad_filter
from urllib.parse import quote, urlencode

log = logging.getLogger(__name__)


# ---------- 向后兼容：模块级 fetch_meta 包装（测试 monkeypatch 依赖此符号） ----------
async def fetch_meta(source_id: str, vtype: str, db_path: str | None = None,
                     source_kind: str = "imdb") -> VideoMeta | None:
    return await get_meta_provider().fetch_meta(
        source_id, vtype, db_path, source_kind=source_kind)


# Stremio/Nuvio 的 addon 请求默认约 10 秒超时，超时即显示“未找到流媒体”。
# 取链改为「边收源边检查」后，4K影视 等快源在 7.5 秒内已能给出多条直链；
# 再把截止线压到 7.5 秒，给跨境/丢包线路留出回包余量，避免服务端 9 秒才
# 返回、客户端却先超时。同一影片的取链任务在后台共享并继续执行，完成后写入
# 缓存供下次秒回。
DRPYS_STREAM_DEADLINE = 7.5
# 取链只检查到凑够这么多条已验证直链就停：可达性检查（尤其 m3u8 逐层验证）
# 是冷启动耗时的主要来源，按配置的 DRPYS_STREAM_LINKS（可能被设成 50）检查
# 会让首屏经常卡到超时。单集/单片有几个可播线路足够用户选择。
DRPYS_STREAM_OK_TARGET = 10
# key -> (task, progress)；progress 在检查通过时被并发追加，供超时前提前返回
_drpys_inflight: dict[str, tuple[asyncio.Task, list]] = {}

# drpys 直链可带的元数据（接口字段 + 可达性探测字段），按展示优先级排列
_DRPYS_META_LABELS = (
    ("resolution", "实际分辨率"),
    ("quality", "清晰度/备注"),
    ("duration", "时长"),
    ("size", "大小"),
    ("format", "格式"),
    ("year", "年份"),
    ("area", "地区"),
    ("type", "类型"),
    ("language", "语言"),
)


def _drpys_meta_line(link: dict) -> str:
    """合并 drpys 接口元数据与 HTTP 探测元数据；没有可用字段时返回空串。"""
    meta: dict = dict(link.get("meta") or {})
    check = link.get("check")
    if isinstance(check, dict):
        meta.update(check.get("meta") or {})
    # 兼容旧缓存里的原始 MIME：转成友好名，未知值不展示
    raw_format = meta.pop("content_type", None)
    if "format" not in meta and raw_format:
        label = format_label(raw_format)
        if label:
            meta["format"] = label
    parts = []
    for key, label in _DRPYS_META_LABELS:
        value = meta.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            continue
        text = str(value).strip()
        if text:
            parts.append(f"{label}：{text}")
    return "元数据：" + " · ".join(parts) if parts else ""


def _is_m3u8_url(url: str) -> bool:
    return ".m3u8" in str(url or "").lower().split("?", 1)[0]


def _ad_cache_key(url: str) -> str:
    return f"m3u8ad:v1:{url}"


async def _detect_m3u8_ad_cached(url: str, headers: dict | None, db_path: str) -> dict | None:
    # 任一开关开启时都执行检测（去广告依赖检测结果）；展示由调用方按开关控制。
    if not (settings.get("M3U8_AD_DETECT_ENABLED") or settings.get("M3U8_AD_FILTER_ENABLED")):
        return None
    if not _is_m3u8_url(url):
        return None
    ttl = int(settings.get("M3U8_AD_DETECT_CACHE_TTL") or 0)
    cache_key = _ad_cache_key(url)
    if ttl > 0:
        from . import db
        cached = db.get_cache(db_path, cache_key)
        if isinstance(cached, dict) and cached.get("url") == url:
            return cached
    try:
        result = await ad_filter.inspect_m3u8_ad(url, headers=headers, timeout=8.0)
    except Exception as exc:
        log.info("m3u8 广告检测失败：%s %s", url[:120], exc)
        return None
    if ttl > 0 and isinstance(result, dict):
        from . import db
        db.set_cache(db_path, cache_key, result, ttl)
    return result


def _clean_proxy_url(stream_token: str, url: str, headers: dict | None) -> str:
    params = {"src": url, "token": stream_token}
    path = f"/s/{stream_token}/proxy/m3u8.m3u8?{urlencode(params)}"
    base = str(getattr(config, "BASE_URL", "") or "").rstrip("/")
    if base:
        return base + path
    return path


# 上下部/前后篇等分片标题不参与整片时长比较，否则会把正常的两段片源误杀。
_PART_LABEL_RE = re.compile(
    r"(?:上部|下部|上集|下集|前篇|后篇|"
    r"[\(（]\s*[上下]\s*[\)）]|"
    r"\b(?:part|cd)\s*[12]\b)",
    re.IGNORECASE)
# 允许片源比 TMDB 片长略短（片头片尾、版本差异）；低于 60% 视为残缺。
_MIN_DURATION_RATIO = 0.6


def _runtime_seconds(meta: VideoMeta) -> float:
    """把 TMDB 的分钟数（"169"）或 "2h49m" / "2:49:00" 统一成秒。"""
    raw = str(getattr(meta, "runtime", "") or "").strip()
    if not raw:
        return 0.0
    if ":" in raw:
        return parse_duration(raw)
    hours = re.search(r"(\d+(?:\.\d+)?)\s*(?:h|hr|小时)", raw, re.IGNORECASE)
    minutes = re.search(r"(\d+(?:\.\d+)?)\s*(?:m|min|分钟|分)", raw, re.IGNORECASE)
    if hours or minutes:
        return ((float(hours.group(1)) * 3600 if hours else 0.0)
                + (float(minutes.group(1)) * 60 if minutes else 0.0))
    match = re.search(r"(\d+(?:\.\d+)?)", raw)
    return float(match.group(1)) * 60 if match else 0.0


def _drpys_duration_matches(link: dict, meta: VideoMeta, vtype: str) -> bool:
    """电影实际时长明显短于 TMDB 片长时视为残缺片源。

    只对电影生效；剧集按集取链，TMDB 的 runtime 不一定是单集时长。
    取不到实际时长或片长时放行，避免误杀。
    """
    if vtype != "movie":
        return True
    expected = _runtime_seconds(meta)
    if expected <= 0:
        return True
    check = link.get("check")
    if not isinstance(check, dict):
        return True
    actual = parse_duration((check.get("meta") or {}).get("duration"))
    if actual <= 0:
        return True
    label = f"{link.get('play_title') or ''} {link.get('title') or ''}"
    if _PART_LABEL_RE.search(label):
        return True
    return actual >= expected * _MIN_DURATION_RATIO


def parse_video_id(video_id: str) -> tuple[str, int | None, int | None]:
    """"tt1254207" 或 "tt1254207:1:2" → (imdb_id, season, episode)。"""
    parts = video_id.split(":")
    imdb_id = parts[0]
    season = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    episode = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
    return imdb_id, season, episode


class StreamService:
    def __init__(self, db_path: str = config.DB_PATH):
        self.db_path = db_path

    # ---- 主流程 ----

    async def get_streams(self, vtype: str, video_id: str,
                          user_id: str | None = None) -> tuple[list[dict], str]:
        """返回 (stremio stream 列表, 状态说明)。任何失败均返回列表不抛出。"""
        streams, status, _searching = await self.get_streams_with_progress(
            vtype, video_id, user_id=user_id)
        return streams, status

    async def get_streams_with_progress(
            self, vtype: str, video_id: str,
            user_id: str | None = None,
            stream_token: str | None = None) -> tuple[list[dict], str, bool]:
        """返回 (stream 列表, 状态说明, 是否仍在后台搜索)。

        第三项供 Stremio 路由在「部分结果」或「暂时没有结果」但后台任务
        仍在运行时，插入一条“正在搜索中，请稍后刷新”的提示流。
        """
        if not self._drpys_available():
            return [], "在线流媒体源未配置（管理员需启用 drpys 直链）", False
        imdb_id, season, episode = parse_video_id(video_id)
        meta = await fetch_meta(imdb_id, vtype, self.db_path)
        if meta is None or not meta.title:
            return [], f"TMDB 未收录 {video_id}", False
        streams, searching = await self._drpys_streams_with_state(
            meta, vtype, season, episode, stream_token=stream_token)
        if searching:
            if streams:
                status = (f"仍在搜索更多片源，已先返回 {len(streams)} 条在线直链，"
                          "请稍后刷新")
            else:
                status = "正在搜索中，请稍后刷新"
        elif not streams:
            status = f"未找到“{meta.title}”的可播放在线直链"
        else:
            status = f"已提供 {len(streams)} 条在线直链"
        return streams, status, searching

    # ---- drpys 直链 ----

    def _drpys_available(self) -> bool:
        """未配置 drpys 凭据时不产生任何外部请求。"""
        return bool(settings.get("DRPYS_ENABLED")
                    and settings.get("DRPYS_IN_STREMIO")
                    and settings.get("DRPYS_API_PWD"))

    @staticmethod
    def _drpys_task_key(meta: VideoMeta, vtype: str,
                        season: int | None, episode: int | None) -> str:
        return "|".join(str(value or "") for value in (
            getattr(meta, "imdb_id", ""), getattr(meta, "title", ""),
            vtype, season, episode, getattr(meta, "year", "")))

    def _shared_drpys_task(self, meta: VideoMeta, vtype: str,
                           season: int | None, episode: int | None,
                           keywords: list, params: dict) -> tuple[asyncio.Task, list]:
        """同一影片/集的取链任务去重共享，避免重复请求与两次冷启动。

        返回 (task, progress)；progress 会在每条直链通过可达性检查时被追加，
        客户端超时前可从里面取已确认可播的部分结果。
        """
        key = self._drpys_task_key(meta, vtype, season, episode)
        existing = _drpys_inflight.get(key)
        if existing is not None and not existing[0].done():
            return existing
        progress: list = []
        task = asyncio.create_task(
            PlayUrlService(self.db_path).search_many(
                keywords, progress=progress, **params))
        _drpys_inflight[key] = (task, progress)

        def _cleanup(finished: asyncio.Task, task_key: str = key) -> None:
            # 仅当字典里仍是这个任务时才移除，避免旧任务的回调误删后续新任务
            current = _drpys_inflight.get(task_key)
            if current is not None and current[0] is finished:
                _drpys_inflight.pop(task_key, None)
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                log.warning("后台 drpys 取链失败：%s", exc)

        task.add_done_callback(_cleanup)
        return task, progress

    @staticmethod
    def _drpys_episode_match(link: dict, season: int | None,
                             episode: int | None) -> bool:
        """剧集严格过滤：拿不到集号或集号冲突时不返回，避免播错集。

        play_title 是实际文件/播放项标题（网盘源经 push_agent 解析后即文件名），
        季集号最可靠；title 是分享/合集标题（如「风骚律师 第一季」实际可能含全季），
        仅作兜底。因此季/集号优先取 play_title 的解析结果，缺失时才回退到 title。
        """
        play = name_parser.parse(str(link.get("play_title") or ""))
        show = name_parser.parse(str(link.get("title") or ""))
        if episode is not None:
            actual = play.episode if play.episode is not None else show.episode
            if actual is None or actual != episode:
                return False
        if season is not None:
            actual = play.season if play.season is not None else show.season
            if actual is not None and actual != season:
                return False
        return True

    @staticmethod
    def _drpys_title_matches(link: dict, meta: VideoMeta) -> bool:
        """最后一道片名校验：即使命中旧缓存/上游换条目，也不播错剧。"""
        movie = str(link.get("title") or "")
        if not movie:
            return False
        names = [getattr(meta, "name_zh", None), getattr(meta, "title", None),
                 getattr(meta, "name_en", None)]
        return any(is_title_relevant(movie, str(name), meta.year)
                   for name in names if name)

    async def _drpys_streams(self, meta: VideoMeta, vtype: str,
                             season: int | None, episode: int | None,
                             stream_token: str | None = None) -> list[dict]:
        """用 TMDB 双语名取直链并转换为 Stremio Stream。"""
        streams, _searching = await self._drpys_streams_with_state(
            meta, vtype, season, episode, stream_token=stream_token)
        return streams

    async def _drpys_streams_with_state(
            self, meta: VideoMeta, vtype: str,
            season: int | None, episode: int | None,
            stream_token: str | None = None) -> tuple[list[dict], bool]:
        """同 _drpys_streams，额外返回后台取链任务是否仍在运行。

        第二项为 True 时，调用方（Stremio 路由）可以在结果顶部插入一条
        “正在搜索中，请稍后刷新”的提示流。
        """
        if not self._drpys_available():
            return [], False
        seen: set = set()
        keywords: list = []
        for value in (meta.name_zh, meta.title, meta.name_en):
            key = re.sub(r"\s+", "", str(value or "")).lower()
            if value and key and key not in seen:
                seen.add(key)
                keywords.append(value)
        want = max(1, int(settings.get("DRPYS_STREAM_LINKS")))
        do_check = bool(settings.get("DRPYS_CHECK"))
        # 剧集按季过滤后，一个季可能仍有 10~20+ 集；不能再按“每源 15 条”
        # 截断，否则长季/后面几季的剧集会永远取不到。电影维持原配额。
        series = vtype == "series"
        max_links = max(want * 3, 100) if series else want * 3
        # 覆盖优先：原先硬编码只取 3 个有效源，电影常因此丢掉能出链的源
        # （如网飞猫/茶杯狐）。放宽到 DRPYS_LIMIT，且至少 6 个，给排序靠后的
        # 网盘源（如盘搜[盘]）留出名额，别让它的高画质直链被前面几个在线源挤掉；
        # 上限 8 防止源太多拖长冷启动。配合镜像归并，结果条数不会失控。
        source_limit = min(max(6, int(settings.get("DRPYS_LIMIT"))), 8)
        ok_target = max(1, min(want, DRPYS_STREAM_OK_TARGET))
        params = dict(
            limit=source_limit,
            max_links=max_links,
            check=do_check,
            check_all=do_check,   # 逐条检查，避免同源抽样把 530 误判为通过
            only_ok=do_check,     # 只放行检查通过的链接（530/403/跳过一律排除）
            playable_only=True,   # magnet/push 等非 http(s) 源不占 Stremio 配额
            season=season if series else None,
            year=meta.year,
            episode=episode if series else None,
            ok_limit=ok_target,   # 只检查够用的条数，不为多余结果空等
        )
        task, progress = self._shared_drpys_task(meta, vtype, season, episode,
                                                 keywords[:2], params)
        searching = False
        try:
            # Stremio 的 addon 请求约 10s 超时，超过就直接显示“未找到流媒体”。
            # 先最多等 deadline；超时则立刻返回已经验证通过的部分直链，共享任务
            # 继续在后台跑完并写缓存，再次进入该影片即可秒回。
            result = await asyncio.wait_for(asyncio.shield(task),
                                            timeout=DRPYS_STREAM_DEADLINE)
        except asyncio.TimeoutError:
            # 超时前拿到的链接是并发完成的先后顺序，先按同样的质量规则排序，
            # 避免 Stremio 冷启动时把低画质/重复线路排在最前面；再归并镜像线路，
            # 免得「荐片」一次灌进十几条同内容链接刷屏。
            partial = collapse_mirrors(
                sort_links(list(progress), keywords[:2]), per_key=1)
            log.info("drpys 取链超过 %.1fs，先返回 %d 条已确认直链并后台继续：%s",
                     DRPYS_STREAM_DEADLINE, len(partial), meta.title)
            searching = not task.done()
            if not partial:
                return [], searching
            result = {"links": partial}
        except Exception as exc:
            log.warning("drpys 取链失败：%s", exc)
            return [], False
        candidates: list[tuple[str, dict]] = []
        seen_urls: set[str] = set()
        # search_many 会把中英文名两次搜索的结果合并，同一集可能又出现多条镜像
        # 线路（同源、同集、仅域名不同）。这里在最终成流前再归并一次。
        for link in collapse_mirrors(list(result.get("links") or []), per_key=1):
            url = str(link.get("url") or "")
            if not is_playable_url(url):
                continue
            if url in seen_urls:  # 多关键词并发时可能出现相同直链
                continue
            seen_urls.add(url)
            check = link.get("check")
            # 双层防御：即使上游只做了抽样检查或缓存命中，也不把失败链接交给播放器
            if do_check and (not isinstance(check, dict) or check.get("ok") is not True):
                continue
            if not self._drpys_title_matches(link, meta):
                continue
            if not _drpys_duration_matches(link, meta, vtype):
                continue
            if vtype == "series" and not self._drpys_episode_match(
                    link, season, episode):
                continue
            source = str(link.get("source") or "drpys")
            movie = str(link.get("title") or "")       # drpys 实际匹配到的片名
            play_title = str(link.get("play_title") or "")
            expected = str(meta.title or meta.name_zh or meta.name_en or "")
            lines = [f"drpys · {source}"]
            if movie:
                lines.append(f"影片：{movie}")
            # 同时展示期望片名，方便用户识别“搜错片”的流（中英文名均可能命中）
            if expected and expected.lower() != movie.lower():
                lines.append(f"TMDB：{expected}")
            if play_title and play_title != movie:
                lines.append(f"分集：{play_title}")
            if link.get("play_from"):
                lines.append(f"线路：{link['play_from']}")
            # 可达性只用于服务端过滤，不向用户展示（检查状态仍保留在 API 的 check 字段）
            meta_line = _drpys_meta_line(link)
            if meta_line:
                lines.append(meta_line)

            request_headers = link.get("headers") if isinstance(link.get("headers"), dict) else None
            ad_info = await _detect_m3u8_ad_cached(url, request_headers, self.db_path)
            ad_detected = bool(ad_info and ad_info.get("detected"))
            ad_conf = str((ad_info or {}).get("confidence") or "low")
            ad_removed = False
            clean_url = url
            detect_on = bool(settings.get("M3U8_AD_DETECT_ENABLED"))
            filter_on = bool(settings.get("M3U8_AD_FILTER_ENABLED"))
            if ad_detected:
                if detect_on:
                    lines.append("含广告")
                can_proxy_clean = bool(stream_token) and not (request_headers)
                if filter_on and ad_conf == "high" and can_proxy_clean:
                    clean_url = _clean_proxy_url(stream_token, url, request_headers)
                    ad_removed = True
                    lines.append("已为您去除广告")
                elif filter_on and ad_conf == "high" and request_headers:
                    if not detect_on:
                        lines.append("含广告")
                    lines.append("未去除广告（需特殊请求头）")
                elif filter_on and ad_conf != "high":
                    if not detect_on:
                        lines.append("含广告")
                    lines.append("未去除广告（置信度不足）")

            # 注意：Stremio core 用 serde 反序列化 Stream，其中 description 带
            # `alias = "title"`；两者同时出现会触发 duplicate field 错误，导致整个
            # streams 数组解析失败（客户端显示“未找到流媒体”）。Nuvio 等宽松解析
            # 的客户端不受影响，所以这里只保留 title（Torrentio 同款写法）。
            summary = movie or play_title
            if movie and play_title and play_title != movie:
                summary = f"{movie} · {play_title}"
            detail = "\n".join(lines[1:])   # 首行是源名，已由 name 展示
            title = f"{summary[:200]}\n{detail}" if summary else detail
            hints = {
                "notWebReady": True,
                "bingeGroup": f"drpys-{source}-{link.get('title') or ''}"[:120],
            }
            # Stremio 只要发现 behaviorHints.proxyHeaders 存在（哪怕 request 是空对象），
            # 就会把直链改写成 127.0.0.1:11470/proxy/d=... 走本地代理；而代理转发
            # 相对路径的 HLS（master → 变体、跨域分片）容易失败。源本身不要求任何
            # 请求头时不要发这个字段，让 Stremio 像 Nuvio 一样直接播放。
            if isinstance(request_headers, dict) and request_headers and not ad_removed:
                hints["proxyHeaders"] = {"request": request_headers}
            stream_name = f"drpys · {source}"[:80]
            if ad_removed:
                stream_name = f"drpys · {source} · 去广告"[:80]
            elif ad_detected and detect_on:
                stream_name = f"drpys · {source} · 含广告"[:80]
            candidates.append((source, {
                "url": clean_url,
                "name": stream_name,
                "title": title,
                "behaviorHints": hints,
            }))
        # 截断到 DRPYS_STREAM_LINKS 时先保证每个源至少留一条：4K影视 等源
        # 的标题缺少「蓝光/1080P」等关键词，质量排序常把它排到最后，若缓存里
        # 链接数超过上限，它就会整源消失，看起来像“源没启用/没结果”。
        # 先按源各取一条，再用剩余名额按原顺序补齐，最后仍按原顺序输出。
        if len(candidates) <= want:
            return [stream for _source, stream in candidates], searching
        selected: set[int] = set()
        sources: set[str] = set()
        for index, (source, _stream) in enumerate(candidates):
            if source in sources:
                continue
            sources.add(source)
            selected.add(index)
            if len(selected) >= want:
                break
        for index in range(len(candidates)):
            if len(selected) >= want:
                break
            selected.add(index)
        return [stream for index, (_source, stream) in enumerate(candidates)
                if index in selected], searching
