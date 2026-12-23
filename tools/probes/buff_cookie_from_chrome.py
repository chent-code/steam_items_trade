#!/usr/bin/env python3
"""从本机 Chrome cookie 库提取 BUFF 完整登录态,校验后写入 data/buff_cookie.txt。

存入的是完整 Cookie 头(session / csrf_token / Device-Id / remember_me 等),
只读行情与后续交易接口都可直接使用;不打印 cookie 原文。

用法:
  python3 tools/probes/buff_cookie_from_chrome.py                # 提取+校验+写入
  python3 tools/probes/buff_cookie_from_chrome.py --no-write     # 只检查,不写入
  python3 tools/probes/buff_cookie_from_chrome.py --profile ~/.config/google-chrome/Profile 1

依赖: cryptography、dbus(Linux keyring);Chrome 需已登录 https://buff.163.com/
"""
import argparse
import os
import sys

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "core"))
from chrome_cookies import read_chrome_cookies  # noqa: E402
from paths import DATA_DIR  # noqa: E402

COOKIE_FILE = os.path.join(DATA_DIR, "buff_cookie.txt")
BUFF_API = "https://buff.163.com/api"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def build_header(cookies):
    # 同名 cookie 以较晚过期者为准
    by_name = {}
    for c in cookies:
        host = c.get("host") or ""
        if not host.lstrip(".").endswith("buff.163.com"):
            continue
        prev = by_name.get(c["name"])
        if not prev or (c.get("expires_utc") or 0) >= (prev.get("expires_utc") or 0):
            by_name[c["name"]] = c
    order = ["session", "csrf_token", "Device-Id", "remember_me",
             "Locale-Supported", "game", "qr_code_verify_ticket"]
    names = [n for n in order if n in by_name] + \
            sorted(n for n in by_name if n not in order)
    header = "; ".join(f"{n}={by_name[n]['value']}" for n in names)
    return header, by_name


def validate(header):
    try:
        r = requests.get(
            f"{BUFF_API}/market/goods",
            params={"game": "csgo", "page_num": 1, "page_size": 20,
                    "keyword": "AK-47 | Redline (Field-Tested)"},
            headers={"Cookie": header, "User-Agent": UA,
                     "Accept": "application/json, text/plain, */*",
                     "Referer": "https://buff.163.com/market/csgo"},
            timeout=15)
        d = r.json()
    except Exception as e:  # noqa
        return False, f"请求异常: {type(e).__name__}: {str(e)[:80]}"
    if str(d.get("code")) != "OK":
        return False, f"HTTP {r.status_code} code={d.get('code')} err={d.get('error') or d.get('msg')}"
    items = (d.get("data") or {}).get("items") or []
    return bool(items), f"HTTP {r.status_code} code=OK items={len(items)}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default=None,
                    help="Chrome profile 目录(默认 ~/.config/google-chrome/Default)")
    ap.add_argument("--no-write", action="store_true", help="只检查,不写 data/")
    args = ap.parse_args()

    try:
        cookies = read_chrome_cookies(profile=args.profile, host_like="buff.163.com")
    except Exception as e:  # noqa
        print(f"读取 Chrome cookie 失败: {type(e).__name__}: {str(e)[:120]}")
        return 1
    if not cookies:
        print("未在 Chrome 中找到 buff.163.com cookie,请先在 Chrome 登录 https://buff.163.com/")
        return 1

    header, by_name = build_header(cookies)
    if "session" not in by_name:
        print("缺少 session cookie,请确认已登录 BUFF")
        return 1

    print("== Chrome 中的 BUFF cookie(不打印值) ==")
    for n in sorted(by_name):
        c = by_name[n]
        print(f"  {n:22s} len={len(c['value'])} expires_utc={c.get('expires_utc', 0)}")
    print(f"完整 Cookie 头长度: {len(header)}")

    ok, msg = validate(header)
    print(f"校验: {'成功' if ok else '失败'} ({msg})")
    if not ok:
        return 1
    if args.no_write:
        print("--no-write: 未写入")
        return 0

    tmp = COOKIE_FILE + ".tmp"
    os.makedirs(DATA_DIR, exist_ok=True)
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(header + "\n")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, COOKIE_FILE)
    print(f"已写入 {COOKIE_FILE}(完整 Cookie 头,0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
