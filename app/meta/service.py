"""Stremio catalog / meta 编排层：调度 provider、缓存、字段转换。

与 stream 链路解耦：只负责"找到片 + 出详情"，不触发 drpys 取链。
所有 catalog 条目都会补上 IMDb ID（tt），保证点进详情后能被现有
stream/meta 端点直接处理。
"""
from __future__ import annotations

import logging

from .. import config, db, settings
from . import catalogs, stremio
from . import get_meta_provider

log = logging.getLogger(__name__)

_TMDB_PAGE = 20  # TMDB 列表接口固定每页 20 条


def _int(value, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def get_catalog(vtype: str, catalog_id: str, *, extra: dict | None = None,
                      db_path: str | None = None, user_id: str = "") -> list[dict]:
    """返回 Stremio catalog 的 metas 列表（已在 DB 层缓存）。"""
    if not settings.get("CATALOG_ENABLED"):
        return []
    definition = catalogs.CATALOGS.get(catalog_id)
    if not definition:
        log.info("未知 catalog: %s", catalog_id)
        return []
    provider = get_meta_provider()
    if not provider.configured:
        return []

    path = db_path or config.DB_PATH
    extra = extra or {}
    search = (extra.get("search") or "").strip()
    genre = (extra.get("genre") or "").strip()
    skip = max(0, _int(extra.get("skip"), 0))
    page_size = max(1, _int(settings.get("CATALOG_PAGE_SIZE"), 20))
    lang = settings.get("CATALOG_REGION") or "zh-CN"
    # TMDB 每页固定 20 条：skip 先映射到 TMDB 页码，再在页内取偏移。
    # Stremio 按 manifest.pageSize（默认 20）递增 skip，故正常情况下 offset 恒为 0。
    page = skip // _TMDB_PAGE + 1
    offset = skip % _TMDB_PAGE

    ttl = _int(settings.get("CATALOG_SEARCH_TTL"), 3600) if search \
        else _int(settings.get("CATALOG_CACHE_TTL"), 21600)
    cache_key = (f"gdc:catalog:{vtype}:{catalog_id}:{lang}"
                 f":{search}:{genre}:{page}")
    cached = db.get_cache(path, cache_key)
    if cached is not None:
        return cached[offset:offset + page_size]

    try:
        metas = await _fetch(provider, definition, vtype, catalog_id,
                             search=search, genre=genre,
                             language=lang, page=page, db_path=path)
    except Exception as exc:  # provider 失败不影响 Stremio 其它能力
        log.warning("catalog %s/%s 获取失败: %s", vtype, catalog_id, exc)
        return []

    previews = [stremio.to_preview(m) for m in metas]
    if previews:
        db.set_cache(path, cache_key, previews, ttl)
    else:
        # 空结果多半是 TMDB 抖动/超时：不写缓存，否则一次失败会长期显示 0 条
        log.warning("catalog %s/%s 返回空结果，暂不缓存", vtype, catalog_id)
    return previews[offset:offset + page_size]


async def _fetch(provider, definition: dict, vtype: str, catalog_id: str, *,
                 search: str, genre: str, language: str, page: int,
                 db_path: str) -> list:
    source = definition["source"]
    if source == "search":
        if not search:
            return []
        return await provider.search(vtype, search, language=language,
                                     page=page, db_path=db_path)
    if source == "trending":
        return await provider.trending(vtype, language=language,
                                       page=page, db_path=db_path)
    # discover
    year = None
    genre_id = None
    if definition.get("year_filter"):
        year = genre if (genre or "").isdigit() else None
    elif genre:
        genre_id = catalogs.genre_id(vtype, genre)
    sort = definition.get("sort", {}).get(vtype, "popularity.desc")
    recent = definition.get("recent", {}).get(vtype)
    return await provider.discover(
        vtype, sort=sort, genre=(str(genre_id) if genre_id else None),
        year=year, vote_count_gte=definition.get("vote_count_gte"),
        recent=recent, language=language, page=page, db_path=db_path)


async def get_meta(vtype: str, meta_id: str, *,
                   db_path: str | None = None) -> dict | None:
    """返回 Stremio meta 对象；未启用 / 未收录 / 网络失败返回 None。"""
    if not settings.get("META_ENABLED"):
        return None
    provider = get_meta_provider()
    if not provider.configured:
        return None
    base_id = (meta_id or "").split(":")[0]
    if not base_id:
        return None
    vm = await provider.fetch_meta(base_id, vtype, db_path)
    if vm is None:
        return None
    if not settings.get("META_VIDEOS_ENABLED"):
        vm.videos = []
    return stremio.to_meta(vm)
