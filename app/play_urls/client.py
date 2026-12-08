"""drpys 直链取链的底层客户端：移植 drpys 脚本的解析逻辑并改为异步 httpx。

调用链与脚本一致：/config → /api/<源>?wd=... → ac=detail → flag/play。
只保留 parse=0 的直链；请求头按 搜索响应 → 详情 vod → 播放响应 合并（后者覆盖前者）。
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import random
import re
import socket
import struct
import time
import unicodedata
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

from ..name_parser import parser as name_parser
from .models import DirectPlayLink

log = logging.getLogger(__name__)


class PlayUrlError(RuntimeError):
    """drpys 接口调用失败；保留 status/body/data 供调用方区分错误。"""

    def __init__(self, message, status=None, body="", data=None):
        super().__init__(message)
        self.status = status
        self.body = body
        self.data = data


# ---------- 通用小工具 ----------

def safe_url(url: str) -> str:
    """去掉 query，避免日志里泄漏 pwd / api_key。"""
    parts = urlsplit(url or "")
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", parts.fragment))


def with_params(url: str, **params) -> str:
    """在已有 query（通常已带 pwd）上合并参数。"""
    parts = urlsplit(url)
    pairs = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k not in params]
    pairs.extend((k, str(v)) for k, v in params.items())
    # 中文源名在路径里必须先转义；保留已有的 % 转义
    path = quote(parts.path, safe="/%")
    return urlunsplit((parts.scheme, parts.netloc, path, urlencode(pairs), parts.fragment))


def normalize_headers(value) -> dict:
    """把 header / headers 字段统一成 dict，兼容 JSON 字符串。"""
    if not value:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {"原始值": value}
        if isinstance(parsed, dict):
            return parsed
        return {"原始值": value}
    return {"原始值": str(value)}


def extract_headers(*values) -> dict:
    """按传入顺序合并请求头，后者覆盖前者。"""
    merged: dict = {}
    for value in values:
        if isinstance(value, dict):
            merged.update(value)
        elif value:
            merged.update(normalize_headers(value))
    return merged


def split_values(values, lower: bool = False) -> list:
    if isinstance(values, str):
        values = [values]
    result: list = []
    for raw in values or []:
        for item in str(raw).split(","):
            item = item.strip()
            if lower:
                item = item.lower()
            if item and item not in result:
                result.append(item)
    return result


def parse_sources(values) -> list:
    """--source 语义：源名/接口中包含关键词（小写）。"""
    return split_values(values, lower=True)


def parse_subs(values) -> list:
    """订阅码区分大小写，可用逗号/斜杠分隔。"""
    if isinstance(values, str):
        values = [values]
    result: list = []
    for raw in values or []:
        for item in re.split(r"[,/]", str(raw)):
            item = item.strip()
            if item and item not in result:
                result.append(item)
    return result


def normalize_extend(ext) -> str:
    """把 /config 的 ext 转成 API 的 extend 查询值；对象必须序列化为 JSON。"""
    if isinstance(ext, (dict, list)):
        return json.dumps(ext, ensure_ascii=False)
    return str(ext or "")


def is_direct_link(item: dict) -> bool:
    """必须有 url 且 parse 不为 1（需要二次解析的结果不算直链）。"""
    if not item or not item.get("url"):
        return False
    parse = item.get("parse", 0)
    if parse is None or parse is False:
        return True
    if isinstance(parse, str):
        return parse.strip().lower() in ("", "0", "false", "no")
    return parse == 0


def is_playable_url(url) -> bool:
    """Stremio/浏览器可直接播放的链接只接受 http(s)。

    drpys 源偶尔返回 magnet:/push:// 等地址，脚本 API 仍原样输出；
    但播放器用不了，兜底取链时要尽早排除，避免占用源配额和链接配额。
    另外部分源把「在线播放网页」也标成 parse=0（如 *.html），Stremio
    无法直接播放，提前按后缀排除；真正的 HLS 代理链可能是 .php 或无后缀，
    不能一刀切，交给可达性检查按 Content-Type 判定。
    """
    value = str(url or "").strip().lower()
    if not value.startswith(("http://", "https://")):
        return False
    path = urlsplit(value).path
    return not path.endswith((".html", ".htm", ".shtml", ".xhtml"))


_HTML_CONTENT_TYPES = ("text/html", "application/xhtml+xml")


def looks_like_webpage(url: str, content_type) -> bool:
    """是否为网页而不是媒体：HTML Content-Type，或明显的网页后缀。"""
    ctype = str(content_type or "").split(";", 1)[0].strip().lower()
    if ctype in _HTML_CONTENT_TYPES:
        return True
    path = urlsplit(str(url or "")).path.lower()
    return path.endswith((".html", ".htm", ".shtml", ".xhtml"))


# 清晰度/画质排序：数字分辨率最可靠，其次蓝光/超清/高清等中文备注。
_QUALITY_4K_RE = re.compile(r"(?:2160p|3840x2160|\b4k\b|\buhd\b)", re.IGNORECASE)
_QUALITY_1080_RE = re.compile(r"(?:1080[pi]?|1920x1080)", re.IGNORECASE)
_QUALITY_720_RE = re.compile(r"(?:720p?|1280x720)", re.IGNORECASE)
_QUALITY_SD_RE = re.compile(r"(?:576p?|480p?|360p?|640x360)", re.IGNORECASE)
_QUALITY_BLURAY_RE = re.compile(r"(?:蓝光|blu-?ray|remux)", re.IGNORECASE)
_QUALITY_HD_RE = re.compile(r"(?:超清|高清|\bhd\b)", re.IGNORECASE)
# 枪版/抢先版画质最差，即使标题里同时带「高清」也应排在正常片源之后。
_QUALITY_CAM_RE = re.compile(
    r"(?:枪版|抢版|抢先版|影院版|偷拍|"
    r"\b(?:cam|hdcam|ts|hdts|tc|hdtc)\b)", re.IGNORECASE)


def quality_score(*values) -> int:
    """从标题/线路/元数据估算画质，数值越大越好；未知返回 0，枪版返回 -1。"""
    text = " ".join(str(value or "") for value in values)
    if _QUALITY_CAM_RE.search(text):
        return -1
    if _QUALITY_4K_RE.search(text):
        return 5
    if _QUALITY_1080_RE.search(text):
        return 4
    if _QUALITY_BLURAY_RE.search(text):
        return 4
    if _QUALITY_720_RE.search(text):
        return 3
    if _QUALITY_HD_RE.search(text):
        return 3
    if _QUALITY_SD_RE.search(text):
        return 2
    return 0


_RESOLUTION_RE = re.compile(r"(\d{2,5})\s*[x×]\s*(\d{2,5})", re.IGNORECASE)


def quality_from_resolution(value) -> int | None:
    """把 HLS master 的 RESOLUTION（如 1920x1080）转成画质档。

    这是播放列表声明的真实分辨率，优先于标题里的「4K/蓝光/高清」等文字。
    无法解析时返回 None，调用方继续使用 quality_score 的文字评分。
    """
    match = _RESOLUTION_RE.search(str(value or ""))
    if not match:
        return None
    width, height = int(match.group(1)), int(match.group(2))
    # 宽银幕影片常是 1920x800、1440x1080 这类非 16:9 分辨率；
    # 按 16:9 折算等效高度，避免把 1080p 宽银幕误判成 720p。
    effective_height = max(height, round(width * 9 / 16))
    if effective_height >= 2000:
        return 5          # 2160p / 4K
    if effective_height >= 1000:
        return 4          # 1080p / 1440p
    if effective_height >= 700:
        return 3          # 720p
    if effective_height >= 300:
        return 2          # 480p / 360p
    if effective_height > 0:
        return 1          # 240p 及以下
    return None


_EXTRA_FEATURE_RE = re.compile(
    r"(?:预告|花絮|片花|特辑|幕后|采访|彩蛋|解说|制作特辑)")


def is_extra_feature(title) -> bool:
    """播放项是否为预告/花絮等非正片内容；这类链接不应占用流配额。"""
    return bool(_EXTRA_FEATURE_RE.search(str(title or "")))


def _link_field(link, name: str, default=""):
    """同时读取 dict 与 DirectPlayLink 对象字段（取链流程两处都会归并链接）。"""
    if isinstance(link, dict):
        value = link.get(name)
    else:
        value = getattr(link, name, None)
    return default if value is None else value


def _normalized_label(text) -> str:
    """归一化片名/分集名用于镜像归并：统一标点、中文数字并去掉集号前导零。

    「第01集」「第1集」「01」这类只是写法不同，归并后视为同一集；末尾的
    「修正/修复(版)」是同一集的重发标记，也一并去掉，避免同一集被拆成两条。
    """
    value = normalize_title(text)
    value = re.sub(r"(?<=第)0+(\d)", r"\1", value)
    return re.sub(r"(?:修正|修复)版?$", "", value)


def mirror_key(link) -> tuple:
    """同一影片/集在不同镜像 CDN 上的重复链接归并键。

    在线源（如「荐片」）常为同一集返回十几条内容完全相同、只有域名不同的
    线路，其 play_from 多为「极速蓝光/高速蓝光/高清线路1/LZ线路」这类营销名，
    并非真实画质；若按 play_from 各留一条，同源同集仍会残留 3~4 条。因此按
    「同一源 + 同一片名 + 同一分集/版本名 + 粗画质档」归并：分集名保留（电影
    的版本名如「HD中字/HD国语」也保留，不同配音/字幕版本各自成键），画质档
    只有 4K/UHD 单独分档，其余（1080p/720p/未知）合成一档，这样既消掉纯镜像
    CDN 刷屏，又不会把真 4K 与同集 1080p 合并。
    """
    title = _normalized_label(_link_field(link, "title"))
    play_title = _normalized_label(_link_field(link, "play_title"))
    play_from = str(_link_field(link, "play_from"))
    band = "4k" if quality_score(play_from, title, play_title) >= 5 else "hd"
    source = str(_link_field(link, "source"))
    if not source:
        # 没有来源信息时无法判断两条链接是否只是镜像域名不同，用完整地址兜底，
        # 避免把同一来源下两条真正不同的视频误并成一条。
        return (source, title, play_title, band, str(_link_field(link, "url")))
    return (source, title, play_title, band)


def _link_host(link) -> str:
    """取链接主机名，用于镜像归并时优先保留不同 CDN。"""
    url = str(_link_field(link, "url"))
    try:
        return urlsplit(url).hostname or url
    except Exception:
        return url


def collapse_mirrors(links: list, per_key: int = 1,
                     distinct_host: bool = False) -> list:
    """把同一影片/集的镜像线路归并成每个归并键最多 per_key 条。

    调用方通常已按播放顺序（可播/高画质优先）排好序，这里保留靠前的若干条。
    per_key<=0 表示不归并。

    distinct_host=True 时，同一归并键下优先保留不同 CDN 主机：取链阶段用它
    留几条做可达性检查，避免「荐片」把同一键的前几条都指向同一个失效域名，
    而把真正能播的其它 CDN 线路挡在外面。
    """
    if per_key <= 0:
        return list(links)
    counts: dict = {}
    hosts: dict = {}
    kept: list = []
    for link in links:
        key = mirror_key(link)
        if counts.get(key, 0) >= per_key:
            continue
        host = _link_host(link) if distinct_host else ""
        if distinct_host:
            seen = hosts.setdefault(key, set())
            if host in seen:
                continue
            seen.add(host)
        counts[key] = counts.get(key, 0) + 1
        kept.append(link)
    return kept


def format_score(url: str, label: str = "") -> int:
    """播放格式优先级：HLS > 常见视频容器 > DASH/未知。"""
    path = str(url or "").lower().split("?", 1)[0]
    text = f"{path} {str(label or '').lower()}"
    if ".m3u8" in text or "mpegurl" in text:
        return 3
    if any(ext in text for ext in (".mp4", ".m4v", ".mkv", ".webm", ".flv")):
        return 2
    if ".mpd" in text or "dash" in text:
        return 1
    return 0



# ---------- 播放响应 → 播放直链 ----------

# 网盘源（夸克等）的播放响应里会同时给出直链和 /mediaProxy 中转线路；
# 中转线路让视频字节经过 drpys，这里只取不经过服务器的直链。
_MEDIA_PROXY_MARK = "/mediaproxy"
_PUSH_PREFIX = "push://"
_DIRECT_LINE_RE = re.compile(r"(?:无限|原画|4k|uhd|蓝光)", re.IGNORECASE)

# 百度等网盘源除 CDN 直链外还会附一条「本机代理」线路（mediaGo 的
# http://127.0.0.1:7777/），只在跑代理的客户端本机有效，服务器/其它客户端都用不了，
# 必须当代理线路一样剔除。
_LOCAL_PLAYBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "0.0.0.0"})

# 网盘 CDN 直链主机标记：这些是带签名的临时直链（夸克约 1 天、百度 expires=8h），
# 命中时缓存要按短 TTL 处理，否则签名过期后会给客户端返回死链。
_NETDISK_CDN_MARKS = (
    "drive.quark.cn", "pcs.baidu.com", "baidupcs.com",
    "aliyundrive.com", "alipan.com", "123pan.com", "123684.com",
)


def _is_local_playback_url(url: str) -> bool:
    """是否为指向本机的播放代理地址（如 mediaGo 的 127.0.0.1:7777）。"""
    try:
        host = (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOCAL_PLAYBACK_HOSTS


def is_netdisk_link(link: dict) -> bool:
    """直链是否来自网盘（带签名、有时效），用于缩短缓存 TTL。

    夸克线路带 ``header.Cookie``；百度线路没有 Cookie，只有 ``netdisk`` UA 且主机为
    百度 pcs。两者都不应长期缓存，避免签名过期后返回死链。
    """
    if not isinstance(link, dict):
        return False
    url = str(link.get("url") or "").lower()
    if any(mark in url for mark in _NETDISK_CDN_MARKS):
        return True
    headers = link.get("headers") or {}
    if not isinstance(headers, dict):
        return False
    for key, value in headers.items():
        name = str(key).lower()
        if name == "cookie" and str(value).strip():
            return True
        if name == "user-agent" and str(value).lower().startswith("netdisk"):
            return True
    return False

# push_agent 在服务端拉取网盘文件列表、换取带签名的 CDN 直链常需 7s 以上，
# 远慢于普通搜索请求；若沿用 DRPYS_TIMEOUT（用户常设 5s）会整批超时失败。
# 给 push 解析单独放宽即可：取链在 Stremio 超时后仍在后台继续，慢一点没关系。
PUSH_RESOLVE_TIMEOUT = 20.0
# push_agent（网盘解析）的并发数：并发解析多个分享会被百度/夸克限流、返回空文件
# 列表，导致本该成功的候选拿不到直链。串行（1）实测最稳；调大反而更差，因为
# 网盘对“同时解析”很敏感。代价是多分享时更慢（受 Stremio 约 9s 取链预算约束）。
PUSH_CONCURRENCY = 1


def strip_url_fragment(url: str) -> str:
    """去掉播放器提示片段（如 #isVideo=true##fastPlayMode##threads=20#）。

    夸克 CDN 带上 #isVideo 之类的片段会返回 403，请求前必须去掉。
    """
    return str(url or "").split("#", 1)[0].strip()


def iter_played_urls(value) -> list:
    """把播放响应的 url 字段拆成 (线路名, 原始地址) 列表。

    drpys 常见格式是扁平数组 ``[名称, 地址, 名称, 地址, ...]``；也有单字符串、
    纯地址数组或 ``[{name, url}]`` 对象数组，这里统一处理。
    """
    result: list = []
    if isinstance(value, str):
        text = value.strip()
        if text:
            result.append(("", text))
        return result
    if not isinstance(value, (list, tuple)):
        return result
    pending = ""
    for item in value:
        if isinstance(item, dict):
            url = str(item.get("url") or "").strip()
            if url:
                result.append((str(item.get("name") or item.get("title") or ""),
                               url))
            continue
        text = str(item or "").strip()
        if not text:
            continue
        if text.lower().startswith(("http://", "https://", "push://")):
            result.append((pending, text))
            pending = ""
        else:
            pending = text
    return result


def pick_direct_url(played: dict) -> tuple | None:
    """从播放响应里挑一条不经服务器中转的可播放直链。

    排除两类「中转」线路：drpys 的 ``/mediaProxy`` 代理，以及客户端本机代理
    （百度源的 ``127.0.0.1:7777``）。返回 (线路名, 地址)；没有可用直链时返回 None。
    """
    if not isinstance(played, dict):
        return None
    candidates: list = []
    for label, raw in iter_played_urls(played.get("url")):
        url = strip_url_fragment(raw)
        if not is_playable_url(url) or _MEDIA_PROXY_MARK in url.lower() \
                or _is_local_playback_url(url):
            continue
        candidates.append((label, url))
    if not candidates:
        return None

    def score(pair):
        label, url = pair
        return (1 if _DIRECT_LINE_RE.search(label) else 0,
                format_score(url, label))

    return max(candidates, key=score)


def push_share_url(played: dict) -> str:
    """播放响应若返回 push://<分享链接>，取出其中的分享链接。"""
    if not isinstance(played, dict):
        return ""
    for _label, raw in iter_played_urls(played.get("url")):
        text = str(raw or "").strip()
        if text.lower().startswith(_PUSH_PREFIX):
            return text[len(_PUSH_PREFIX):].strip()
    return ""


