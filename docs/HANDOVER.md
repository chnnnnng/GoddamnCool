# 运维交接（纯在线流媒体版）

本文件面向线上维护者。当前 `main` 分支是纯在线流媒体 Stremio 插件；
包含网盘搜索/转存的旧版本在 `legacy` 分支，不在同一套部署中运行。

## 线上拓扑

```
Stremio 客户端
      │
      ▼
Caddy: cool.chng.fun ──反代──▶ GoddamnCool 127.0.0.1:8000 (systemd: goddamncool)
                                      │
                                      ▼
                              drpys 127.0.0.1:5757 (Caddy: drpys.chng.fun)
                                      │
                                      ▼
                                  第三方播放源
```

- 服务进程：`systemd` 管理，服务名 `goddamncool`。
- 反向代理：Caddy 管理 `cool.chng.fun -> 127.0.0.1:8000` 与
  `drpys.chng.fun -> 127.0.0.1:5757`。
- 数据库：SQLite，路径由 `DB_PATH` 指定（默认 `data/quark_stremio.db`）。
- 本分支**不部署** PanSou、不绑定任何网盘账号、不运行转存 Worker。

## 常用命令

```bash
systemctl restart goddamncool
systemctl status goddamncool --no-pager
journalctl -u goddamncool -n 200 --no-pager

# 健康检查
curl -s http://127.0.0.1:8000/health
curl -s https://cool.chng.fun/health

# Caddy 日志（含 client_ip / remote_ip / uri）
journalctl -u caddy -n 200 --no-pager
```

## 部署更新

```bash
cd /root/workspace/GoddamnCool
git pull --ff-only origin main
.venv/bin/pip install -r requirements.txt
systemctl restart goddamncool
curl -s http://127.0.0.1:8000/health
```

启动时会执行 `config.validate()`：缺少 `SECRET_KEY` 或 `ADMIN_TOKEN` 会直接失败。
`db.init()` 会建表并做轻量迁移；`settings.load()` 会把 DB 中的在线配置读入缓存。

## 关键配置

环境变量（`.env`）只是默认值；`/admin` 中保存过的配置存入 SQLite，优先于环境变量。

| 配置 | 作用 |
| --- | --- |
| `SECRET_KEY` | 必填，服务端密钥 |
| `ADMIN_TOKEN` | 必填，注册邀请码 |
| `BASE_URL` | Add-on 地址前缀，如 `https://cool.chng.fun` |
| `TMDB_API_KEY` | TMDB v3 key |
| `DRPYS_BASE_URL` | drpys 服务地址，默认 `http://127.0.0.1:5757` |
| `DRPYS_API_PWD` | drpys API 密码；留空则 Stremio 不返回任何流 |
| `DRPYS_CHECK` / `DRPYS_CHECK_TIMEOUT` | 直链可达性检查 |
| `DRPYS_LIMIT` / `DRPYS_SOURCE_ITEM_LIMIT` / `DRPYS_MAX_LINKS` | 取链配额 |
| `DRPYS_STREAM_LINKS` | 每次展示的直链条数 |
| `DRPYS_CACHE_TTL` | 直链缓存秒数（0 关闭） |
| `LITE_DAILY_STREAMING_LIMIT` | Lite 每日播放配额 |
| `LITE_DAILY_STREMIO_SEARCH_LIMIT` | Lite 每日目录搜索配额 |
| `ABUSE_*` / `LOGIN_*` | 风控与登录防爆破 |

生产 DB 中曾使用的覆盖值（以 `/admin` 实际值为准）：

```
CATALOG_CACHE_TTL=172800
CATALOG_SEARCH_TTL=172800
DRPYS_CACHE_TTL=86400
LITE_DAILY_STREMIO_SEARCH_LIMIT=50
DRPYS_LIMIT=5
DRPYS_STREAM_LINKS=20
DRPYS_CHECK=true
DRPYS_CHECK_TIMEOUT=8
DRPYS_SOURCE_ITEM_LIMIT=6
DRPYS_MAX_LINKS=100
DRPYS_TIMEOUT=5
DRPYS_WORKERS=16
DRPYS_MAX_SITES=0
```

## 反滥用说明

- 中间件只处理 `/s/` 与 `/api/`；`OPTIONS` 与 `manifest.json` 始终放行。
- 管理员账号不参与风控。
- 处罚分级：
  1. 首次：`ABUSE_COOLDOWN_MINUTES`（默认 10 分钟）短冷却；
  2. 24 小时内再犯：`ABUSE_BAN_HOURS`（默认 6 小时）封禁；
  3. 累犯：`ABUSE_ESCALATE_HOURS`（默认 168 小时）。
- 高置信度组合（多个网络 + 多个客户端标识）至少按二级处理。
- 封禁期间：
  - `/stream/` 返回 `200 {"streams": []}` + `X-Addon-Status`；
  - `/catalog/` 返回 `200 {"metas": []}`；
  - `/meta/` 返回 `200 {"meta": {}}`；
  - 网页 API 一级返回 429，二/三级返回 403。
- `client_ip` 只取 `X-Forwarded-For` 最右值，伪造无效。
- 反滥用中间件位于 CORS 外层，封禁响应会手动补跨域头。
- 风控记录在 `/admin` 可查，可对单个用户一键解封。

登录防爆破按来源 IP 统计失败次数，达到 `LOGIN_MAX_FAILURES` 后封锁
`LOGIN_BLOCK_MINUTES` 分钟，返回 429 + `Retry-After`。成功登录会清零计数。

## 数据与清理

- `kv_cache`：目录缓存（`gdc:catalog:`）、搜索去重（`gdc:sq:`）、
  drpys 直链（`drpys:`）。
- `tmdb_cache`：TMDB 双语名/季集。
- `api_calls`：外部调用统计，默认保留 30 天。
- `abuse_events`：风控触发记录。
- `/admin` 可清理全部/直链/目录缓存；API 统计与风控记录有独立清理逻辑。

旧版遗留表（`transfer_tasks`、`user_cookies`、`file_index` 等）不会再被创建或读写；
旧库中即使存在也不会影响新版本运行。

## 已知边界

- Stremio/Nuvio 的 addon 请求约 10 秒超时；drpys 冷启动可能更慢。
  `stream_service` 最多等待约 7 秒，超时先返回已确认直链，后台共享任务继续取链并写缓存。
- 剧集必须能解析出集号且与请求一致才返回；片名也会做最后校验，宁缺毋滥。
- Stremio core 的 `Stream.description` 是 `title` 的 alias，同一对象不能同时出现
  两个字段，否则整条流解析失败；响应层已做兜底剔除。
- 未配置 `DRPYS_API_PWD` 时不会请求 TMDB，也不会伪造引导流。

## 旧版切换

若需临时回到包含网盘搜索/转存的版本：

```bash
git fetch origin
git switch legacy
# 依赖与配置见该分支的 README / .env.example
```

注意两套版本的配置项、数据库表与前端页面不同，切换后需重启服务并核对 `.env`。
