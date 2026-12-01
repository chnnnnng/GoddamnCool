"""运行时可编辑配置：管理员在 /admin 页面修改，存 DB settings 表并热生效。

优先级：DB settings > config 默认值（环境变量）。进程内缓存避免每请求查库，
管理员保存后立即刷新缓存。白名单外的键拒绝写入。
"""
import logging

from . import config, db

log = logging.getLogger(__name__)

# 可编辑配置白名单：键 -> 类型（bool 不允许；数值需 >= 0）
EDITABLE: dict[str, type] = {
    "APP_NAME": str,                # 产品名（页面标题/品牌/Stremio Add-on 名）
    "ADDON_ID": str,                # Stremio Add-on 唯一标识
    "ADDON_DESCRIPTION": str,       # Stremio Add-on 描述
    "ADDON_ICON": str,              # Stremio Add-on 图标 URL
    "LITE_DAILY_SEARCH_LIMIT": int, # Lite 用户每日搜索次数上限
    "LITE_DAILY_TRANSFER_LIMIT": int,  # Lite 用户每日转存次数上限
    "LITE_DAILY_STREAMING_LIMIT": int, # Lite 用户每日 Stremio 在线播放次数上限
    "LITE_DAILY_STREMIO_SEARCH_LIMIT": int,  # Lite 用户每日 Stremio 目录搜索次数上限
    "ABUSE_GUARD_ENABLED": bool,    # 反滥用总开关
    "ABUSE_BAN_HOURS": int,         # 二级处罚：封禁小时数
    "ABUSE_ESCALATE_HOURS": int,    # 三级处罚：累犯封禁小时数
    "ABUSE_COOLDOWN_MINUTES": int,  # 一级处罚：短冷却分钟数
    "ABUSE_STRIKE_WINDOW": int,     # 分级计数窗口秒数
    "ABUSE_RATE_LIMIT": int,        # 全部 /s/ 与 /api/ 请求每分钟上限（0 关闭）
    "ABUSE_HEAVY_LIMIT": int,       # 取流/搜索/转存等高价请求每分钟上限（0 关闭）
    "ABUSE_IP_LIMIT": int,          # 窗口内允许的不同网络前缀数（0 关闭多地检测）
    "ABUSE_IP_WINDOW": int,         # 多地检测窗口秒数
    "ABUSE_COMBO_IP_LIMIT": int,    # 高置信度组合：网络数阈值
    "ABUSE_COMBO_UA_LIMIT": int,    # 高置信度组合：客户端标识数阈值
    "LOGIN_MAX_FAILURES": int,      # 同一 IP 登录失败次数上限
    "LOGIN_WINDOW": int,            # 登录失败计数窗口秒数
    "LOGIN_BLOCK_MINUTES": int,     # 登录失败超限后封锁分钟数
    "SEARCH_LIMIT": int,            # 单次搜索返回候选数上限
    "INSPECT_TOP_N": int,           # 普通链：TOP N alive 候选做 inspect_share（规格排序前的匹配度排序上取）
    "MIN_VIDEO_SIZE_H": float,      # 普通链：小于此 GB 数的候选归"存疑"档（0 关闭）
    "SEARCH_CACHE_TTL": int,        # 搜索结果缓存秒数（0 关闭）
    "MATCH_THRESHOLD": float,       # 文件名匹配阈值
    "TRANSFER_DIR": str,            # 转存目标目录名（网盘根目录下）
    "PANSOU_BASE_URL": str,         # PanSou 聚合搜索地址
    "PANSOU_USERNAME": str,         # PanSou 登录用户名（有鉴权实例必填；留空视为公开实例）
    "PANSOU_PASSWORD": str,         # PanSou 登录密码（回显打码；留空则不鉴权）
    "META_PROVIDER": str,           # 元数据源：tmdb（默认）/ 未来可扩展 douban/omdb
    "TMDB_API_KEY": str,            # TMDB API Key（管理员统一填写，用户不可见）
    "CATALOG_ENABLED": bool,        # 是否对外提供 Stremio catalog（自带目录）
    "META_ENABLED": bool,           # 是否对外提供 Stremio meta（自带详情）
    "META_VIDEOS_ENABLED": bool,    # 剧集 meta 是否返回分集列表（关闭可省 TMDB 调用）
    "CATALOG_PAGE_SIZE": int,       # catalog 单页返回条数
    "CATALOG_CACHE_TTL": int,       # 热门/高分目录缓存秒数
    "CATALOG_SEARCH_TTL": int,      # 搜索目录缓存秒数
    "CATALOG_REGION": str,          # catalog/meta 语言（如 zh-CN）
    "LLM_API_BASE": str,            # 大语言模型 API 地址（OpenAI 兼容，留空禁用 AI 功能）
    "LLM_API_KEY": str,             # 大语言模型 API Key（管理员统一填写，回显打码）
    "LLM_MODEL": str,               # 大语言模型名称（如 gpt-4o-mini / qwen-plus）
    "LLM_REVIEW_TOP_N": int,          # REVIEW 阶段最多送几个 alive 候选给 AI（按匹配度降序）
    "LLM_DEEPPARSE_TOP_N": int,          # DEEPPARSE 阶段最多解析几个 keep=true 候选（按 AI 评分降序）
    "API_LOG_DETAILS": bool,             # 开启 API 调用完整 request/response 日志
    "DRPYS_ENABLED": bool,               # drpys 直链取链总开关
    "DRPYS_IN_STREMIO": bool,            # 网盘未命中时是否追加 drpys 直链到 Stremio
    "DRPYS_BASE_URL": str,               # drpys 服务地址
    "DRPYS_API_PWD": str,                # drpys API 密码（服务端专用，回显打码）
    "DRPYS_ADMIN_USER": str,             # drpys 管理用户名（源可用度上报用）
    "DRPYS_ADMIN_PASS": str,             # drpys 管理密码（回显打码）
    "DRPYS_SUB": str,                    # /config 默认订阅码（如 you）
    "DRPYS_MAX_SITES": int,              # 不指定源时最多搜索多少个源（0=全部）
    "DRPYS_WORKERS": int,                # 并发搜索线程/协程数
    "DRPYS_TIMEOUT": float,              # 单次请求超时秒数
    "DRPYS_LIMIT": int,                  # 最多从多少个源获取有效直链（源数量，不是搜索条目数）
    "DRPYS_SOURCE_ITEM_LIMIT": int,      # 单源最多对多少个搜索命中条目抓详情/播放地址
    "DRPYS_MAX_LINKS": int,              # 最多输出多少条直链
    "DRPYS_CHECK": bool,                 # 是否做 HEAD/GET 可达性检查
    "DRPYS_CHECK_TIMEOUT": float,        # 可达性检查超时秒数
    "DRPYS_REPORT_USAGE": bool,          # 是否上报源可用度
    "DRPYS_CACHE_TTL": float,            # 直链缓存秒数（0 关闭）
    "DRPYS_STREAM_LINKS": int,           # Stremio 兜底最多追加几条直链
}