def raw_played_url(played: dict) -> str:
    """播放响应的原始地址（不做可播性过滤）。

    非 Stremio 的 API 调用仍保留 magnet: 等地址，交给 playable_only 再过滤；
    但本机代理线（如百度源的 127.0.0.1:7777）在本机以外都用不了，直接跳过。
    """
    if not isinstance(played, dict):
        return ""
    value = played.get("url")
    if isinstance(value, str):
        text = value.strip()
        return "" if _is_local_playback_url(text) else text
    for _label, raw in iter_played_urls(value):
        text = raw.strip()
        if text and not _is_local_playback_url(text):
            return text
    return ""


async def _resolve_push_played(client: httpx.AsyncClient, push_api: str,
                               push_extend: str, share_url: str, timeout: float,
                               episode: int | None = None,
                               season: int | None = None,
                               lock: "asyncio.Semaphore | None" = None):
    """push:// 分享链接 → push_agent 详情 → 播放。

    网盘分享常是整部剧/多季合集，播放项标题带 SxxExx；episode/season 非空时
    只挑目标集，避免“要第 5 季却拿到第 1 季第 1 集”这类错集。

    lock 非空时串行化 push_agent 调用：百度/夸克在并发解析多个分享时会被限流，
    返回空文件列表导致本该成功的候选拿不到直链。按搜索串行即可显著提高成功率。

    返回 (线路, 标题, 播放ID, 播放响应)；失败返回 None。
    """
    if lock is None:
        return await _push_played(client, push_api, push_extend, share_url,
                                  timeout, episode, season)
    async with lock:
        return await _push_played(client, push_api, push_extend, share_url,
                                  timeout, episode, season)


async def _push_played(client: httpx.AsyncClient, push_api: str,
                       push_extend: str, share_url: str, timeout: float,
                       episode: int | None = None,
                       season: int | None = None):
    if not push_api or not share_url.startswith(("http://", "https://")):
        return None
    resolve_timeout = max(timeout, PUSH_RESOLVE_TIMEOUT)
    try:
        detail = await http_json(
            client, api_url(push_api, push_extend, ac="vod", ids=share_url),
            timeout=resolve_timeout)
    except Exception as exc:
        log.info("push_agent 解析分享失败：%s", exc)
        return None
    vod_list = detail.get("list") if isinstance(detail, dict) else None
    vod = vod_list[0] if isinstance(vod_list, list) and vod_list else {}
    if not isinstance(vod, dict):
        return None
    for flag, play_title, play_id in parse_play_items(vod):
        if is_extra_feature(play_title):
            continue
        info = name_parser.parse(str(play_title or ""))
        if episode is not None and info.episode != episode:
            continue
        # 只有文件标题里真的带季号且与目标不符时才排除；无法解析季号时放行，
        # 避免把 IMDb 单集命名不规范但确实是目标集的链接误杀。
        if season is not None and info.season is not None \
                and info.season != season:
            continue
        try:
            played = await http_json(
                client, api_url(push_api, push_extend, flag=flag, play=play_id),
                timeout=resolve_timeout)
        except Exception as exc:
            log.info("push_agent 播放解析失败：%s", exc)
            continue
        if isinstance(played, dict) and pick_direct_url(played):
            return flag, play_title, play_id, played
    return None


