"""环境配置。所有可调项集中在 .env / 环境变量，代码不硬编码凭证。"""
import os
from pathlib import Path


def _load_dotenv() -> None:
    """极简 .env 加载器（避免引入 python-dotenv 依赖）。已有环境变量优先。"""
    path = Path(__file__).resolve().parent.parent / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

SECRET_KEY: str = os.environ.get("SECRET_KEY", "")
ADMIN_TOKEN: str = os.environ.get("ADMIN_TOKEN", "")
DB_PATH: str = os.environ.get("DB_PATH", "data/quark_stremio.db")
HOST: str = os.environ.get("HOST", "0.0.0.0")
PORT: int = int(os.environ.get("PORT", "8000"))
# 对外可访问的基础地址（生成 Add-on 地址与引导链接用），如 http://47.117.135.164
BASE_URL: str = os.environ.get("BASE_URL", "").rstrip("/")
# 前端静态资源目录（前后端分离：HTML/CSS/JS 为独立文件，后端仅提供 JSON API 与静态服务）
WEB_DIR = Path(__file__).resolve().parent.parent / "web"

ADDON_ID = "community.goddamncool.stremio"
ADDON_VERSION = "0.4.7"
# 产品名称：页面标题 / 顶栏品牌 / Stremio Add-on 名称统一使用（.env APP_NAME 可改）
APP_NAME: str = os.environ.get("APP_NAME", "GoddamnCool!")
ADDON_NAME = APP_NAME
ADDON_DESCRIPTION = "在 Stremio 中直接观看在线流媒体资源（drpys 直链聚合）"
ADDON_CONTACT_EMAIL = ""
# Stremio Add-on 图标 URL（.env 可设默认；管理员可在 /admin 在线修改）
ADDON_ICON: str = os.environ.get("ADDON_ICON", "")


def _read_root_file(name: str) -> str:
    """读取项目根目录下的文本文件（去空白）；不存在返回空串。"""
    try:
        return (Path(__file__).resolve().parent.parent / name).read_text(
            encoding="utf-8").strip()
    except OSError:
        return ""


# 元数据（TMDB）：API key 优先取环境变量，其次项目根目录的 TMDB_API_KEY 文件
TMDB_API_KEY: str = os.environ.get("TMDB_API_KEY", "") or _read_root_file("TMDB_API_KEY")
# api.tmdb.org 是 api.themoviedb.org 的别名，但走 Cloudflare IPv6，
# 不受境内 DNS 污染影响。这是默认 host；走原域名 api.themoviedb.org 时
# TMDBMetaProvider 会自动降级到 CheckTMDB IP。
TMDB_BASE = "https://api.tmdb.org/3"
TMDB_API_HOST = "api.tmdb.org"
# 双语名/季集缓存有效期（秒）；默认 48 小时
TMDB_META_TTL: float = float(os.environ.get("TMDB_META_TTL", str(48 * 3600)))
# CheckTMDB（github.com/cnwikee/CheckTMDB）：每日更新的 TMDB 可用 IP hosts 表，
# 解决境内 api.themoviedb.org DNS 污染。github raw 境内常超时，走 jsdelivr CDN。
CHECKTMDB_HOSTS_URL = ("https://cdn.jsdelivr.net/gh/cnwikee/CheckTMDB@main/"
                       "Tmdb_host_ipv4")

# 元数据源选择（admin 可在线切换）。默认 tmdb，未来可扩展 douban/omdb 等。
META_PROVIDER: str = os.environ.get("META_PROVIDER", "tmdb")

