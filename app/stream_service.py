"""Stream 业务编排：IMDb ID → MetaProvider 元数据 → 网盘搜索 → 匹配 → Stremio Stream。"""
import asyncio
import json
import logging
import re

from . import config, db, settings
from .name_parser import parser as name_parser
from .meta import get_meta_provider
from .meta.base import VideoMeta
from .matcher import MovieMatcher, episode_of, parse
from .providers.base import CloudDriveProvider, CloudFile, ProviderAuthError, ProviderError
from .providers.quark import QuarkDriveProvider
from .play_urls.client import format_label, is_title_relevant
from .play_urls.service import PlayUrlService

# ---------- 向后兼容：模块级 fetch_meta 包装（测试 monkeypatch 依赖此符号） ----------
async def fetch_meta(source_id: str, vtype: str, db_path: str | None = None,
                     source_kind: str = "imdb") -> VideoMeta | None:
    return await get_meta_provider().fetch_meta(
        source_id, vtype, db_path, source_kind=source_kind)

log = logging.getLogger(__name__)

# Stremio/Nuvio 的 addon 请求默认约 10 秒超时，超时即显示“未找到流媒体”。
# drpys 取链在冷启动时可能超过该值，因此最多只等这么多秒就先返回；
# 同一影片的取链任务在后台共享并继续执行，完成后写入缓存供下次秒回。
DRPYS_STREAM_DEADLINE = 7.0
# key -> (task, progress)；progress 在检查通过时被并发追加，供超时前提前返回
_drpys_inflight: dict[str, tuple[asyncio.Task, list]] = {}

_STATUS_TEXT = {
    "PENDING": "等待执行",
    "SUBMITTING": "正在提交转存",
    "PROCESSING": "转存处理中",
    "COMPLETED": "转存完成",
    "FAILED": "转存失败",
    "EXPIRED": "任务超时或失效",
}