def api_url(api: str, extend: str = "", **params) -> str:
    """给 drpys API 加参数；模板源的 ext 必须作为 extend 回传。"""
    if extend:
        params.setdefault("extend", extend)
    return with_params(api, **params)


# ---------- 影片元数据（尽力提取，拿不到就留空） ----------

# 原始 MIME 对用户不可读，映射成常见容器/协议名；未知类型不展示
_MIME_LABELS = {
    "application/vnd.apple.mpegurl": "M3U8",
    "application/x-mpegurl": "M3U8",
    "audio/mpegurl": "M3U8",
    "audio/x-mpegurl": "M3U8",
    "video/mp4": "MP4",
    "video/x-flv": "FLV",
    "video/x-matroska": "MKV",
    "video/webm": "WebM",
}


def format_label(content_type) -> str:
    """把 Content-Type 转成用户能懂的格式名；未知值返回空串。"""
    value = str(content_type or "").split(";", 1)[0].strip().lower()
    return _MIME_LABELS.get(value, "")


# drpys 各源字段命名不统一，这里按语义归并为固定键
_API_META_KEYS = {
    "vod_remarks": "quality", "quality": "quality", "resolution": "quality",
    "format": "quality", "vod_format": "quality",
    "vod_duration": "duration", "duration": "duration",
    "vod_size": "size", "size": "size", "filesize": "size",
    "vod_year": "year", "year": "year",
    "vod_area": "area", "area": "area",
    "vod_type": "type", "type": "type",
    "vod_lang": "language", "language": "language",
}


def format_size(num) -> str:
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(num)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{int(value)}B" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}TB"


def format_duration(seconds) -> str:
    try:
        total = int(round(float(seconds)))
    except (TypeError, ValueError):
        return str(seconds or "")
    if total <= 0:
        return ""
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


_SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2,
               "GB": 1024 ** 3, "TB": 1024 ** 4}


def parse_size(text) -> float:
    """把「约 2.6GB」解析成字节数；无法解析返回 0（排序时排在有值之后）。"""
    match = re.search(r"([\d.]+)\s*(B|KB|MB|GB|TB)\b",
                      str(text or ""), re.IGNORECASE)
    if not match:
        return 0
    try:
        return float(match.group(1)) * _SIZE_UNITS[match.group(2).upper()]
    except (ValueError, KeyError):
        return 0


def parse_duration(text) -> float:
    """把「2:45:36」/「45:30」/「3600」解析成秒；无法解析返回 0。"""
    value = str(text or "").strip()
    if not value:
        return 0
    if ":" in value:
        total = 0.0
        try:
            for part in value.split(":"):
                total = total * 60 + float(part)
        except ValueError:
            return 0
        return total
    try:
        return float(value)
    except ValueError:
        return 0


# vod_remarks 里常见的非画质内容：上映日期、更新到第 N 集、全 N 集等。
_NON_QUALITY_REMARK_RE = re.compile(
    r"(?:\d{4}[-/.]\d{1,2}[-/.]\d{1,2}|"
    r"第\s*\d+\s*集|全\s*(?:\d+|[一二两三四五六七八九十]+)\s*集|"
    r"更新至\s*\d*|连载至\s*\d*|共\s*\d+\s*集|集全|已完结)")


def extract_api_meta(*sources) -> dict:
    """从 drpys 详情 vod / 播放响应中提取元数据；只收短标量，避免整段简介污染展示。"""
    result: dict = {}
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key, label in _API_META_KEYS.items():
            if label in result:
                continue
            value = src.get(key)
            if isinstance(value, bool) or not isinstance(value, (str, int, float)):
                continue
            text = str(value).strip()
            if not text or len(text) > 100:
                continue
            if label == "duration":
                text = text if any(c in text for c in ":时分") else format_duration(text)
            if label == "quality" and _NON_QUALITY_REMARK_RE.search(text):
                continue  # 上游常把上映日期/更新集数塞进 vod_remarks，不是清晰度
            result[label] = text
    return result


# ---------- 标题相关性（与脚本保持一致） ----------

_TITLE_NOISE_RE = re.compile(r"[\s:：·・\-—_（）()\[\]【】{},，.。!！?？'\"…]+")
_CN_NUMERALS = {
    "零": "0", "〇": "0", "一": "1", "二": "2", "两": "2", "三": "3", "四": "4",
    "五": "5", "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
}


def normalize_title(text: str) -> str:
    """NFKC + 去标点空白 + 第X季/部/集中文数字转阿拉伯数字。"""
    value = unicodedata.normalize("NFKC", str(text or "")).lower()
    value = _TITLE_NOISE_RE.sub("", value)

    def replace_numeral(match):
        numeral = match.group(1)
        return "第" + _CN_NUMERALS.get(numeral, numeral) + match.group(2)

    return re.sub(r"第([零〇一二两三四五六七八九十]+)([季部集篇])", replace_numeral, value)


def title_score(title: str, keyword: str) -> int:
    """完全相等 > 前缀匹配 > 包含 > 其他。"""
    text = normalize_title(title)
    word = normalize_title(keyword)
    if not word:
        return 3
    if text == word:
        return 0
    if text.startswith(word):
        return 1
    if word in text:
        return 2
    return 3


# drpys 搜索会把「包含关键词」的一切条目都返回：衍生剧、新闻、同季别的剧、
# 甚至把关键词塞在方括号里的推荐位。title_score 只适合排序，不能当相关性判断。
_BRACKET_SEGMENT_RE = re.compile(r"[【\[(（]([^】\])）)]{1,80})[】\])）]")
# 片名之后的合法尾巴：季/集标记、年份、清晰度/编码/字幕等规格词。
# 注意归一化后标点已去除（如 web-dl → webdl、ddp5.1 → ddp51）。
_ALLOWED_SUFFIX_RE = re.compile(
    r"(?:第?\d+(?:[-~至]\d+)?季|全(?:[一二两三四五六七八九十]+|\d*?)季|"
    r"第?\d+部|第?\d+集全?|全(?:[一二两三四五六七八九十]+|\d+)?集|"
    r"(?:s|season)\d+(?:e\d+)?|e\d+|ep\d+|\d+x\d+|"
    r"(?:19|20)\d{2}|\d{3,4}p|4k|hdr\d*|dovi?|\d+bit|60fps|120fps|"
    r"webdl|webrip|bluray|remux|bdrip|hdtv|dvdrip|"
    r"x26[45]|h26[45]|hevc|avc|av1|xvid|"
    r"ddp?\d*|dd\d*|truehd|atmos|dts\d*|aac|ac3|flac|opus|"
    r"chseng|chs|cht|中文字幕|中英双字|中英字幕|双语字幕|中字|简中|繁中|"
    r"国语|粤语|内嵌|完整版|全集|合集)",
    re.IGNORECASE)
# 只有真正的多季合集才允许在没有明确目标季时兜底。
_PACK_RANGE_RE = re.compile(
    r"(?:\d+\s*[-~至]\s*\d+\s*季|第?\d+\s*[-~至]\s*\d+\s*季|"
    r"s\d+\s*[-~]\s*s?\d+|全(?:[一二两三四五六七八九十]+|\d+)?季|全季)")


# 片头常见的分类前缀（如「动画：瑞克和莫蒂」），不是片名的一部分。
_LEADING_CATEGORY_RE = re.compile(
    r"^\s*(?:动画片|动画|动漫|美漫|国漫|日漫|美剧|日剧|韩剧|欧美剧|国产剧|"
    r"港剧|台剧|泰剧|短剧|电视剧|电影|纪录片|综艺)\s*[:：]\s*")


def _base_title(title: str) -> str:
    """去掉方括号推荐位后的主标题；如「暗黑第1季 [怪奇物语]」只留「暗黑第1季」。"""
    value = _LEADING_CATEGORY_RE.sub("", str(title or ""))
    return _BRACKET_SEGMENT_RE.sub(" ", value)


def is_title_relevant(title: str, keyword: str, year: int | None = None) -> bool:
    """严格判断片名是否就是目标影片：主标题必须以关键词开头，且尾巴只能是规格词。

    与 title_score 的区别：这里不接受「暗黑第1季 [怪奇物语]」这类把关键词塞在
    方括号里的推荐位，也不接受「怪奇物语：1985故事集」这类同前缀衍生剧。
    year 非空时，标题里自带的其它年份也直接否决（1985 ≠ 2016）。
    """
    word = normalize_title(keyword)
    if not word:
        return True
    text = normalize_title(_base_title(title))
    if not text:
        return False
    if text != word and not text.startswith(word):
        return False
    if year is not None:
        parsed_year = name_parser.parse(str(title or "")).year
        # 只否决比目标更早的年份：剧集「第 N 季 (20xx)」里的年份是该季的播出年，
        # 晚于首播年是正常的（如 2013 首播、第九季 2026）；而 1985 对 2016 这类
        # 更早的年份往往是同名前作/衍生剧，仍要否决。
        if parsed_year and parsed_year < year:
            return False
    suffix = text[len(word):]
    while suffix:
        cleaned = _ALLOWED_SUFFIX_RE.sub("", suffix)
        if cleaned == suffix:
            break
        suffix = cleaned
    # 残留中文/数字说明出现了正片以外的实词（故事集、预告、第2部等）
    return not re.search(r"[\u4e00-\u9fff0-9]", suffix)


def is_season_pack(title: str, keyword: str,
                   year: int | None = None) -> bool:
    """是否目标剧集的多季合集（如「风骚律师 1-6季」「全六季」）。"""
    if not is_title_relevant(title, keyword, year):
        return False
    raw = unicodedata.normalize("NFKC", str(title or "")).lower()
    return bool(_PACK_RANGE_RE.search(_base_title(raw)))