# 允许留空的字符串配置（留空含义见 META）
_ALLOW_EMPTY = {"TRANSFER_DIR", "PANSOU_BASE_URL",
                "PANSOU_USERNAME", "PANSOU_PASSWORD",
                "TMDB_API_KEY",
                "ADDON_DESCRIPTION", "ADDON_ICON",
                "LLM_API_BASE", "LLM_API_KEY", "LLM_MODEL",
                 "DRPYS_BASE_URL", "DRPYS_API_PWD",
                 "DRPYS_ADMIN_USER", "DRPYS_ADMIN_PASS", "DRPYS_SUB"}

# 管理页展示用中文说明
SETTINGS_META: dict[str, str] = {
    "APP_NAME": "产品名称（页面标题 / 顶栏品牌 / Stremio Add-on 名）",
    "ADDON_ID": "Stremio Add-on 唯一标识（修改后 Stremio 会视为全新 Add-on，需重新安装）",
    "ADDON_DESCRIPTION": "Stremio Add-on 描述（留空用默认文案）",
    "ADDON_ICON": "Stremio Add-on 图标 URL（留空不显示图标）",
    "LITE_DAILY_SEARCH_LIMIT": "Lite 用户每日搜索次数上限（Pro 不限）",
    "LITE_DAILY_TRANSFER_LIMIT": "Lite 用户每日转存次数上限（Pro 不限）",
    "LITE_DAILY_STREAMING_LIMIT": "Lite 用户每日 Stremio 在线播放次数上限（Pro 不限）",
    "LITE_DAILY_STREMIO_SEARCH_LIMIT": "Lite 用户每日 Stremio 目录搜索次数上限（Pro 不限）",
    "ABUSE_GUARD_ENABLED": "反滥用总开关：检测到异常频率/多地共享时按等级短冷却或封禁（管理员不受限；关闭后立即放行已有处罚）",
    "ABUSE_BAN_HOURS": "二级处罚：24 小时内再次违规的封禁小时数（默认 6，范围 1~720）",
    "ABUSE_ESCALATE_HOURS": "三级处罚：24 小时内第三次及以后违规的封禁小时数（默认 168，即 7 天）",
    "ABUSE_COOLDOWN_MINUTES": "一级处罚：首次违规的短冷却分钟数（默认 10；期间网页 API 返回 429）",
    "ABUSE_STRIKE_WINDOW": "分级计数窗口（秒，默认 86400，即 24 小时；窗口过后重新从一级开始）",
    "ABUSE_RATE_LIMIT": "同一用户每分钟全部请求上限（洪泛兜底；0 关闭，默认 300）",
    "ABUSE_HEAVY_LIMIT": "同一用户每分钟取流/搜索/转存等高成本请求上限（0 关闭，默认 20）",
    "ABUSE_IP_LIMIT": "同一用户短时间允许多少个不同网络（IPv4 /24、IPv6 /48；0 关闭多地检测，默认 4）",
    "ABUSE_IP_WINDOW": "多地/组合检测的时间窗口（秒，默认 600，即 10 分钟）",
    "ABUSE_COMBO_IP_LIMIT": "高置信度组合：窗口内不同网络数达到该值（默认 3，0 关闭组合检测）",
    "ABUSE_COMBO_UA_LIMIT": "高置信度组合：窗口内不同客户端标识（UA）数达到该值（默认 3）；与网络数同时达标至少按 6 小时档处理",
    "LOGIN_MAX_FAILURES": "登录防爆破：同一 IP 在窗口内失败多少次后封锁（默认 10，0 关闭）",
    "LOGIN_WINDOW": "登录失败计数窗口（秒，默认 300）",
    "LOGIN_BLOCK_MINUTES": "登录失败超限后封锁该 IP 的分钟数（默认 15）",
    "SEARCH_LIMIT": "单次搜索返回的候选数量上限",
    "INSPECT_TOP_N": "普通链：TOP N alive 候选做 inspect_share（按匹配度降序取，admin 可配）",
    "MIN_VIDEO_SIZE_H": "普通链：内容体积小于此 GB 数的候选归「存疑」档（0 关闭体积筛选）",
    "SEARCH_CACHE_TTL": "搜索结果缓存有效期（秒，0 表示关闭缓存）",
    "MATCH_THRESHOLD": "转存时文件名与影片名的匹配阈值（0~1）",
    "TRANSFER_DIR": "默认转存目标目录名（网盘根目录下的文件夹，留空存根目录；用户可在面板自定义）",
    "PANSOU_BASE_URL": "PanSou 聚合搜索服务地址（留空禁用外部搜索）",
    "PANSOU_USERNAME": "PanSou 登录用户名（有鉴权实例必填；留空视为公开实例，不携带 token）",
    "PANSOU_PASSWORD": "PanSou 登录密码（有鉴权实例必填；保存后回显打码，留空不鉴权）",
    "META_PROVIDER": "影视元数据源（默认 tmdb；未来可扩展 douban/omdb，需先在 meta/ 下加派生类并注册）",
    "TMDB_API_KEY": "TMDB API Key（32 位十六进制，管理员统一填写，普通用户不可见）",
    "CATALOG_ENABLED": "是否对外提供 Stremio 目录（catalog）能力（关闭后 Discover 不再显示 GDC 目录）",
    "META_ENABLED": "是否对外提供 Stremio 影片详情（meta）能力（关闭后需依赖其它插件提供详情）",
    "META_VIDEOS_ENABLED": "剧集详情是否返回分集列表（关闭后剧集无法在 Stremio 展开选集）",
    "CATALOG_PAGE_SIZE": "catalog 单页返回条数（Stremio 默认 20）",
    "CATALOG_CACHE_TTL": "热门/高分等目录缓存秒数（默认 172800，即 48 小时）",
    "CATALOG_SEARCH_TTL": "搜索目录缓存秒数（默认 172800，即 48 小时）",
    "CATALOG_REGION": "catalog 目录语言（如 zh-CN；meta 详情始终中英双语）",
    "LLM_API_BASE": "大语言模型 API 地址（OpenAI 兼容，如 https://api.openai.com/v1，"
                    "留空禁用 AI 精选/文件名解析等高级功能）",
    "LLM_API_KEY": "大语言模型 API Key（管理员统一填写，保存后回显打码，普通用户不可见）",
    "LLM_MODEL": "大语言模型名称（如 gpt-4o-mini / qwen-plus / deepseek-chat）",
    "LLM_REVIEW_TOP_N": "AI 精选阶段 1：最多送几个 alive 候选给 AI 做概要甄选（按匹配度降序，默认 10）",
    "LLM_DEEPPARSE_TOP_N": "AI 精选阶段 2：AI 评分后最多选几个 keep=true 候选做详细文件名解析（默认 3）",
    "API_LOG_DETAILS": "API 调用日志：开启后在 admin 「最近 30 条」里可查看完整 request/response（默认关闭，节省存储空间）",
    "DRPYS_ENABLED": "drpys 直链取链总开关（关闭后 API 与 Stremio 兜底均不可用）",
    "DRPYS_IN_STREMIO": "网盘未命中时是否把 drpys 直链作为播放源追加到 Stremio（需配置 API 密码）",
    "DRPYS_BASE_URL": "drpys 服务地址（如 http://127.0.0.1:5757；留空禁用）",
    "DRPYS_API_PWD": "drpys API 密码（服务端专用，保存后回显打码；留空则整个直链能力禁用）",
    "DRPYS_ADMIN_USER": "drpys 管理用户名（仅用于上报源可用度）",
    "DRPYS_ADMIN_PASS": "drpys 管理密码（仅用于上报源可用度，回显打码）",
    "DRPYS_SUB": "drpys /config 默认订阅码（默认 you；留空则不带 sub 参数，API 显式传 subs 时以请求为准）",
    "DRPYS_MAX_SITES": "最多搜索多少个 drpys 源（0 表示全部）",
    "DRPYS_WORKERS": "drpys 搜索并发数",
    "DRPYS_TIMEOUT": "drpys 单次请求超时秒数",
    "DRPYS_LIMIT": "最多从多少个 drpys 源获取有效直链（只限制源数量；达到该数量即停止搜后续源）",
    "DRPYS_SOURCE_ITEM_LIMIT": "单个源搜索命中条目数上限（如一部剧的不同季只对前 N 条抓详情/播放地址；与 DRPYS_LIMIT 无关）",
    "DRPYS_MAX_LINKS": "单次取链最多输出多少条直链",
    "DRPYS_CHECK": "是否对同源代表链接做 HEAD/GET 可达性检查（服务端探测，会拦截私网地址）",
    "DRPYS_CHECK_TIMEOUT": "可达性检查超时秒数",
    "DRPYS_REPORT_USAGE": "是否把产出直链的源上报 drpys 供排序（失败不影响取链）",
    "DRPYS_CACHE_TTL": "直链缓存秒数（默认 86400，即 24 小时；0 表示关闭）",
    "DRPYS_STREAM_LINKS": "Stremio 兜底最多追加几条 drpys 直链",
}

