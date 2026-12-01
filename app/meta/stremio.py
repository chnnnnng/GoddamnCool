"""VideoMeta → Stremio 协议对象转换。

Stremio/Nuvio 的 catalog 条目（MetaPreview）与详情（Meta）字段不同：
预览只需要 id/type/name/poster/background/description/releaseInfo/imdbRating；
详情还要 genres/runtime/videos 等。

剧集分集 id 统一为 ``{imdb}:{season}:{episode}``，与 ``stream_service.parse_video_id``
及 stream 路由完全对齐，保证 catalog → meta → stream 全链路可用。
"""
from __future__ import annotations

from .base import VideoMeta


def video_id(imdb_id: str, season: int | None, episode: int | None) -> str:
    if season is None or episode is None:
        return imdb_id
    return f"{imdb_id}:{season}:{episode}"


def _video(imdb_id: str, v: dict) -> dict:
    season = v.get("season")
    episode = v.get("episode")
    name = v.get("name") or v.get("title") or f"S{season}E{episode}"
    return {
        "id": video_id(imdb_id, season, episode),
        # 只发 title：stremio-core 的 Video.title 带 alias = "name"，
        # 同时发 name 会触发 duplicate field，导致整份 meta.videos 解析失败。
        "title": name,
        "season": season,
        "episode": episode,
        "released": v.get("released") or "",
        "thumbnail": v.get("thumbnail") or "",
        "overview": v.get("overview") or "",
    }


def to_preview(vm: VideoMeta) -> dict:
    """catalog 条目（MetaPreview）。id 必须是 IMDb（tt），供 stream/meta 使用。"""
    return {
        "id": vm.canonical_id,
        "type": vm.type or "",
        "name": vm.title,
        "poster": vm.poster_url("w500"),
        "background": vm.backdrop_url("w780"),
        "description": vm.description,
        "releaseInfo": vm.release_info,
        "imdbRating": vm.imdb_rating,
        "genres": list(vm.genres),
        "posterShape": "regular",
    }


def to_meta(vm: VideoMeta) -> dict:
    """影片详情（Meta）。剧集附带 videos 分集列表。"""
    meta = {
        "id": vm.canonical_id,
        "type": vm.type or "",
        "name": vm.title,
        "poster": vm.poster_url("w500"),
        "background": vm.backdrop_url("w1280"),
        "description": vm.description,
        "releaseInfo": vm.release_info,
        "imdbRating": vm.imdb_rating,
        "genres": list(vm.genres),
    }
    if vm.runtime:
        meta["runtime"] = vm.runtime
    if vm.status:
        meta["status"] = vm.status
    logo = vm.logo_url()
    if logo:
        meta["logo"] = logo
    if vm.type == "series":
        meta["videos"] = [_video(vm.canonical_id, v) for v in vm.videos]
        # hasScheduledVideos=true 让 Stremio 展示分集列表并逐集取流
        meta["behaviorHints"] = {"defaultVideoId": None,
                                 "hasScheduledVideos": True}
    else:
        meta["behaviorHints"] = {"defaultVideoId": vm.canonical_id}
    return meta