def candidate_sort_key(title: str, keyword: str) -> tuple:
    """评分优先，其次归一化字符串相似度，最后短标题优先。"""
    from difflib import SequenceMatcher

    text = normalize_title(title)
    word = normalize_title(keyword)
    similarity = SequenceMatcher(None, text, word).ratio()
    return (title_score(title, keyword), -similarity, len(text), str(title or ""))


def link_caps(max_links: int, candidate_count: int) -> list:
    """按有效源数均分链接配额，避免单一源吃满全部额度。"""
    if candidate_count <= 0 or max_links <= 0:
        return []
    base, extra = divmod(max_links, candidate_count)
    return [base + (1 if index < extra else 0)
            for index in range(candidate_count)
            if base > 0 or index < extra]


def parse_play_items(vod: dict) -> list:
    """拆分 vod_play_from / vod_play_url → [(线路, 分集名, 播放ID)]。"""
    flags = str(vod.get("vod_play_from") or "").split("$$$")
    groups = str(vod.get("vod_play_url") or "").split("$$$")
    items: list = []
    for index, group in enumerate(groups):
        flag = flags[index] if index < len(flags) else ""
        for entry in group.split("#"):
            if "$" not in entry:
                continue
            play_title, play_id = entry.split("$", 1)
            if play_id:
                items.append((flag, play_title, play_id))
    return items


# ---------- drpys HTTP 调用 ----------

async def http_json(client: httpx.AsyncClient, url: str, *, timeout: float,
                    method: str = "GET", body=None, admin_auth=None):
    """GET/POST 一个 JSON 接口；admin_auth 为 (user, password) 时加 Basic 头。

    GET 请求遇到超时/连接错误时重试一次：drpyS 的源模块内部也有 5s 超时，
    4K影视的上游（4kvms.com）偶发首包超时，一次抖动就会让整条源在本轮消失。
    """
    attempts = 2 if method.upper() == "GET" else 1
    resp = None
    for attempt in range(attempts):
        try:
            resp = await client.request(method, url, json=body, auth=admin_auth,
                                        timeout=timeout)
            break
        except httpx.HTTPError as exc:
            if attempt + 1 < attempts:
                await asyncio.sleep(0.3)
                continue
            raise PlayUrlError(f"请求失败 {safe_url(url)}：{exc}") from exc
    if resp is None:
        raise PlayUrlError(f"请求失败 {safe_url(url)}：未知错误")
    if resp.status_code >= 400:
        text = resp.text[:500]
        raise PlayUrlError(f"HTTP {resp.status_code} {safe_url(url)}：{text}",
                           status=resp.status_code, body=text)
    try:
        return resp.json()
    except ValueError as exc:
        raise PlayUrlError(f"响应不是 JSON {safe_url(url)}：{exc}") from exc


async def fetch_sites(client: httpx.AsyncClient, host: str, pwd: str,
                      admin_user: str, admin_pass: str, timeout: float,
                      sub: str = "") -> list:
    """从 /config 拉取源列表；sub 交给服务端按订阅规则过滤。"""
    url = with_params(host.rstrip("/") + "/config", pwd=pwd)
    if sub:
        url = with_params(url, sub=sub)
    auth = (admin_user, admin_pass) if admin_user else None
    data = await http_json(client, url, timeout=timeout, admin_auth=auth)
    sites = data.get("sites") or []
    if not isinstance(sites, list):
        raise PlayUrlError("/config 返回的 sites 不是数组")
    return [site for site in sites
            if isinstance(site, dict) and site.get("api")]


async def search_one(client: httpx.AsyncClient, site: dict, keyword: str,
                     timeout: float) -> tuple:
    """搜索单个源；结果为空时回退该源首页列表并按标题过滤。

    返回 (源名, api, extend, 列表, 错误, 响应 headers)。
    """
    api = site["api"]
    extend = normalize_extend(site.get("ext"))
    source_name = str(site.get("name") or site.get("title")
                      or site.get("key") or api)
    try:
        data = await http_json(client, api_url(api, extend, wd=keyword,
                                               quick=0, pg=1), timeout=timeout)
        if not isinstance(data, dict):
            data = {}
        response_headers = extract_headers(data.get("headers"), data.get("header"))
        items = data.get("list") or []
        if not items:
            home = await http_json(client, api_url(api, extend), timeout=timeout)
            if not isinstance(home, dict):
                home = {}
            response_headers.update(extract_headers(home.get("headers"),
                                                    home.get("header")))
            items = [item for item in (home.get("list") or [])
                     if keyword.lower() in str(item.get("vod_name") or "").lower()]
        return (source_name, api, extend,
                [item for item in items if isinstance(item, dict)],
                None, response_headers)
    except Exception as exc:
        return source_name, api, extend, [], str(exc), {}


async def resolve_links(client: httpx.AsyncClient, site_name: str, api: str,
                        vod_id: str, title: str, timeout: float, max_links: int,
                        search_headers: dict | None = None,
                        extend: str = "",
                        playable_only: bool = False,
                        episode: int | None = None,
                        season: int | None = None,
                        push_api: str = "",
                        push_extend: str = "",
                        push_lock: "asyncio.Semaphore | None" = None
                        ) -> list[DirectPlayLink]:
    """取详情并把每个播放项换成真实直链。

    episode 非空时只解析当前集，避免为一整季的其它集发几十个播放请求。
    push_api 非空时，播放项返回的 push://<分享链接> 会转交 push_agent 解析，
    以便网盘源也能产出真正可播放的 CDN 直链（含 header.Cookie）。
    """
    detail = await http_json(client, api_url(api, extend, ac="detail", ids=vod_id),
                             timeout=timeout)
    if not isinstance(detail, dict):
        return []
    vod_list = detail.get("list") or [{}]
    vod = vod_list[0] if isinstance(vod_list, list) and vod_list else {}
    results: list[DirectPlayLink] = []
    for flag, play_title, play_id in parse_play_items(vod):
        if len(results) >= max_links:
            break
        if is_extra_feature(play_title):
            continue
        # 网盘源的播放项是“夸克网盘$push://<分享链接>”，标题里没有集号；
        # 真正的集号要等 push_agent 解析出文件列表后才知道，所以这里不能按集号
        # 提前丢弃，否则整季的网盘源都会被过滤掉。集号过滤交给 _resolve_push_played。
        is_push = str(play_id or "").strip().lower().startswith(_PUSH_PREFIX)
        if episode is not None and not is_push \
                and name_parser.parse(str(play_title or "")).episode != episode:
            continue
        try:
            played = await http_json(client, api_url(api, extend, flag=flag,
                                                     play=play_id), timeout=timeout)
        except Exception as exc:
            log.info("%s / %s 播放解析失败：%s", site_name, play_title, exc)
            continue
        if not isinstance(played, dict):
            continue
        played_chain = [played]
        picked = pick_direct_url(played)
        if picked is None:
            # 网盘模板源在播放阶段只返回 push://<分享链接>，需要再经 push_agent
            # （源名「推送」）解析出文件 token 并换成带签名的 CDN 直链。
            share = push_share_url(played)
            if share and push_api:
                pushed = await _resolve_push_played(
                    client, push_api, push_extend, share, timeout,
                    episode=episode, season=season, lock=push_lock)
                if pushed is not None:
                    flag, play_title, play_id, push_played = pushed
                    played_chain.append(push_played)
                    picked = pick_direct_url(push_played)
            if picked is None:
                # 保留旧行为：magnet 等非 http 地址在非 Stremio 兜底时仍可返回，
                # 由 playable_only 决定是否过滤。
                raw = raw_played_url(played)
                if raw:
                    picked = ("", raw)
        if picked is None:
            continue
        _label, url = picked
        header_sources = [search_headers, vod.get("headers"), vod.get("header")]
        for response in played_chain:
            header_sources.append(response.get("headers"))
            header_sources.append(response.get("header"))
        item = {
            "source": site_name,
            "title": title,
            "vod_id": vod_id,
            "play_from": flag,
            "play_title": play_title,
            "play_id": play_id,
            "parse": played_chain[-1].get("parse", 0),
            "url": url,
            "headers": extract_headers(*header_sources),
            "meta": extract_api_meta(vod, *played_chain),
            "check": None,
        }
        if is_direct_link(item) and (not playable_only
                                     or is_playable_url(url)):
            results.append(DirectPlayLink(**item))
    return results


def build_source_candidates(items: list, keyword: str, source_name: str,
                            api: str, extend: str,
                            response_headers: dict) -> list:
    """单源搜索结果去重 + 按标题相关性排序。"""
    candidates: dict = {}
    for item in items or []:
        if not isinstance(item, dict):
            continue
        vod_id = str(item.get("vod_id") or "")
        title = str(item.get("vod_name") or "")
        if not vod_id or not title:
            continue
        key = (title, vod_id)
        if key not in candidates:
            candidates[key] = {
                "source": source_name,
                "api": api,
                "extend": extend,
                "title": title,
                "vod_id": vod_id,
                "headers": extract_headers(response_headers, item.get("headers"),
                                           item.get("header")),
            }
    return sorted(candidates.values(),
                  key=lambda value: candidate_sort_key(value["title"], keyword))


def _candidate_season(candidate: dict) -> int | None:
    """从搜索结果标题里解析季号（如“风骚律师 第三季” → 3）。"""
    return name_parser.parse(str(candidate.get("title") or "")).season


