#!/usr/bin/env python3
"""Steam cookie 有效性测试:调一次 pricehistory,打印状态码与结果。

默认用价格观测备用账号(--role price);测主账号用 --role trade。
"""
import argparse
import json
import os
import sys
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "core"))
import steam_session  # noqa: E402
from paths import CONFIG_FILE  # noqa: E402


def load_proxy_cfg(args_proxy):
    cfg = {}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            full = json.load(f)
        if full.get("steam_proxy"):
            cfg["steam_proxy"] = full["steam_proxy"]
    except Exception:  # noqa
        pass
    if args_proxy:
        cfg["steam_proxy"] = args_proxy
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", choices=steam_session.ROLES,
                    default=steam_session.ROLE_PRICE,
                    help="price=价格观测备用账号(默认); trade=交易主账号")
    ap.add_argument("--proxy", default=os.environ.get("STEAM_PROXY", ""),
                    help="覆盖 Steam 代理;默认读 config.json 的 steam_proxy / STEAM_PROXY")
    args = ap.parse_args()
    cfg = load_proxy_cfg(args.proxy)

    cookie_path = steam_session.cookie_file(args.role)
    cookie = steam_session.ensure_session(cfg, role=args.role)
    if not cookie:
        print(f"未找到可用 cookie: {cookie_path}(角色 {args.role})")
        sys.exit(1)
    print(f"角色: {args.role} | cookie 文件: {cookie_path}")
    print(f"cookie 长度: {len(cookie)}(不打印原文)")

    name = "AK-47 | Redline (Field-Tested)"
    url = (f"https://steamcommunity.com/market/pricehistory/"
           f"?appid=730&market_hash_name={quote(name)}")
    try:
        r = steam_session.http_get(
            url, cfg=cfg, cookie=cookie, timeout=30, follow=False,
            headers={"User-Agent": steam_session.UA,
                     "Accept": "application/json, text/plain, */*"},
            role=args.role)
    except Exception as e:  # noqa
        print(f"网络异常: {str(e)[:100]}")
        sys.exit(1)
    print(f"HTTP 状态码: {r.status_code}")
    if r.status_code != 200:
        print("失败:非 200,cookie 可能失效或未登录 Steam 社区市场")
        sys.exit(1)
    try:
        data = r.json()
    except Exception:  # noqa
        print("失败:返回不是 JSON")
        sys.exit(1)
    if not data.get("success"):
        print("失败:接口返回 success=false,cookie 可能需要重新复制/续期")
        sys.exit(1)
    prices = data.get("prices") or []
    print(f"成功! 共 {len(prices)} 条历史成交记录")
    for entry in prices[-3:]:
        print(f"  {entry[0]}  价格 {entry[1]}  成交量 {entry[2] if len(entry) > 2 else '?'}")
    print("\ncookie 有效,可以跑收购扫描/调度了")


if __name__ == "__main__":
    main()
