"""Stremio catalog 定义表。

参考 mrcanelas/tmdb-addon 的 ``static/catalog-types.json``：目录全部由一张
静态定义表描述，manifest 与路由都从这里生成，避免两处漂移。

每个目录只声明：展示名、数据源（trending / discover / search）以及需要哪些
extra（genre / 年份 / search / skip）。TMDB 的具体查询参数由
``TMDBMetaProvider`` 根据这些声明组装。
"""
from __future__ import annotations

from datetime import date

# TMDB 官方类型 ID（多年稳定不变），用于把 genre extra 的中文名映射成 ID，
# 从而避免每次生成 manifest 都请求 TMDB 的类型列表。
GENRES: dict[str, list[tuple[str, int]]] = {
    "movie": [
        ("动作", 28), ("冒险", 12), ("动画", 16), ("喜剧", 35), ("犯罪", 80),
        ("纪录", 99), ("剧情", 18), ("家庭", 10751), ("奇幻", 14), ("历史", 36),
        ("恐怖", 27), ("音乐", 10402), ("悬疑", 9648), ("爱情", 10749),
        ("科幻", 878), ("惊悚", 53), ("战争", 10752), ("西部", 37),
    ],
    "series": [
        ("动作冒险", 10759), ("动画", 16), ("喜剧", 35), ("犯罪", 80),
        ("纪录", 99), ("剧情", 18), ("家庭", 10751), ("儿童", 10762),
        ("悬疑", 9648), ("新闻", 10763), ("真人秀", 10764),
        ("科幻奇幻", 10765), ("肥皂剧", 10766), ("脱口秀", 10767),
        ("战争政治", 10768), ("西部", 37),
    ],
}

# 目录定义：
#   source:      trending（/trending）/ discover（/discover）/ search（/search）
#   sort:        discover 的 sort_by（按 vtype 区分）
#   recent:      discover 的日期字段名（只取最近 N 天）
#   year_filter: 该目录的 genre extra 实际是年份（Stremio 只认 genre extra，
#                因此像 tmdb-addon 一样用 genre 字段承载年份下拉）
#   vote_count_gte: discover 的最低评分人数（过滤冷门条目）
#   extras:      需要对外声明的 extra
CATALOGS: dict[str, dict] = {
    "gdc.trending": {
        "name": "热门",
        "source": "trending",
        "extras": (),
    },
    "gdc.top": {
        "name": "高分",
        "source": "discover",
        "sort": {"movie": "vote_average.desc", "series": "vote_average.desc"},
        "vote_count_gte": 200,
        "extras": ("genre",),
    },
    "gdc.latest": {
        "name": "最新",
        "source": "discover",
        "sort": {"movie": "primary_release_date.desc",
                 "series": "first_air_date.desc"},
        "recent": {"movie": "primary_release_date", "series": "first_air_date"},
        "extras": (),
    },
    "gdc.year": {
        "name": "按年",
        "source": "discover",
        "sort": {"movie": "vote_average.desc", "series": "vote_average.desc"},
        "vote_count_gte": 100,
        "year_filter": True,
        "extras": ("genre",),
    },
    "gdc.search": {
        "name": "搜索",
        "source": "search",
        "extras": ("search",),
    },
}


def year_options(count: int = 21) -> list[str]:
    """年份下拉选项：今年往前 count 年（新版在前）。"""
    this_year = date.today().year
    return [str(this_year - i) for i in range(count)]


def genre_options(vtype: str) -> list[str]:
    return [name for name, _ in GENRES.get(vtype, [])]


def genre_id(vtype: str, name: str) -> int | None:
    for n, gid in GENRES.get(vtype, []):
        if n == name:
            return gid
    return None