async def collect_source_links(client: httpx.AsyncClient, candidates: list,
                               timeout: float, cap: int,
                               item_limit: int | None = None,
                               playable_only: bool = False,
                               season: int | None = None,
                               keyword: str | None = None,
                               year: int | None = None,
                               episode: int | None = None,
                               concurrency: int = 6,
                               push_api: str = "",
                               push_extend: str = "") -> list[DirectPlayLink]:
    """解析单个源前 item_limit 个候选，最终最多保留 cap 条直链。

    item_limit 限制“进一步抓取多少个搜索结果条目”（如一部剧的多季），
    与 DRPYS_LIMIT（有效源数量）无关。cap 只约束最终输出条数。

    keyword 非空时先做严格片名校验：drpys 搜索返回的是「包含关键词」的条目，
    会把《怪奇物语：1985故事集》《暗黑第1季 [怪奇物语]》甚至新闻联播混进来。
    只有主标题就是目标片名（可带季/集/年份/规格后缀）的候选才继续抓取。

    season 非空时再按季号过滤：没有目标季时只回退到真正的多季合集
    （如「1-6季」「全六季」），不再把无季号的衍生剧当合集抓。
    episode 非空时只保留当前集，避免检查/缓存整季几十条用不到的链接。
    """
    links: list[DirectPlayLink] = []
    selected = candidates
    if keyword:
        selected = [candidate for candidate in selected
                    if is_title_relevant(str(candidate.get("title") or ""),
                                         keyword, year)]
    if season is not None:
        tagged = [(candidate, _candidate_season(candidate)) for candidate in selected]
        matched = [candidate for candidate, value in tagged if value == season]
        packs = [candidate for candidate, value in tagged
                 if value is None and keyword
                 and is_season_pack(str(candidate.get("title") or ""),
                                    keyword, year)]
        selected = matched or packs
        if not selected:
            # 搜索结果标题里的季号并不可靠：如 pansou 的「风骚律师 第一季」实际
            # 是 S01-S06 全季合集。没有明确目标季、也没有合集标题时，优先抓取
            # 「没标季号」的条目——它最可能是整包/合集；明确标了别的季的条目先
            # 不抓，避免把无关季拉进来白跑（网盘直链解析对并发敏感，多抓几条会
            # 让目标条目解析失败）。一条未标季号的都没有时，才退回全部片名相关
            # 条目，靠文件级季/集号过滤（push 由 _resolve_push_played 处理）。
            unlabeled = [candidate for candidate, value in tagged if value is None]
            selected = unlabeled or [candidate for candidate, _value in tagged]
    if item_limit and item_limit > 0:
        selected = selected[:item_limit]
    if not selected:
        return []
    # 候选之间彼此独立（各自一次 detail + 若干 play 请求）。串行解析时一个源
    # 6 个候选就能累加十几秒，远超 Stremio 的 addon 请求超时；这里改为有界
    # 并发，保持候选原顺序（gather 保序）以便结果稳定。
    sem = asyncio.Semaphore(max(1, concurrency))
    # push_agent（网盘解析）在并发解析多个分享时会触发网盘限流、返回空列表，
    # 故对 push 解析单独串行（普通源的并发不受影响）。
    push_lock = asyncio.Semaphore(max(1, PUSH_CONCURRENCY))

    async def resolve_one(candidate):
        async with sem:
            try:
                return await resolve_links(
                    client, candidate["source"], candidate["api"],
                    candidate["vod_id"], candidate["title"], timeout, cap,
                    candidate["headers"], candidate.get("extend", ""),
                    playable_only=playable_only, episode=episode,
                    season=season,
                    push_api=push_api, push_extend=push_extend,
                    push_lock=push_lock)
            except Exception as exc:
                log.info("%s / %s 取详情失败：%s", candidate["source"],
                         candidate["title"], exc)
                return []

    for part in await asyncio.gather(*(resolve_one(c) for c in selected)):
        links.extend(part)
    links = [item for item in links if is_direct_link(item.to_dict())]
    if season is not None:
        # 普通（非 push）源的播放项标题季号与目标不符时丢弃；拿不到季号时放行，
        # 避免把标题不含季号的条目误杀。push 链接的季号已由 _resolve_push_played
        # 在文件层面过滤，这里再校验一次保持一致。
        links = [item for item in links
                 if name_parser.parse(str(item.play_title or "")).season
                 in (None, season)]
    if episode is not None:
        links = [item for item in links
                 if name_parser.parse(str(item.play_title or "")).episode == episode]
    # 同一集的多个镜像线路只留少量、且要求主机不同：既避免「荐片」这类源
    # 一次返回十几条同内容线路把可达性检查带宽吃满，又不会因为前几条恰好都
    # 指向同一个失效域名而把能播的其它 CDN 线路挡在外面（展示阶段再归并到 1 条）。
    return collapse_mirrors(links, per_key=3, distinct_host=True)[:cap]


# ---------- 可达性检查 ----------

# m3u8 元数据读取上限：超过就认为列表不完整，不再累加时长（避免严重低估）
_M3U8_META_LIMIT = 2 * 1024 * 1024
# Stremio 可达性检查不需要完整播放列表：读到首个变体/分片即可判定可播。
# 4K影视等源的单条 m3u8 常有 100~200KB、CDN 只有几十 KB/s，完整读取会
# 轻易吃掉 2s 检查超时，导致正常链接被判失败。24KB 已能覆盖上千个分片声明。
_M3U8_PROBE_LIMIT = 24 * 1024


def _has_emby_token(headers: dict) -> bool:
    lowered = {str(key).lower() for key in (headers or {})}
    return bool(lowered & {"x-emby-token", "x-emby-authorization"})


def _strip_query_param(url: str, name: str) -> str:
    parts = urlsplit(url)
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(key, value) for key, value in pairs if key.lower() != name.lower()]
    if len(kept) == len(pairs):
        return url
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(kept), parts.fragment))


# DNS 解析缓存：本机 DNS 走 Tailscale MagicDNS，单次解析可能 0.7~5s，
# 十几路并发检查时经常超时，把正常 CDN 误判成“非公网”而直接跳过。
# 这里优先直连公共 DNS（绕过 MagicDNS 的慢路径），失败再回退系统解析；
# 成功缓存 5 分钟、失败缓存 15 秒，避免重复查询又允许瞬时故障自愈。
_DNS_CACHE_TTL = 300.0
_DNS_ERROR_TTL = 15.0
_DNS_TIMEOUT = 2.5
_DNS_SERVERS = tuple(
    value.strip()
    for value in os.environ.get("DRPYS_DNS_SERVERS", "223.5.5.5,119.29.29.29").split(",")
    if value.strip()
)
_dns_cache: dict[str, tuple[float, list[str] | None]] = {}
# 同一个主机名的并发解析合并成一次：一次冷启动会同时检查几十条链接，
# 其中分片/播放列表常共用 CDN 域名，重复向公共 DNS 发问容易被限流，
# 进而把整个域名短暂判成“解析失败”。
_dns_inflight: dict[str, asyncio.Future] = {}


def _dns_packet(host: str, qtype: int, ident: int) -> bytes:
    labels = host.rstrip(".").split(".")
    name = b"".join(bytes([len(label)]) + label.encode("idna") for label in labels)
    return (struct.pack("!HHHHHH", ident, 0x0100, 1, 0, 0, 0)
            + name + b"\x00" + struct.pack("!HH", qtype, 1))


def _parse_dns_packet(data: bytes, ident: int) -> list[str]:
    if len(data) < 12 or struct.unpack("!H", data[:2])[0] != ident:
        return []
    _tid, _flags, qdcount, ancount, _ns, _ar = struct.unpack("!HHHHHH", data[:12])
    offset = 12

    def skip_name(pos: int) -> int:
        while pos < len(data):
            length = data[pos]
            if length == 0:
                return pos + 1
            if length & 0xC0 == 0xC0:
                return pos + 2
            pos += 1 + length
        return pos

    try:
        for _ in range(qdcount):
            offset = skip_name(offset) + 4
        addresses: list[str] = []
        for _ in range(ancount):
            offset = skip_name(offset)
            rtype, _rclass, _ttl, rdlen = struct.unpack("!HHIH", data[offset:offset + 10])
            offset += 10
            rdata = data[offset:offset + rdlen]
            offset += rdlen
            if rtype == 1 and rdlen == 4:
                addresses.append(str(ipaddress.IPv4Address(rdata)))
            elif rtype == 28 and rdlen == 16:
                addresses.append(str(ipaddress.IPv6Address(rdata)))
        return addresses
    except (struct.error, IndexError, ValueError):
        return []


async def _dns_query(host: str, server: str, qtype: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        # 配置项都是字面量 IPv4，直接用 sockaddr 发包；不要走 getaddrinfo，
        # 否则仍会占用默认线程池，系统 DNS 变慢时会被其他解析请求拖死。
        sockaddr = (str(ipaddress.IPv4Address(server)), 53)
        family = socket.AF_INET
    except ValueError:
        infos = await loop.getaddrinfo(server, 53, family=socket.AF_INET,
                                       type=socket.SOCK_DGRAM)
        family, _type, _proto, _canon, sockaddr = infos[0]
    sock = socket.socket(family, socket.SOCK_DGRAM)
    sock.setblocking(False)
    ident = random.randrange(0, 65536)
    try:
        await loop.sock_sendto(sock, _dns_packet(host, qtype, ident), sockaddr)
        end = loop.time() + _DNS_TIMEOUT
        while True:
            remaining = end - loop.time()
            if remaining <= 0:
                return []
            data, _addr = await asyncio.wait_for(
                loop.sock_recvfrom(sock, 4096), timeout=remaining)
            parsed = _parse_dns_packet(data, ident)
            if parsed:
                return parsed
    finally:
        sock.close()


async def _public_dns(host: str, qtype: int) -> list[str]:
    """并行询问公共 DNS（默认只取 A，避免先返回 IPv6 导致后续探测走不通）。"""
    tasks = [asyncio.create_task(_dns_query(host, server, qtype))
             for server in _DNS_SERVERS]
    pending = set(tasks)
    addresses: list[str] = []
    end = asyncio.get_running_loop().time() + _DNS_TIMEOUT + 0.5
    try:
        while pending and not addresses:
            remaining = end - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED,
                timeout=remaining)
            for task in done:
                try:
                    batch = task.result()
                except Exception:
                    continue
                for address in batch:
                    if address not in addresses:
                        addresses.append(address)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return addresses


async def _resolve_host_uncached(host: str) -> list[str] | None:
    """真正发起解析；结果交给 _resolve_host 缓存。"""
    addresses: list[str] = []
    if _DNS_SERVERS:
        addresses = await _public_dns(host, 1)
        if not addresses:
            addresses = await _public_dns(host, 28)
    if not addresses:
        # 回退系统解析（可解析内网/MagicDNS 名称），但同样限制总时长。
        try:
            infos = await asyncio.wait_for(
                asyncio.get_running_loop().getaddrinfo(host, None),
                timeout=5.0)
            for info in infos or []:
                try:
                    address = str(ipaddress.ip_address(info[4][0]))
                except ValueError:
                    continue
                if address not in addresses:
                    addresses.append(address)
        except Exception as exc:
            log.info("DNS 解析失败 %s：%s", host, exc)
    return addresses or None