_cache: dict = {}


def load(db_path: str) -> None:
    """启动时把 DB 内的覆盖值读入缓存。"""
    global _cache
    _cache = db.all_settings(db_path)
    if _cache:
        log.info("运行时配置覆盖: %s", {k: v for k, v in _cache.items()})


def get(key: str, default=None):
    """读取配置：DB 覆盖值优先，否则 default 参数，否则 config 默认值。键必须在白名单内。"""
    if key not in EDITABLE:
        raise KeyError(f"未知配置项: {key}")
    typ = EDITABLE[key]
    raw = _cache.get(key, None)
    if raw is None:
        return default if default is not None else getattr(config, key)
    # DB 里存的是字符串，按 EDITABLE 类型转换
    if typ is bool:
        if isinstance(raw, bool): return raw
        return str(raw).strip().lower() in ("1", "true", "yes", "on")
    if typ is int:
        return int(raw)
    if typ is float:
        return float(raw)
    return raw


def set(db_path: str, updates: dict) -> dict:
    """批量写入（白名单 + 类型校验），返回生效后的完整配置。非法键/值抛 ValueError。"""
    checked: dict = {}
    for key, value in updates.items():
        if key not in EDITABLE:
            raise ValueError(f"不支持的配置项: {key}")
        typ = EDITABLE[key]
        if typ is int:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{key} 必须是整数")
        elif typ is float:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} 必须是数字")
        elif typ is bool:
            if isinstance(value, bool):
                pass
            elif isinstance(value, str):
                if value.strip().lower() in ("1", "true", "yes", "on"):
                    value = True
                elif value.strip().lower() in ("0", "false", "no", "off"):
                    value = False
                else:
                    raise ValueError(f"{key} 布尔值解析失败: {value}")
            else:
                raise ValueError(f"{key} 必须是布尔值")
        else:
            if not isinstance(value, str):
                raise ValueError(f"{key} 必须是字符串")
        if isinstance(value, (int, float)) and value < 0:
            raise ValueError(f"{key} 不能为负数")
        if typ is str and key not in _ALLOW_EMPTY and not value.strip():
            raise ValueError(f"{key} 不能为空")
        checked[key] = value
    for key, value in checked.items():
        db.set_setting(db_path, key, value)
        _cache[key] = value
    log.info("配置已更新: %s", checked)
    return snapshot()


def snapshot() -> dict:
    """当前生效的全部白名单配置（管理页回显用）。"""
    return {key: get(key) for key in EDITABLE}
