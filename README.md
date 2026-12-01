# GoddamnCool · Stremio 在线流媒体插件

一个自托管的 [Stremio](https://www.stremio.com/) Add-on：按影片/剧集自动聚合公开的
**在线播放直链**（drpys），在 Stremio 里点击即可播放。

本分支是**纯在线流媒体版**：

- 不接入任何网盘账号；
- 不提供网盘分享搜索、候选资源页或转存任务；
- 只保留 Stremio manifest / catalog / meta / stream、TMDB 元数据、drpys 直链取链、
  用户体系、每日配额与反滥用风控。

> 仅聚合第三方公开的在线播放直链，不存储、不转码任何资源文件。请遵守当地法律法规。

## 功能

- **Stremio 协议**：每用户专属 Add-on 地址 `/s/{stream_token}/...`，支持
  `manifest` / `catalog` / `meta` / `stream`，覆盖电影与剧集（含 `tt...:S:E` 分集）。
- **自带目录与详情**：热门、高分、年份等 catalog；TMDB 中英双语标题、年份与分集信息，
  无需再装 Cinemeta。
- **在线直链播放**：从 drpys 多源搜索、详情、播放接口取回可直接播放的 `http(s)` 直链，
  按标题相关性排序，剧集按季集号严格过滤，避免播错集。
- **可达性检查**：可选 HEAD/GET 探测，过滤 403/530 等不可播放链接；只把 `http(s)`
  直链交给播放器。
- **多用户与配额**：注册/登录、Pro/Lite 分级、每人独立 Add-on 令牌、
  每日播放与目录搜索配额。
- **反滥用风控**：账号级滑动窗口限制全部请求与高价请求；多网络/多客户端共享检测；
  分级处罚（短冷却 → 封禁 → 累犯重罚）；Stremio 端始终返回合法空流并附
  `X-Addon-Status`，manifest 始终放行。登录接口另有按来源 IP 的防爆破。
- **管理面板**：用户管理、在线配置、缓存清理、API 调用统计与风控记录。

## 快速开始

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

cp .env.example .env
# 编辑 .env：
#   SECRET_KEY  → 随机长字符串
#   ADMIN_TOKEN → 注册邀请码（首个注册用户会成为管理员）
#   BASE_URL    → 对外访问地址，如 https://cool.example.com
#   TMDB_API_KEY / DRPYS_API_PWD 见下

.venv/bin/python -m app.main        # 默认 0.0.0.0:8000
```

TMDB API key 也可放在项目根目录的 `TMDB_API_KEY` 文件（一行纯文本）。

drpys 直链服务需单独部署（默认 `http://127.0.0.1:5757`），并在 `.env` 或
`/admin` 中填写 `DRPYS_API_PWD`。未配置密码时插件不会发起任何取链请求。

## 使用

1. 浏览器打开 `http://<host>:<port>/`，用邀请码注册；首个用户自动成为管理员。
2. 登录后进入 `/panel`，复制专属 Add-on 地址：
   `http://<host>:<port>/s/<stream_token>/manifest.json`。
3. 在 Stremio → Add-ons → Community Plugins → URL 中粘贴安装。
4. 浏览内置目录或搜索影片，进入详情后选择播放源即可。

> http 源仅桌面端/TV 可用（需要内置服务器转发请求头）；Web 版浏览器无法自定义请求头。

## 架构

```
app/
├── main.py            FastAPI 组装、反滥用中间件、静态资源挂载
├── config.py          .env / 环境变量 / 根目录文件配置
├── settings.py        /admin 可在线修改的配置白名单
├── db.py              SQLite：TMDB 缓存、直链缓存、用户、会话、配额、风控、配置
├── auth.py            密码哈希、会话令牌、Add-on 令牌
├── abuse.py           反滥用与登录防爆破
├── meta/              TMDB 元数据与 Stremio catalog/meta 转换
├── play_urls/         drpys 取链：协议、解析、可达性检查、多源编排
├── stream_service.py  IMDb ID → TMDB 元数据 → drpys 直链 → Stremio Stream
├── stremio_routes.py  /s/{token}/manifest|catalog|meta|stream
├── auth_routes.py     注册 / 登录 / 会话 / 页面路由
├── user_routes.py     修改密码 / 轮换 Add-on 令牌
├── admin_routes.py    用户管理、在线配置、缓存与统计
└── name_parser.py     文件名季集解析（剧集过滤依赖）
web/                   原生 HTML/CSS/JS（landing / login / panel / admin）
```

## 配置

全部可调项见 `.env.example`，常用项：

| 配置 | 说明 |
| --- | --- |
| `SECRET_KEY` / `ADMIN_TOKEN` | 必填；会话密钥与注册邀请码 |
| `BASE_URL` | 生成 Add-on 地址的前缀 |
| `TMDB_API_KEY` | TMDB v3 API key |
| `DRPYS_API_PWD` | drpys API 密码；留空则关闭取链 |
| `DRPYS_STREAM_LINKS` | 每次最多返回几条直链 |
| `DRPYS_CHECK` | 是否做可达性检查 |
| `LITE_DAILY_STREAMING_LIMIT` | Lite 用户每日播放次数 |
| `LITE_DAILY_STREMIO_SEARCH_LIMIT` | Lite 用户每日目录搜索次数 |
| `ABUSE_*` | 反滥用阈值与处罚时长 |

`/admin` 中修改的配置会写入 SQLite 并立即生效，优先级高于环境变量。

## 测试

```bash
PYTHONPATH=. .venv/bin/python -m pytest -q
```

覆盖：Stremio manifest/stream 契约、drpys 直链过滤与剧集匹配、TMDB 双语元数据、
目录与搜索配额、认证/用户面板、管理员配置、反滥用分级与登录防爆破、文件名解析。

## 运维

```bash
systemctl restart goddamncool
curl -s http://127.0.0.1:8000/health
```

生产环境由 systemd 管理服务，Caddy 反向代理到 `127.0.0.1:8000`。
更完整的部署与排障说明见 [docs/HANDOVER.md](docs/HANDOVER.md)。

## 旧版（网盘搜索 / 转存）

包含 PanSou 网盘搜索、候选资源、自动转存与夸克网盘播放的完整历史版本保留在
`legacy` 分支：

```bash
git switch legacy
```