async def _resolve_host(host: str) -> list[str] | None:
    """解析主机名并缓存结果；失败返回 None（不抛异常）。

    同一主机名的并发调用共享一次解析，避免冷启动时几十路探测同时向
    公共 DNS 发问触发限流，把正常域名短暂误判为解析失败。
    """
    now = time.monotonic()
    cached = _dns_cache.get(host)
    if cached is not None and cached[0] > now:
        return cached[1]
    inflight = _dns_inflight.get(host)
    if inflight is not None:
        try:
            return await asyncio.shield(inflight)
        except Exception:
            return None
    fut = asyncio.get_running_loop().create_future()
    _dns_inflight[host] = fut
    try:
        try:
            addresses = await _resolve_host_uncached(host)
        except BaseException:
            if not fut.done():
                fut.set_result(None)
            raise
        if addresses:
            _dns_cache[host] = (time.monotonic() + _DNS_CACHE_TTL, addresses)
        else:
            _dns_cache[host] = (time.monotonic() + _DNS_ERROR_TTL, None)
        if not fut.done():
            fut.set_result(addresses)
        return addresses
    finally:
        _dns_inflight.pop(host, None)


async def _is_public_http_url(url: str) -> bool:
    """服务端探测前的安全门槛：只放行公网 http(s) 地址，防 SSRF。"""
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return False
    host = parts.hostname
    if host.lower() in ("localhost", "localhost.localdomain"):
        return False
    try:
        literal = ipaddress.ip_address(host)
        addresses = [literal]
    except ValueError:
        resolved = await _resolve_host(host)
        if not resolved:
            return False
        addresses = []
        for value in resolved:
            try:
                addresses.append(ipaddress.ip_address(value))
            except ValueError:
                return False
    return all(not (addr.is_private or addr.is_loopback or addr.is_link_local
                    or addr.is_multicast or addr.is_reserved or addr.is_unspecified)
               for addr in addresses)


def _meta_from_headers(headers, status: int | None = None,
                       include_size: bool = True) -> dict:
    """从 HTTP 响应头取文件大小 / 容器类型（Range 响应优先用 Content-Range 总量）。

    探测请求带 Range，206 的 Content-Length 只是本次分片长度，不能当文件大小。
    m3u8 的 Content-Length 是播放列表文本大小，不是影片大小，调用方须传 include_size=False。
    """
    meta: dict = {}
    if include_size:
        size = None
        content_range = str(headers.get("content-range") or "")
        if "/" in content_range:
            total = content_range.rsplit("/", 1)[-1].strip()
            if total.isdigit() and int(total) > 0:
                size = int(total)
        if size is None and status != 206:
            length = str(headers.get("content-length") or "")
            if length.isdigit() and int(length) > 0:
                size = int(length)
        if size:
            meta["size"] = format_size(size)
    label = format_label(headers.get("content-type"))
    if label:
        meta["format"] = label
    return meta


async def _read_limited(response, limit: int) -> bytes:
    data = bytearray()
    async for chunk in response.aiter_bytes():
        data.extend(chunk)
        if len(data) >= limit:
            break
    return bytes(data[:limit])


def _parse_m3u8_duration(text: str) -> float | None:
    values = []
    for match in re.finditer(r"#EXTINF:\s*([0-9]+(?:\.[0-9]+)?)\s*,", text):
        try:
            values.append(float(match.group(1)))
        except ValueError:
            continue
    return sum(values) if values else None


def _parse_variants(text: str, base_url: str) -> list[dict]:
    """解析 master 播放列表的变体：地址、带宽、RESOLUTION 声明的分辨率。"""
    variants: list[dict] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if not line.strip().startswith("#EXT-X-STREAM-INF:"):
            continue
        bandwidth_match = re.search(r"\bBANDWIDTH=(\d+)", line, re.IGNORECASE)
        bandwidth = int(bandwidth_match.group(1)) if bandwidth_match else 0
        resolution = None
        width = height = None
        resolution_match = re.search(
            r"\bRESOLUTION=(\d{2,5})x(\d{2,5})\b", line, re.IGNORECASE)
        if resolution_match:
            width, height = (int(resolution_match.group(1)),
                             int(resolution_match.group(2)))
            resolution = f"{width}x{height}"
        for following in lines[index + 1:]:
            candidate = following.strip()
            if not candidate:
                continue
            if candidate.startswith("#"):
                break
            url = urljoin(base_url, candidate)
            if url.lower().startswith(("http://", "https://")):
                variants.append({
                    "url": url,
                    "bandwidth": bandwidth,
                    "width": width,
                    "height": height,
                    "resolution": resolution,
                })
            break
    return variants


def _pick_variant(text: str, base_url: str) -> dict | None:
    """选真实分辨率最高的变体；分辨率未知时退回码率最高。"""
    variants = _parse_variants(text, base_url)
    if not variants:
        return None
    return max(variants, key=lambda variant: (
        variant.get("height") or 0,
        variant.get("width") or 0,
        variant.get("bandwidth") or 0,
    ))


async def _read_m3u8_meta(client: httpx.AsyncClient, url: str, headers: dict,
                          timeout: float, text: str, complete: bool,
                          depth: int = 0) -> dict:
    """从播放列表提取时长/分辨率/估算大小；master 递归进入最高分辨率变体。"""
    meta: dict = {}
    if "#EXT-X-STREAM-INF" in text and "#EXTINF" not in text:
        if depth >= 2:
            return meta
        variant = _pick_variant(text, url)
        if not variant:
            return meta
        if variant.get("resolution"):
            meta["resolution"] = variant["resolution"]
        if not await _is_public_http_url(variant["url"]):
            return meta
        raw = None
        try:
            get_headers = {k: v for k, v in (headers or {}).items()
                           if str(k).lower() != "range"}
            async with client.stream("GET", variant["url"], headers=get_headers,
                                     timeout=timeout) as resp:
                if resp.status_code < 400:
                    raw = await _read_limited(resp, _M3U8_META_LIMIT)
        except Exception:
            return meta
        if raw is None:
            return meta
        sub = raw.decode("utf-8", "replace")
        sub_meta = await _read_m3u8_meta(
            client, variant["url"], headers, timeout, sub,
            "#EXT-X-ENDLIST" in sub or len(raw) < _M3U8_META_LIMIT, depth + 1)
        meta.update(sub_meta)
        return meta
    if not complete:
        return meta
    duration = _parse_m3u8_duration(text)
    if duration:
        meta["duration"] = format_duration(duration)
    segments = _parse_m3u8_segments(text, url)
    if segments:
        size = await _estimate_playlist_size(client, segments, headers, timeout)
        if size:
            meta["size"] = size
    return meta


def _parse_m3u8_segments(text: str, base_url: str) -> list:
    """从媒体播放列表取分片绝对 URL；带 BYTERANGE 的无法用整片大小估算。"""
    if "#EXT-X-BYTERANGE" in text:
        return []
    urls = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url = urljoin(base_url, line)
        if url.lower().startswith(("http://", "https://")):
            urls.append(url)
    return urls


_SEGMENT_PROBE_BYTES = 1024


async def _fetch_playlist_text(client: httpx.AsyncClient, url: str,
                               request_headers: dict, timeout: float,
                               depth: int = 0,
                               limit: int = _M3U8_META_LIMIT) -> tuple[str | None, int | None, bool]:
    """GET 播放列表正文并手动跟随安全重定向，返回 (正文, 状态码, 是否完整)。"""
    if not await _is_public_http_url(url):
        return None, None, False
    headers = {k: v for k, v in (request_headers or {}).items()
               if str(k).lower() != "range"}
    try:
        async with client.stream("GET", url, headers=headers,
                                 timeout=timeout) as resp:
            status = resp.status_code
            if 300 <= status < 400:
                if depth >= 2:
                    return None, status, False
                location = resp.headers.get("location")
                target = urljoin(url, location) if location else ""
                if not target or not await _is_public_http_url(target):
                    return None, status, False
                return await _fetch_playlist_text(
                    client, target, request_headers, timeout, depth + 1,
                    limit=limit)
            if status >= 400:
                return None, status, False
            raw = await _read_limited(resp, limit)
    except Exception:
        return None, None, False
    text = raw.decode("utf-8", "replace")
    if "#EXTM3U" not in text.lstrip("\ufeff \t\r\n")[:4096]:
        return None, status, False
    complete = "#EXT-X-ENDLIST" in text or len(raw) < limit
    return text, status, complete


async def _probe_segment(client: httpx.AsyncClient, url: str,
                         request_headers: dict, timeout: float,
                         depth: int = 0, use_range: bool = True,
                         retries: int = 1) -> dict:
    """GET 首个分片前 1KB，确认不是 4xx/5xx、HTML 错误页或空响应。"""
    if not await _is_public_http_url(url):
        return {"ok": False, "status": None, "error": "首个分片不是公网地址"}
    headers = {k: v for k, v in (request_headers or {}).items()
               if str(k).lower() != "range"}
    if use_range:
        headers["Range"] = f"bytes=0-{_SEGMENT_PROBE_BYTES - 1}"
    try:
        async with client.stream("GET", url, headers=headers,
                                 timeout=timeout) as resp:
            status = resp.status_code
            if 300 <= status < 400:
                if depth >= 2:
                    return {"ok": False, "status": status, "error": "首个分片重定向次数过多"}
                location = resp.headers.get("location")
                target = urljoin(url, location) if location else ""
                if not target or not await _is_public_http_url(target):
                    return {"ok": False, "status": status, "error": "首个分片重定向目标不可用"}
                return await _probe_segment(
                    client, target, request_headers, timeout, depth + 1, use_range)
            if status in (400, 416) and use_range:
                # 个别 CDN 不支持 Range，退化为普通 GET 再读 1KB。
                return await _probe_segment(
                    client, url, request_headers, timeout, depth, use_range=False)
            if status >= 400:
                return {"ok": False, "status": status,
                        "error": f"首个分片 HTTP {status}"}
            if looks_like_webpage(url, resp.headers.get("content-type")):
                return {"ok": False, "status": status,
                        "error": "首个分片是网页而不是视频"}
            chunk = await _read_limited(resp, _SEGMENT_PROBE_BYTES)
            if not chunk:
                return {"ok": False, "status": status, "error": "首个分片为空"}
            return {"ok": True, "status": status, "error": None}
    except (httpx.ConnectTimeout, httpx.ReadTimeout, httpx.PoolTimeout) as exc:
        # 慢 CDN 偶尔会在 2s 内连不上/读不到首包，重试一次再判死，避免把
        # 正常片源误判为坏链（4K影视的 CDN 常见这种情况）。
        if retries > 0:
            await asyncio.sleep(0.2)
            return await _probe_segment(client, url, request_headers, timeout,
                                        depth, use_range, retries - 1)
        return {"ok": False, "status": None,
                "error": f"首个分片不可用：{type(exc).__name__} {exc}"}
    except Exception as exc:
        return {"ok": False, "status": None,
                "error": f"首个分片不可用：{type(exc).__name__} {exc}"}