# Stremio catalog / meta 能力（GoddamnCool 自带目录与详情，无需再装 Cinemeta）
CATALOG_ENABLED: bool = os.environ.get("CATALOG_ENABLED", "1").lower() in ("1", "true", "yes", "on")
META_ENABLED: bool = os.environ.get("META_ENABLED", "1").lower() in ("1", "true", "yes", "on")
META_VIDEOS_ENABLED: bool = os.environ.get("META_VIDEOS_ENABLED", "1").lower() in ("1", "true", "yes", "on")
CATALOG_PAGE_SIZE: int = int(os.environ.get("CATALOG_PAGE_SIZE", "20"))
# 目录列表缓存：默认 48 小时（TMDB 数据库缓存统一 48h）
CATALOG_CACHE_TTL: int = int(os.environ.get("CATALOG_CACHE_TTL", str(48 * 3600)))
CATALOG_SEARCH_TTL: int = int(os.environ.get("CATALOG_SEARCH_TTL", str(48 * 3600)))
CATALOG_REGION: str = os.environ.get("CATALOG_REGION", "zh-CN")

# Lite 用户每日 Stremio 在线播放次数上限（Pro/管理员不限；管理员可在 /admin 页面在线修改）
LITE_DAILY_STREAMING_LIMIT: int = int(os.environ.get("LITE_DAILY_STREAMING_LIMIT", "50"))
# Lite 用户每日 Stremio 目录搜索次数上限（Pro/管理员不限；管理员可在 /admin 页面在线修改）
LITE_DAILY_STREMIO_SEARCH_LIMIT: int = int(os.environ.get("LITE_DAILY_STREMIO_SEARCH_LIMIT", "50"))
# 反滥用：异常频率 / 多地共享 / 登录撞库（管理员不受限）。
# 阈值刻意留足正常客户端余量：实测 Stremio 原生客户端浏览目录峰值约 46 次/分钟，
# 而取流峰值仅 4 次/分钟，因此洪泛阈值 300、高价请求阈值 20。
# 处罚分级：首次短冷却 → 24 小时内再犯封禁 → 累犯重罚。
ABUSE_GUARD_ENABLED: bool = os.environ.get("ABUSE_GUARD_ENABLED", "1").lower() in ("1", "true", "yes", "on")
ABUSE_BAN_HOURS: int = int(os.environ.get("ABUSE_BAN_HOURS", "6"))
ABUSE_ESCALATE_HOURS: int = int(os.environ.get("ABUSE_ESCALATE_HOURS", str(24 * 7)))
ABUSE_COOLDOWN_MINUTES: int = int(os.environ.get("ABUSE_COOLDOWN_MINUTES", "10"))
ABUSE_STRIKE_WINDOW: int = int(os.environ.get("ABUSE_STRIKE_WINDOW", str(24 * 3600)))
ABUSE_RATE_LIMIT: int = int(os.environ.get("ABUSE_RATE_LIMIT", "300"))
ABUSE_HEAVY_LIMIT: int = int(os.environ.get("ABUSE_HEAVY_LIMIT", "20"))
ABUSE_IP_LIMIT: int = int(os.environ.get("ABUSE_IP_LIMIT", "4"))
ABUSE_IP_WINDOW: int = int(os.environ.get("ABUSE_IP_WINDOW", "600"))
# 同一账号同时出现多个网络 + 多个客户端标识 → 高置信度账号共享，直接按 6h 档处理
ABUSE_COMBO_IP_LIMIT: int = int(os.environ.get("ABUSE_COMBO_IP_LIMIT", "3"))
ABUSE_COMBO_UA_LIMIT: int = int(os.environ.get("ABUSE_COMBO_UA_LIMIT", "3"))
# 登录防爆破：同一 IP 在窗口内失败 N 次后封锁一段时间（不封账号）
LOGIN_MAX_FAILURES: int = int(os.environ.get("LOGIN_MAX_FAILURES", "10"))
LOGIN_WINDOW: int = int(os.environ.get("LOGIN_WINDOW", "300"))
LOGIN_BLOCK_MINUTES: int = int(os.environ.get("LOGIN_BLOCK_MINUTES", "15"))

