#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按关键词获取 drpys 可直链播放链接（迁移自 drpys 的同名脚本）。

逻辑全部复用 app.play_urls，本脚本只负责命令行参数与输出。
用法示例：
    python scripts/get_play_url.py 新闻联播
    python scripts/get_play_url.py 庆余年 --source 央视频 --json --check
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="检索 drpys 资源并输出可直接播放的链接")
    parser.add_argument("keyword", help="资源名称关键词，例如：新闻联播")
    parser.add_argument("-s", "--source", action="append", help="限定源（可重复或逗号分隔）")
    parser.add_argument("--sub", action="append", help="订阅码（如 all/tv/pan，可重复）")
    parser.add_argument("--host", help=f"drpys 服务地址，默认 {os.getenv('DRPYS_BASE_URL', 'http://127.0.0.1:5757')}")
    parser.add_argument("--pwd", help="API 密码（默认读 .env 的 DRPYS_API_PWD）")
    parser.add_argument("--admin-user", help="管理用户名（源可用度上报用）")
    parser.add_argument("--admin-pass", help="管理密码（源可用度上报用）")
    parser.add_argument("--env-file", help="指定 .env 文件路径")
    parser.add_argument("--max-sites", type=int, default=30, help="最多搜索多少个源，0=全部")
    parser.add_argument("--workers", type=int, default=8, help="并发搜索数")
    parser.add_argument("--timeout", type=float, default=20.0, help="单次请求超时秒数")
    parser.add_argument("--limit", type=int, default=5, help="最多从多少个源获取直链（不是单源搜索条目数）")
    parser.add_argument("--source-item-limit", type=int, default=None,
                        help="单个源最多抓取多少个搜索命中条目（默认取 Admin 配置 DRPYS_SOURCE_ITEM_LIMIT）")
    parser.add_argument("--max-links", type=int, default=20, help="最多输出多少条直链")
    parser.add_argument("--check", action="store_true", help="对同源代表链接做可达性检查")
    parser.add_argument("--check-timeout", type=float, default=10.0, help="可达性检查超时秒数")
    parser.add_argument("--only-ok", action="store_true", help="配合 --check，只输出检查通过的链接")
    parser.add_argument("--no-cache", action="store_true", help="不使用取链缓存")
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（日志仍写 stderr）")
    return parser


def _load_env_file(path: str) -> None:
    """在导入 app.config 之前把指定 .env 中的变量放入环境（不覆盖已有值）。"""
    file = Path(path)
    if not file.exists():
        return
    for line in file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), value)


def _log(message: str) -> None:
    print(f"[drpys] {message}", file=sys.stderr)


async def _fetch(args) -> dict:
    from app import config, settings
    from app.play_urls.service import PlayUrlService

    # CLI 不经过 app.main，需手动把 Admin 面板写入的配置读入缓存
    settings.load(config.DB_PATH)
    overrides = {
        "DRPYS_BASE_URL": args.host,
        "DRPYS_API_PWD": args.pwd,
        "DRPYS_ADMIN_USER": args.admin_user,
        "DRPYS_ADMIN_PASS": args.admin_pass,
        "DRPYS_CHECK_TIMEOUT": args.check_timeout,
    }
    for key, value in overrides.items():
        if value is not None:
            settings._cache[key] = value
    if not settings.get("DRPYS_API_PWD"):
        raise ValueError("缺少 API 密码：请用 --pwd、环境变量 DRPYS_API_PWD 或 .env / Admin 面板配置")
    service = PlayUrlService()
    return await service.search_many(
        [args.keyword], sources=args.source, subs=args.sub,
        limit=args.limit, source_item_limit=args.source_item_limit,
        max_links=args.max_links, max_sites=args.max_sites,
        workers=args.workers, timeout=args.timeout, check=args.check,
        only_ok=args.only_ok, use_cache=not args.no_cache)


def main() -> int:
    args = build_parser().parse_args()
    positive = [args.timeout, args.check_timeout, args.limit, args.max_links,
                args.workers]
    if args.source_item_limit is not None:
        positive.append(args.source_item_limit)
    if min(positive) <= 0 or args.max_sites < 0:
        _log("参数错误：timeout/limit/source-item-limit/max-links/workers/check-timeout 必须大于 0；max-sites≥0")
        return 2
    if args.env_file:
        _load_env_file(args.env_file)
    try:
        result = asyncio.run(_fetch(args))
    except ValueError as exc:
        _log(f"请求配置错误：{exc}")
        return 2
    for error in result.get("errors", []):
        _log(error)
    links = result.get("links", [])
    if not links:
        _log("没有拿到可直接播放的链接（可能未配置 drpys、源失效或需要二次解析）")
        return 1
    if args.json:
        print(json.dumps(links, ensure_ascii=False, indent=2))
    else:
        print(f"关键词：{result['keyword']}，共 {len(links)} 条播放链接，"
              f"来自 {len(result['sources'])} 个有效源\n")
        for index, item in enumerate(links, 1):
            print(f"{index}. [{item['source']}] {item['title']}")
            print(f"   ID：{item['vod_id']}")
            print(f"   线路：{item['play_from'] or '-'} / 分集：{item['play_title']}")
            print(f"   地址：{item['url']}")
            if item.get("headers"):
                print(f"   请求头：{json.dumps(item['headers'], ensure_ascii=False)}")
            if item.get("check") is not None:
                check = item["check"]
                if check.get("status") is not None:
                    print(f"   可用性：HTTP {check['status']}（{check['ms']}ms，"
                          f"{'通过' if check['ok'] else '失败'}）")
                else:
                    print(f"   可用性：{check.get('error') or '失败'}")
            print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