async def _validate_first_segment(client: httpx.AsyncClient, url: str, text: str,
                                  request_headers: dict, timeout: float,
                                  depth: int = 0,
                                  limit: int = _M3U8_META_LIMIT) -> dict | None:
    """校验媒体播放列表的首个分片；无法定位分片时返回 None（保持旧行为）。"""
    if "#EXT-X-STREAM-INF" in text and "#EXTINF" not in text:
        if depth >= 1:
            return None
        variant = _pick_variant(text, url)
        if not variant:
            return None
        variant_text, status, _ = await _fetch_playlist_text(
            client, variant["url"], request_headers, timeout, limit=limit)
        if variant_text is None:
            return {"ok": False, "status": status,
                    "error": "播放列表变体不可读"}
        return await _validate_first_segment(
            client, variant["url"], variant_text, request_headers, timeout,
            depth + 1, limit=limit)
    segments = _parse_m3u8_segments(text, url)
    if not segments:
        return None
    return await _probe_segment(client, segments[0], request_headers, timeout)


async def _estimate_playlist_size(client: httpx.AsyncClient, segments: list,
                                  request_headers: dict, timeout: float) -> str | None:
    """HLS 是分片流，没有单一文件大小：抽样 HEAD 前几个分片按均大小估算总量。"""
    headers = {k: v for k, v in (request_headers or {}).items()
               if str(k).lower() != "range"}
    sizes = []
    for url in segments[:3]:
        if not await _is_public_http_url(url):
            return None
        try:
            resp = await client.head(url, headers=headers, timeout=timeout)
            if resp.status_code < 400:
                length = str(resp.headers.get("content-length") or "")
                if length.isdigit() and int(length) > 0:
                    sizes.append(int(length))
        except Exception:
            continue
    if not sizes:
        return None
    return "约 " + format_size(sum(sizes) / len(sizes) * len(segments))


def _parse_mp4_duration(data: bytes) -> float | None:
    """在已读取的 MP4 片段中找 moov → mvhd，算出时长（秒）。"""
    def boxes(raw: bytes, start: int = 0, end: int | None = None):
        end = len(raw) if end is None else end
        pos = start
        while pos + 8 <= end:
            size = int.from_bytes(raw[pos:pos + 4], "big")
            typ = raw[pos + 4:pos + 8]
            header = 8
            if size == 1:
                if pos + 16 > end:
                    break
                size = int.from_bytes(raw[pos + 8:pos + 16], "big")
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                break
            yield typ, pos + header, pos + size
            pos += size

    for typ, start, end in boxes(data):
        if typ != b"moov":
            continue
        for child, cstart, cend in boxes(data, start, end):
            if child != b"mvhd" or cstart + 4 > cend:
                continue
            version = data[cstart]
            if version == 1:
                if cstart + 32 > cend:
                    continue
                timescale = int.from_bytes(data[cstart + 20:cstart + 24], "big")
                duration = int.from_bytes(data[cstart + 24:cstart + 32], "big")
            else:
                if cstart + 20 > cend:
                    continue
                timescale = int.from_bytes(data[cstart + 12:cstart + 16], "big")
                duration = int.from_bytes(data[cstart + 16:cstart + 20], "big")
            if timescale > 0 and duration > 0:
                return duration / timescale
    return None


async def _probe_mp4_tail(client: httpx.AsyncClient, url: str, headers: dict,
                          timeout: float) -> float | None:
    """moov 可能位于文件尾部（非 faststart），再取末尾 128KB 试一次。"""
    tail_headers = dict(headers or {})
    tail_headers["Range"] = "bytes=-131072"
    try:
        async with client.stream("GET", url, headers=tail_headers,
                                 timeout=timeout) as resp:
            if resp.status_code >= 400:
                return None
            return _parse_mp4_duration(await _read_limited(resp, 128 * 1024))
    except Exception:
        return None


async def _follow_redirect(client: httpx.AsyncClient, url: str, resp,
                           request_headers: dict, timeout: float, started: float,
                           metadata: bool, depth: int) -> dict:
    """手动跟随 3xx：校验跳转目标是公网地址后再探测，避免 SSRF 和落地页。"""
    ms = int((time.monotonic() - started) * 1000)
    status = resp.status_code
    if depth >= 2:
        return {"ok": False, "status": status, "error": "重定向次数过多",
                "meta": {}, "ms": ms}
    location = resp.headers.get("location")
    target = urljoin(url, location) if location else ""
    if not target or not await _is_public_http_url(target):
        return {"ok": False, "status": status, "error": "重定向目标不可用",
                "meta": {}, "ms": ms}
    return await _probe_url(client, target, request_headers, timeout, started,
                            metadata=metadata, depth=depth + 1)


async def _probe_url(client: httpx.AsyncClient, url: str, request_headers: dict,
                     timeout: float, started: float,
                     metadata: bool = True, depth: int = 0) -> dict:
    """HEAD → GET 探测，并尽力收集时长/大小/格式；重定向手动跟随，4xx 保留真实状态。"""
    last_error, last_status = "未知错误", None
    meta: dict = {}
    head_ok_status = None
    path = url.lower().split("?", 1)[0]
    lowered = {str(k).lower(): str(v).lower() for k, v in (request_headers or {}).items()}
    content_type = lowered.get("content-type", "")
    is_playlist = path.endswith(".m3u8") or "mpegurl" in content_type
    is_mp4 = path.endswith((".mp4", ".m4v", ".mov")) or "mp4" in content_type
    # Stremio 的 HLS 检查只需要播放列表正文：不少 CDN（如 4K影视）对 HEAD
    # 返回 404、对 GET 返回 200，先 HEAD 纯属浪费 0.1~1s。有声明的类型时也
    # 可以跳过 HEAD 直接 GET。
    methods = ("GET",) if (is_playlist and not metadata) else ("HEAD", "GET")
    for method in methods:
        try:
            if method == "HEAD":
                resp = await client.head(url, headers=request_headers, timeout=timeout)
                status = resp.status_code
                if 300 <= status < 400:
                    return await _follow_redirect(
                        client, url, resp, request_headers, timeout, started,
                        metadata, depth)
                if status < 400:
                    content_type = resp.headers.get("content-type")
                    if looks_like_webpage(url, content_type) and not is_playlist:
                        return {"ok": False, "status": status,
                                "error": "网页播放页，不是可播放直链",
                                "meta": {}, "ms": int((time.monotonic() - started) * 1000)}
                    meta.update(_meta_from_headers(
                        resp.headers, status, include_size=not is_playlist))
                    head_ok_status = status
                    # 普通视频头 HEAD 通过即可；HLS 即使不需要元数据也要读一小段，
                    # 确认返回的真的是 #EXTM3U 而不是伪装成 m3u8 的错误页。
                    if not is_playlist and not (metadata and is_mp4):
                        # Stremio 只需判断可达；跳过 GET/分片探测，省几秒等待
                        return {"ok": True, "status": status, "error": None,
                                "meta": meta,
                                "ms": int((time.monotonic() - started) * 1000)}
                    # m3u8 / MP4 需读取内容才能拿时长，继续 GET
            else:
                # GET 读元数据时：m3u8 取完整小文件（避免 Range 导致 416/半截时长），
                # MP4 只取头部 128KB（moov 在尾部时再单独读尾段）。
                get_headers = {k: v for k, v in (request_headers or {}).items()
                               if str(k).lower() != "range"}
                if is_mp4:
                    get_headers["Range"] = "bytes=0-131071"
                async with client.stream("GET", url, headers=get_headers,
                                         timeout=timeout) as resp:
                    status = resp.status_code
                    if 300 <= status < 400:
                        return await _follow_redirect(
                            client, url, resp, request_headers, timeout, started,
                            metadata, depth)
                    if status < 400:
                        content_type = resp.headers.get("content-type")
                        if (not is_playlist
                                and looks_like_webpage(url, content_type)):
                            return {"ok": False, "status": status,
                                    "error": "网页播放页，不是可播放直链",
                                    "meta": {}, "ms": int((time.monotonic() - started) * 1000)}
                        meta.update(_meta_from_headers(
                        resp.headers, status, include_size=not is_playlist))
                        if is_playlist:
                            # 播放列表常有几百 KB，截断累加会严重低估时长：
                            # 只有读到完整列表（有 ENDLIST 或未触及上限）才计算。
                            # Stremio 只做可达性检查时读前缀即可，避免慢 CDN
                            # 上 100KB+ 的列表把单条检查拖过超时。
                            playlist_limit = (_M3U8_META_LIMIT if metadata
                                              else _M3U8_PROBE_LIMIT)
                            raw = await _read_limited(resp, playlist_limit)
                            text = raw.decode("utf-8", "replace")
                            if raw:
                                if "#EXTM3U" not in text.lstrip("\ufeff \t\r\n")[:4096]:
                                    return {"ok": False, "status": status,
                                            "error": "不是有效的 HLS 播放列表",
                                            "meta": {}, "ms": int((time.monotonic() - started) * 1000)}
                                playlist_url, playlist_text = url, text
                                playlist_complete = (
                                    "#EXT-X-ENDLIST" in text
                                    or len(raw) < playlist_limit)
                                # master 里的 RESOLUTION 和变体分片都要检查：
                                # 只看 master 会把「播放列表正常、分片全挂」的源判为可播。
                                variant = _pick_variant(text, url)
                                if variant:
                                    if variant.get("resolution"):
                                        meta["resolution"] = variant["resolution"]
                                    variant_text, variant_status, variant_complete = (
                                        await _fetch_playlist_text(
                                            client, variant["url"],
                                            request_headers, timeout,
                                            limit=playlist_limit))
                                    if variant_text is None:
                                        return {"ok": False,
                                                "status": variant_status or status,
                                                "error": "播放列表变体不可读",
                                                "meta": meta,
                                                "ms": int((time.monotonic() - started) * 1000)}
                                    playlist_url = variant["url"]
                                    playlist_text = variant_text
                                    playlist_complete = variant_complete
                                if metadata:
                                    # 通用 API 需要确认分片真的可播；Stremio
                                    # 兜底路径不探测分片：慢 CDN（如 4K影视的
                                    # xhscdn）首片请求经常超过 2s，会把正常片源
                                    # 误判为坏链，播放器自己会重试/切换线路。
                                    segment = await _validate_first_segment(
                                        client, playlist_url, playlist_text,
                                        request_headers, timeout,
                                        limit=playlist_limit)
                                    if segment is not None and not segment.get("ok"):
                                        return {"ok": False,
                                                "status": segment.get("status") or status,
                                                "error": segment.get("error") or "首个分片不可用",
                                                "meta": meta,
                                                "ms": int((time.monotonic() - started) * 1000)}
                                # 播放列表完整时顺便累加时长；Stremio 路径
                                # 虽然 metadata=False，也需要时长来识别残缺片源。
                                if playlist_complete:
                                    playlist_duration = _parse_m3u8_duration(
                                        playlist_text)
                                    if playlist_duration:
                                        meta["duration"] = format_duration(
                                            playlist_duration)
                                if metadata:
                                    meta.update(await _read_m3u8_meta(
                                        client, playlist_url, request_headers,
                                        timeout, playlist_text, playlist_complete))
                            # 极少数源对 GET 返回空 206；HEAD 已证明可达，无法进一步验证时按可播放处理
                        elif is_mp4:
                            duration = _parse_mp4_duration(
                                await _read_limited(resp, 128 * 1024))
                            if duration is None:
                                duration = await _probe_mp4_tail(
                                    client, url, request_headers, timeout)
                            if duration:
                                meta["duration"] = format_duration(duration)
                        else:
                            async for _ in resp.aiter_bytes(1):
                                break
                        return {"ok": True, "status": status, "error": None,
                                "meta": meta,
                                "ms": int((time.monotonic() - started) * 1000)}
                    if is_playlist:
                        # HEAD 通过但实际 GET 失败：播放列表不可读，不能当成可播放
                        return {"ok": False, "status": status,
                                "error": f"HTTP {status}",
                                "meta": meta,
                                "ms": int((time.monotonic() - started) * 1000)}
            last_error, last_status = f"HTTP {status}", status
            if method == "HEAD":
                continue  # HEAD 失败不代表不可达，降级 GET 再试
        except httpx.HTTPError as exc:
            last_error = f"{type(exc).__name__}: {exc}".strip()
            if method == "HEAD":
                continue
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}".strip()
            if method == "HEAD":
                continue
        break
    if head_ok_status is not None and not is_playlist:
        # HEAD 已通过，只是补读元数据失败：链接仍可播放
        return {"ok": True, "status": head_ok_status, "error": None,
                "meta": meta, "ms": int((time.monotonic() - started) * 1000)}
    return {"ok": False, "status": last_status, "error": last_error,
            "meta": meta, "ms": int((time.monotonic() - started) * 1000)}