# drpys 直链可带的元数据（接口字段 + 可达性探测字段），按展示优先级排列
_DRPYS_META_LABELS = (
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


def _spec_emoji_line(info) -> str:
    """文件名规格 → Stremio 描述行（需求第 11 条）：
    🎬 分辨率/来源/编码 ✨ 附加（HDR/DV等） 🎧 音频 💬 字幕/语言。"""
    parts = []
    main = [v for v in (info.resolution, info.source, info.codec) if v]
    if main:
        parts.append("🎬 " + " · ".join(main))
    if info.extras:
        parts.append("✨ " + "/".join(info.extras))
    if info.audio:
        parts.append("🎧 " + "/".join(info.audio))
    sub = list(dict.fromkeys([*info.subtitle, *info.languages]))
    if sub:
        parts.append("💬 " + "/".join(sub))
    return " ".join(parts)


def parse_video_id(video_id: str) -> tuple[str, int | None, int | None]:
    """"tt1254207" 或 "tt1254207:1:2" → (imdb_id, season, episode)。"""
    parts = video_id.split(":")
    imdb_id = parts[0]
    season = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
    episode = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None
    return imdb_id, season, episode


class StreamService:
    def __init__(self, db_path: str = config.DB_PATH, threshold: float | None = None):
        self.db_path = db_path
        # 匹配阈值支持管理员在线修改（settings），未显式传参时运行时读取
        self.matcher = MovieMatcher(
            threshold=settings.get("MATCH_THRESHOLD") if threshold is None
            else threshold)

    # ---- Provider 管理 ----

    def create_provider(self, cookie: str,
                        user_id: str = "") -> CloudDriveProvider:
        return QuarkDriveProvider(cookie=cookie, db_path=self.db_path,
                                  user_id=user_id)

    # ---- 主流程 ----

    async def get_streams(self, vtype: str, video_id: str, cookie: str,
                          user_id: str | None = None) -> tuple[list[dict], str]:
        """返回 (stremio stream 列表, 状态说明)。任何失败均返回列表不抛出。

        cookie: 调用者自己绑定的网盘 Cookie（多用户隔离，必传）；
        user_id: 任务归属过滤（None 不过滤兼容旧调用；'' 仅全局任务）。
        TMDB key 由管理员统一配置（settings）。

        """
        return await self._get_streams_impl(vtype, video_id, cookie, user_id)

    async def _get_streams_impl(self, vtype: str, video_id: str, cookie: str,
                                user_id: str | None = None) -> tuple[list[dict], str]:
        imdb_id, season, episode = parse_video_id(video_id)
        if not cookie and not self._drpys_available():
            # 无 Cookie 且 drpys 不可用时，不做任何外部请求（TMDB/网盘都不查）
            return [], "未绑定网盘 Cookie，请在控制面板绑定"
        meta = await fetch_meta(imdb_id, vtype, self.db_path)
        if meta is None or not meta.title:
            return [], f"TMDB 未收录 {video_id}"
        if not cookie:
            # 无网盘 Cookie 时仍返回 drpys 直链；绑定引导由路由层附加
            streams, reason = await self._with_drpys(
                [], meta, vtype, season, episode, "未绑定网盘 Cookie，仅提供 drpys 直链")
            if not streams:
                reason = "未找到可播放的 drpys 直链；绑定网盘 Cookie 可搜索个人资源"
            return streams, reason
        provider = self.create_provider(cookie, user_id=user_id or "")
        try:
            return await self._streams_for(provider, meta, vtype, video_id,
                                           season, episode, user_id)
        except ProviderAuthError as e:
            log.error("网盘登录态失效: %s", e)
            return [], "网盘登录态失效，请在控制面板重新绑定 Cookie"
        except ProviderError as e:
            log.error("网盘接口错误: %s", e)
            return [], f"网盘接口错误: {e}"
        except Exception:
            log.exception("获取播放流时发生未预期错误")
            return [], "内部错误"
        finally:
            await provider.close()

    async def _streams_for(self, provider: CloudDriveProvider, meta: VideoMeta,
                           vtype: str, video_id: str,
                           season: int | None, episode: int | None,
                           user_id: str | None = None) -> tuple[list[dict], str]:
        imdb_id, _, _ = parse_video_id(video_id)
        uid = user_id or ""

        # —— 路径 3：网盘搜索 + 标题匹配（原有逻辑）——
        files = await self._search_all(provider, meta, video_id, user_id)
        if not files:
            reason = f"网盘未搜索到“{meta.title}”"
            result = self._with_guidance(vtype, video_id, reason, user_id)
            return await self._with_drpys(result, meta, vtype, season, episode, reason)
        best = self.matcher.best(files, meta, season, episode)
        if best is not None:
            resource = await provider.get_play_resource(best.file)
            db.upsert_file_index(self.db_path, user_id=uid,
                                 imdb_id=imdb_id, vtype=vtype,
                                 season=season, episode=episode,
                                 fid=best.file.fid, filename=best.file.name,
                                 source="matcher")
            return [self._to_stream(resource, best.reason)], best.reason

        # 路径 3b：fallback —— 置信度不足或同分争议 → 引导流
        cands = self.matcher.match(files, meta, season, episode)
        detail = "；".join(f"{c.file.name}({c.score})" for c in cands[:3]) or "无候选"
        reason = f"置信度不足，暂不返回流（候选: {detail}）"
        result = self._with_guidance(vtype, video_id, reason, user_id)
        return await self._with_drpys(result, meta, vtype, season, episode, reason)

    # ---- drpys 直链兜底（网盘未命中 / 置信度不足）----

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

    async def _with_drpys(self, guidance: list[dict], meta: VideoMeta,
                          vtype: str, season: int | None, episode: int | None,
                          reason: str) -> tuple[list[dict], str]:
        """把 drpys 直链插在引导流之前；失败/无匹配时完全不改变原结果。"""
        streams = await self._drpys_streams(meta, vtype, season, episode)
        if not streams:
            return guidance, reason
        return streams + guidance, f"{reason}；已附加 {len(streams)} 条 drpys 直链"

    @staticmethod
    def _drpys_episode_match(link: dict, season: int | None,
                             episode: int | None) -> bool:
        """剧集严格过滤：拿不到集号或集号冲突时不返回，避免播错集。"""
        names = [str(link.get("play_title") or ""), str(link.get("title") or "")]
        infos = [name_parser.parse(name) for name in names if name]
        if episode is not None:
            episodes = [info.episode for info in infos if info.episode is not None]
            if not episodes or any(value != episode for value in episodes):
                return False
        if season is not None:
            seasons = [info.season for info in infos if info.season is not None]
            if seasons and any(value != season for value in seasons):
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
                             season: int | None, episode: int | None) -> list[dict]:
        """用 TMDB 双语名取直链并转换为 Stremio Stream。"""
        if not self._drpys_available():
            return []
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
        params = dict(
            limit=min(max(1, int(settings.get("DRPYS_LIMIT"))), 3),
            max_links=max_links,
            check=do_check,
            check_all=do_check,   # 逐条检查，避免同源抽样把 530 误判为通过
            only_ok=do_check,     # 只放行检查通过的链接（530/403/跳过一律排除）
            playable_only=True,   # magnet/push 等非 http(s) 源不占 Stremio 配额
            season=season if series else None,
            year=meta.year,
            episode=episode if series else None,
            ok_limit=want,        # 只检查够用的条数，不为多余结果空等
        )
        task, progress = self._shared_drpys_task(meta, vtype, season, episode,
                                                 keywords[:2], params)
        try:
            # Stremio 的 addon 请求约 10s 超时，超过就直接显示“未找到流媒体”。
            # 先最多等 deadline；超时则立刻返回已经验证通过的部分直链，共享任务
            # 继续在后台跑完并写缓存，再次进入该影片即可秒回。
            result = await asyncio.wait_for(asyncio.shield(task),
                                            timeout=DRPYS_STREAM_DEADLINE)
        except asyncio.TimeoutError:
            partial = list(progress)
            log.info("drpys 取链超过 %.1fs，先返回 %d 条已确认直链并后台继续：%s",
                     DRPYS_STREAM_DEADLINE, len(partial), meta.title)
            if not partial:
                return []
            result = {"links": partial}
        except Exception as exc:
            log.warning("drpys 兜底取链失败：%s", exc)
            return []
        streams: list[dict] = []
        seen_urls: set[str] = set()
        for link in result.get("links", []):
            url = str(link.get("url") or "")
            if not url.lower().startswith(("http://", "https://")):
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
            # 注意：Stremio core 用 serde 反序列化 Stream，其中 description 带
            # `alias = "title"`；两者同时出现会触发 duplicate field 错误，导致整个
            # streams 数组解析失败（客户端显示“未找到流媒体”）。Nuvio 等宽松解析
            # 的客户端不受影响，所以这里只保留 title（Torrentio 同款写法）。
            summary = movie or play_title
            if movie and play_title and play_title != movie:
                summary = f"{movie} · {play_title}"
            detail = "\n".join(lines[1:])   # 首行是源名，已由 name 展示
            title = f"{summary[:200]}\n{detail}" if summary else detail
            streams.append({
                "url": url,
                "name": f"drpys · {source}"[:80],
                "title": title,
                "behaviorHints": {
                    "notWebReady": True,
                    "bingeGroup": f"drpys-{source}-{link.get('title') or ''}"[:120],
                    "proxyHeaders": {"request": link.get("headers") or {}},
                },
            })
            if len(streams) >= want:
                break
        return streams

    def _resolve_fid_from_tasks(self, vtype: str, imdb_id: str,
                                season: int | None, episode: int | None,
                                user_id: str | None) -> CloudFile | None:
        """从 COMPLETED 转存任务中直接解析 fid，完全不依赖网盘搜索结果。

        三种可靠来源（按优先级）：
        1. target_fid 非空 —— episode/picks 模式或整包单文件落盘（从 result_json
           尽量补齐文件名）
        2. whole/picks 模式下 result_json.files 清单 —— 按季集号匹配文件（覆盖
           "06.mkv" 等裸集数文件名标题匹配必失败的场景）
        3. result_json.name —— 整包任务的顶层目录名/主文件名（movie 场景）

        构造的 CloudFile 仅填 fid + name（get_play_resource 只需 fid），
        彻底绕开 `_search_all` 搜索不到规范名的问题。"""
        tasks = db.get_tasks_for_video(self.db_path, vtype, imdb_id,
                                       season, episode, user_id=user_id)
        for t in tasks:
            if t["status"] != "COMPLETED":
                continue
            # 预解析 result_json（多处使用）
            try:
                res = json.loads(t["result_json"]) if t["result_json"] else {}
            except ValueError:
                res = {}

            # 1) target_fid（最可靠，Worker 已写死）
            if t["target_fid"]:
                name = ""
                # 从 result_json 尽量补齐文件名 —— 整包清单 / result_json.name
                for entry in res.get("files") or []:
                    if entry.get("fid") == t["target_fid"]:
                        name = entry.get("name") or ""
                        break
                if not name:
                    name = res.get("name") or ""
                return CloudFile(fid=t["target_fid"],
                                 name=name, size=0, is_dir=False)
            # 2) result_json.files 清单 —— 整包任务按季集匹配
            if res.get("mode") in ("bulk", "picks") \
                    or t.get("mode") in ("whole", "picks") \
                    or "files" in res:
                for entry in res.get("files") or []:
                    name = entry.get("name") or ""
                    fid = entry.get("fid") or ""
                    if not fid:
                        continue
                    if episode is None:
                        return CloudFile(fid=fid, name=name, size=0, is_dir=False)
                    if episode_of(name) != episode:
                        continue
                    p = parse(name)
                    if season is not None and p.season is not None \
                            and p.season != season:
                        continue
                    return CloudFile(fid=fid, name=name, size=0, is_dir=False)
            # 3) result_json.name（整包顶层文件/目录名）
            name = res.get("name") or ""
            fid = res.get("fid") or ""
            if name and fid:
                return CloudFile(fid=fid, name=name, size=0, is_dir=False)
        return None

    async def _search_all(self, provider: CloudDriveProvider, meta: VideoMeta,
                          video_id: str, user_id: str | None = None) -> list[CloudFile]:
        """多关键词搜索网盘并按 fid 去重：TMDB 双语名（跨语言）
        + 已完成转存任务的定位文件名（转存文件名常与标题语言不一致）。"""
        imdb_id, season, episode = parse_video_id(video_id)
        # TMDB 双语名跨语言检索：中文名与外语名都参与（网盘文件命名语言不定）
        keywords = [meta.title, meta.name_zh, meta.name_en]
        for t in db.get_tasks_for_video(self.db_path, vtype=meta.type,
                                        imdb_id=imdb_id, season=season,
                                        episode=episode, user_id=user_id):
            if t["status"] != "COMPLETED" or not t["result_json"]:
                continue
            try:
                res = json.loads(t["result_json"]) or {}
            except ValueError:
                continue
            name = res.get("name") or ""
            if name:
                keywords.append(name)
            # 整包任务落盘清单：命中目标集数的文件名也参与检索（裸集数
            # 文件名如 06.mkv 搜不到标题，是裸集数场景唯一可搜的关键词）
            for entry in res.get("files") or []:
                fname = entry.get("name") or ""
                if fname and episode is not None \
                        and episode_of(fname) == episode:
                    keywords.append(fname)
        seen: dict[str, CloudFile] = {}
        for kw in dict.fromkeys(k for k in keywords if k):
            try:
                for f in await provider.search_files(kw):
                    seen.setdefault(f.fid, f)
            except ProviderError as e:
                log.warning("网盘搜索“%s”失败: %s", kw, e)
        return list(seen.values())

    def _with_guidance(self, vtype: str, video_id: str, reason: str,
                       user_id: str | None = None) -> list[dict]:
        """未命中时附加 externalUrl 引导流（Stremio 标准字段，点击在浏览器打开），
        不伪造播放流。已有转存任务时指向任务页并展示实时进度（阶段 4 播放闭环：
        转存完成后用户在 Stremio 重新刷新片源即可命中播放）。"""
        if not config.BASE_URL:
            return []
        url = f"{config.BASE_URL}/search?vtype={vtype}&id={video_id}"
        extra = "。点击打开候选资源页，选择资源后转存到网盘。"
        imdb_id, season, episode = parse_video_id(video_id)
        tasks = db.get_tasks_for_video(self.db_path, vtype, imdb_id, season,
                                       episode, user_id=user_id)
        if tasks:
            t = tasks[0]
            url = f"{config.BASE_URL}/task/{t['id']}"
            st = _STATUS_TEXT.get(t["status"], t["status"])
            if t["status"] in ("PENDING", "SUBMITTING", "PROCESSING"):
                extra = f"。该影片已有转存任务（{st}），完成后在 Stremio 重新刷新即可播放。"
            elif t["status"] == "COMPLETED":
                extra = "。转存已完成但文件名未能匹配播放，点击查看任务详情。"
            else:
                extra = f"。此前转存任务{st}，点击重新选择资源。"
        return [{
            "name": f"{config.ADDON_NAME}\n外部搜索",
            # 只发 title（不要同时发 description），原因见 _drpys_streams 注释
            "title": f"未在网盘找到匹配，点击查看候选资源或转存进度\n{reason}{extra}",
            "externalUrl": url,
        }]

    def _to_stream(self, resource, reason: str) -> dict:
        info = name_parser.parse(resource.filename)
        quality = info.resolution or ""
        hints = {
            "notWebReady": True,  # 客户端直连 CDN，需携带请求头（Web 端不支持）
            "bingeGroup": f"{resource.source_name}-{info.title or 'video'}",
            "filename": resource.filename,
            "videoSize": resource.video_size,
            "proxyHeaders": {"request": resource.headers},
        }
        spec_line = _spec_emoji_line(info)
        desc = f"{reason}\n{spec_line}\n{resource.filename}" if spec_line \
            else f"{reason}\n{resource.filename}"
        print(f"url: {resource.url}, name: {resource.filename}")
        return {
            "url": resource.url,
            "name": f"{resource.source_name}\n{quality}".rstrip(),
            # 只发 title（不要同时发 description），原因见 _drpys_streams 注释
            "title": desc,
            "behaviorHints": hints,
        }