# drpys 直链取链：外部 drpys 服务（/config → 搜索 → detail → play）提供可直接播放的链接。
# 凭据只在服务端使用，绝不回传前端；未配置 DRPYS_API_PWD 时 Stremio 不返回任何流。
DRPYS_ENABLED: bool = os.environ.get("DRPYS_ENABLED", "1").lower() in ("1", "true", "yes", "on")
DRPYS_IN_STREMIO: bool = os.environ.get("DRPYS_IN_STREMIO", "1").lower() in ("1", "true", "yes", "on")
DRPYS_BASE_URL: str = os.environ.get("DRPYS_BASE_URL", "http://127.0.0.1:5757").rstrip("/")
DRPYS_API_PWD: str = os.environ.get("DRPYS_API_PWD", "")
DRPYS_ADMIN_USER: str = os.environ.get("DRPYS_ADMIN_USER", "admin")
DRPYS_ADMIN_PASS: str = os.environ.get("DRPYS_ADMIN_PASS", "")
# /config 默认订阅码；留空表示不带 sub 参数
DRPYS_SUB: str = os.environ.get("DRPYS_SUB", "you")
DRPYS_MAX_SITES: int = int(os.environ.get("DRPYS_MAX_SITES", "30"))
DRPYS_WORKERS: int = int(os.environ.get("DRPYS_WORKERS", "8"))
DRPYS_TIMEOUT: float = float(os.environ.get("DRPYS_TIMEOUT", "20"))
# DRPYS_LIMIT 只限制“有效源”数量；单源搜索条目数由 DRPYS_SOURCE_ITEM_LIMIT 单独限制
DRPYS_LIMIT: int = int(os.environ.get("DRPYS_LIMIT", "5"))
DRPYS_SOURCE_ITEM_LIMIT: int = int(os.environ.get("DRPYS_SOURCE_ITEM_LIMIT", "6"))
DRPYS_MAX_LINKS: int = int(os.environ.get("DRPYS_MAX_LINKS", "20"))
DRPYS_CHECK: bool = os.environ.get("DRPYS_CHECK", "0").lower() in ("1", "true", "yes", "on")
DRPYS_CHECK_TIMEOUT: float = float(os.environ.get("DRPYS_CHECK_TIMEOUT", "10"))
DRPYS_REPORT_USAGE: bool = os.environ.get("DRPYS_REPORT_USAGE", "1").lower() in ("1", "true", "yes", "on")
# 直链缓存默认 24 小时（0 关闭）
DRPYS_CACHE_TTL: float = float(os.environ.get("DRPYS_CACHE_TTL", str(24 * 3600)))
# Stremio 每次最多返回几条 drpys 直链
DRPYS_STREAM_LINKS: int = int(os.environ.get("DRPYS_STREAM_LINKS", "3"))

# M3U8 插播广告检测/去除（实验）：检测仅标记，去除会通过本地代理重写播放列表
M3U8_AD_DETECT_ENABLED: bool = os.environ.get("M3U8_AD_DETECT_ENABLED", "1").lower() in ("1", "true", "yes", "on")
M3U8_AD_FILTER_ENABLED: bool = os.environ.get("M3U8_AD_FILTER_ENABLED", "0").lower() in ("1", "true", "yes", "on")
# 检测结果缓存秒数（0 关闭）
M3U8_AD_DETECT_CACHE_TTL: int = int(os.environ.get("M3U8_AD_DETECT_CACHE_TTL", "1800"))

# API 调用详细日志（admin 查看完整 request/response 时用）
# False=关闭, meta 只存 kind/endpoint/success 等基础字段；True=存完整 request/response 摘要
API_LOG_DETAILS: bool = os.environ.get("API_LOG_DETAILS", "false").lower() in ("1", "true", "yes", "on")
# 开启详细日志时，单次请求/响应各截断到 N 字符（0=不截断；内部常量，admin 不可调）
API_LOG_MAX_LEN: int = int(os.environ.get("API_LOG_MAX_LEN", "20000"))


def validate() -> list[str]:
    errors = []
    if not SECRET_KEY:
        errors.append("SECRET_KEY 未设置（生成方式见 .env.example）")
    if not ADMIN_TOKEN:
        errors.append("ADMIN_TOKEN 未设置（用作注册邀请码）")
    return errors