async def check_link(client: httpx.AsyncClient, url: str, headers: dict,
                     timeout: float, metadata: bool = True) -> dict:
    """轻量可达性检查；Emby 403 且带鉴权头时去掉 api_key 重试。

    metadata=False 时 HEAD 通过即返回，不给 Stremio 兜底增加无用的元数据请求。
    """
    if not isinstance(url, str):
        return {"ok": None, "status": None, "error": "非公网 HTTP(S) 链接，跳过",
                "meta": {}, "ms": None}
    if not await _is_public_http_url(url):
        # 区分“确定是内网/非法地址”和“只是暂时解析不出来”。后者若直接
        # 判死，冷启动时 DNS 一抖动就会让整个源从缓存里消失；Stremio 路径
        # 交给播放器再解析/重试，按“暂不可判定但放行”处理。
        parts = urlsplit(url)
        host = parts.hostname or ""
        unresolved = False
        if (parts.scheme.lower() in ("http", "https") and host
                and host.lower() not in ("localhost", "localhost.localdomain")):
            try:
                ipaddress.ip_address(host)
            except ValueError:
                unresolved = await _resolve_host(host) is None
        if metadata or not unresolved:
            return {"ok": None, "status": None,
                    "error": "非公网 HTTP(S) 链接，跳过",
                    "meta": {}, "ms": None}
        log.info("DNS 暂时解析失败，先放行（Stremio 播放器会重试）：%s",
                 safe_url(url))
        return {"ok": True, "status": None, "error": None,
                "meta": {}, "ms": None}
    started = time.monotonic()
    request_headers = {"User-Agent": "GoddamnCool-play-finder/1.0",
                       "Range": "bytes=0-1023"}
    request_headers.update(headers or {})
    result = await _probe_url(client, url, request_headers, timeout, started,
                              metadata=metadata)
    if result.get("ok") is not True and result.get("status") is None:
        error = str(result.get("error") or "")
        if "Timeout" in error or "timeout" in error:
            # 播放列表本身在慢 CDN 上偶发首包/读取超时；重试一次，
            # 仍失败才当作不可播放，避免“一次抖动就整源消失”。
            await asyncio.sleep(0.2)
            retried = await _probe_url(client, url, request_headers, timeout,
                                       started, metadata=metadata)
            if retried.get("ok") or retried.get("status") is not None:
                result = retried
    if result.get("status") == 403 and _has_emby_token(headers):
        retry_url = _strip_query_param(url, "api_key")
        if retry_url != url:
            log.info("api_key 疑似被拦截，改用 Emby 请求头鉴权重试：%s",
                     safe_url(retry_url))
            retried = await _probe_url(client, retry_url, request_headers,
                                       timeout, started, metadata=metadata)
            if retried.get("ok"):
                return retried
    if (not metadata and result.get("ok") is not True
            and result.get("status") is None
            and "Timeout" in str(result.get("error") or "")):
        # Stremio 路径不探测分片，播放列表首包/读取超时只能说明 CDN 慢（4K影视
        # 的播放列表 GET 常见 4~5s），不能据此断定链接已死。直接放行，让播放器
        # 自己重试/切线路；否则一次抖动就会让整个源从缓存里消失数天。
        return {"ok": True, "status": None, "error": None,
                "meta": result.get("meta") or {},
                "ms": result.get("ms")}
    return result


async def check_links_by_source(client: httpx.AsyncClient, links: list,
                                timeout: float) -> int:
    """每个源只检查一条代表链接，结果回填给同源所有链接（脚本原有语义）。"""
    result_by_source: dict = {}
    for link in links:
        source = link.source or ""
        if source not in result_by_source:
            result_by_source[source] = await check_link(
                client, link.url, link.headers or {}, timeout)
        link.check = dict(result_by_source[source])
    return len(result_by_source)


async def check_links(client: httpx.AsyncClient, links: list,
                      timeout: float, *, stop_after_ok: int | None = None,
                      concurrency: int = 8, on_ok=None) -> int:
    """逐条检查每条链接，结果互不共享。

    Stremio 兜底只返回少量流（默认 3 条），逐条检查可避免「同源代表链接通过、
    实际返回的另一条却是 530」这种漏网；API 仍走抽样检查以保持脚本语义。

    stop_after_ok 用于 Stremio：凑够需要的可用条数就停，未检查的链接保持
    check=None，会被 only_ok 过滤掉，避免为了用不到的几十条再等几十秒。
    """
    if not stop_after_ok or stop_after_ok <= 0:
        for link in links:
            link.check = await check_link(client, link.url, link.headers or {}, timeout)
        return len(links)

    sem = asyncio.Semaphore(max(1, concurrency))

    async def probe(link):
        async with sem:
            return await check_link(client, link.url, link.headers or {}, timeout,
                                    metadata=False)

    # 按完成顺序收集，凑够 stop_after_ok 条可用链接立即返回，不再等整批慢主机。
    tasks = {asyncio.create_task(probe(link)): link for link in links}
    pending = set(tasks)
    checked = 0
    ok_count = 0
    try:
        while pending:
            done, pending = await asyncio.wait(
                pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                link = tasks[task]
                try:
                    result = task.result()
                except Exception as exc:
                    # 单条探测异常不能中断整批检查，否则同源其它链接会全部
                    # 保持 check=None，被非 Stremio 的 only_ok 逻辑永久过滤。
                    log.info("链接探测异常 %s：%s", safe_url(link.url), exc)
                    result = {"ok": False, "status": None, "error": str(exc),
                              "meta": {}, "ms": None}
                link.check = result
                checked += 1
                if result.get("ok") is True:
                    ok_count += 1
                    if on_ok is not None:
                        on_ok(link)
                    if ok_count >= stop_after_ok:
                        return checked
                else:
                    log.info("链接检查未通过 %s：status=%s error=%s",
                             safe_url(link.url), result.get("status"),
                             result.get("error"))
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return checked


async def report_source_usage(client: httpx.AsyncClient, host: str, sources,
                              timeout: float, admin_auth=None) -> dict:
    """上报本轮产出直链的源，供 drpys /config 按可用度排序。"""
    unique: list = []
    for value in sources or []:
        name = str(value or "").strip()
        if name and name not in unique:
            unique.append(name)
    url = host.rstrip("/") + "/api/admin/source-usage/increment"
    return await http_json(client, url, timeout=timeout, method="POST",
                           body={"sources": unique}, admin_auth=admin_auth)
