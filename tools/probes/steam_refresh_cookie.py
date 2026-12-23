#!/usr/bin/env python3
"""用 refresh token 续期 Steam web 会话(steamLoginSecure),无需重新抓 cookie。

背景:
    steamLoginSecure = <steamid>||<access token>,access token 约 24h 过期;
    steamRefresh_steam = <steamid>||<refresh token>,约半年有效。
    本脚本用后者走浏览器同款 ajaxrefresh -> settoken 流程换新 access token。

用法:
    python tools/probes/steam_refresh_cookie.py --check
    python tools/probes/steam_refresh_cookie.py --role price --check   # 备用观测账号
    python tools/probes/steam_refresh_cookie.py --role trade --check   # 交易主账号(默认)
    python tools/probes/steam_refresh_cookie.py --proxy socks5h://127.0.0.1:10808
    python tools/probes/steam_refresh_cookie.py --role price --proxy socks5h://127.0.0.1:10808 --verify

    # 每日/每 12 小时跑一次(示例,主账号与备用账号各跑一次):
    # 0 */12 * * * cd /path/to/steam_items_trade && \
    #   python3 tools/probes/steam_refresh_cookie.py --role price --proxy socks5h://127.0.0.1:10808 \
    #   >> data/logs/steam_refresh.log 2>&1

依赖:
    系统 curl(Windows 10+/Linux/macOS 自带);不需要 pip 包。
    --proxy 支持 socks5h:// / http://;不传则读 STEAM_PROXY / data/config.json 的
    steam_proxy;都没有则直连(需本机能访问 Steam)。

安全:
    不打印 token;临时 cookie/config 文件 0600 并在退出时删除。
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "core"))
import steam_session  # noqa: E402
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def jwt_payload(value):
    try:
        raw = value
        for sep in ("%7C%7C", "||"):
            if sep in raw:
                raw = raw.split(sep, 1)[1]
                break
        p = raw.split(".")[1]
        p += "=" * (-len(p) % 4)
        return json.loads(base64.urlsafe_b64decode(p))
    except Exception:  # noqa
        return {}


def exp_text(value):
    exp = int(jwt_payload(value).get("exp") or 0)
    return datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S") if exp else "未知"


def steamid_of(value):
    for sep in ("%7C%7C", "||"):
        if sep in value:
            return value.split(sep, 1)[0]
    return ""


def load_cookie_file(path):
    lines = [l.strip() for l in open(path, encoding="utf-8") if l.strip()]
    if len(lines) < 2:
        raise SystemExit(f"{path} 需要两行:steamLoginSecure / steamRefresh_steam")
    access = lines[0]
    refresh = lines[1]
    if "steamLoginSecure=" in access:
        access = access.split("steamLoginSecure=", 1)[1].split(";", 1)[0].strip()
    if "steamRefresh_steam=" in refresh:
        refresh = refresh.split("steamRefresh_steam=", 1)[1].split(";", 1)[0].strip()
    sid = steamid_of(access) or steamid_of(refresh)
    if "%7C%7C" not in refresh and "||" not in refresh and sid:
        refresh = f"{sid}%7C%7C{refresh}"
    return access, refresh


def write_cookie_file(path, access, refresh):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(access + "\n" + refresh + "\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def make_jar(tmpdir, refresh, sessionid=""):
    """Netscape cookie jar: 只放 refresh(+ sessionid),不放旧 access。
    这样 settoken 后 jar 里出现的 steamLoginSecure 一定是新的。"""
    path = os.path.join(tmpdir, "cookies.txt")
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Netscape HTTP Cookie File\n")
        f.write(f"login.steampowered.com\tFALSE\t/\tTRUE\t0\tsteamRefresh_steam\t{refresh}\n")
        if sessionid:
            f.write(f"steamcommunity.com\tFALSE\t/\tTRUE\t0\tsessionid\t{sessionid}\n")
    os.chmod(path, 0o600)
    return path


def curl(args, proxy):
    cmd = ["curl", "-sS", "--compressed", "--max-time", "30"]
    if proxy:
        if proxy.startswith("socks5h://"):
            cmd += ["--socks5-hostname", proxy[len("socks5h://"):]]
        elif proxy.startswith("socks5://"):
            cmd += ["--socks5-hostname", proxy[len("socks5://"):]]
        else:
            cmd += ["--proxy", proxy]
    cmd += args
    return subprocess.run(cmd, capture_output=True)


def jar_cookies(path):
    out = {}
    if not os.path.exists(path):
        return out
    for ln in open(path, encoding="utf-8", errors="replace"):
        ln = ln.rstrip("\n")
        if not ln:
            continue
        if ln.startswith("#HttpOnly_"):
            ln = ln[len("#HttpOnly_"):]
        elif ln.startswith("#"):
            continue
        parts = ln.split("\t")
        if len(parts) >= 7 and parts[5]:
            out.setdefault(parts[5], []).append(parts[6])
    return out


def refresh_once(access, refresh, proxy, verify=False, session_file=None):
    tmpdir = tempfile.mkdtemp(prefix="steamrefresh_")
    try:
        sessionid = ""
        if session_file and os.path.exists(session_file):
            sessionid = open(session_file, encoding="utf-8").read().strip()
        jar = make_jar(tmpdir, refresh, sessionid)
        # 1) ajaxrefresh
        r1 = curl(["-A", UA,
                   "-H", "Origin: https://steamcommunity.com",
                   "-H", "Referer: https://steamcommunity.com/",
                   "-H", "X-Requested-With: XMLHttpRequest",
                   "-H", "Accept: application/json, text/plain, */*",
                   "-b", jar, "-c", jar,
                   "-F", "redir=https://steamcommunity.com",
                   "https://login.steampowered.com/jwt/ajaxrefresh"], proxy)
        if r1.returncode != 0:
            return None, None, f"ajaxrefresh curl 失败: {r1.stderr.decode('utf-8', 'replace')[:120]}"
        try:
            j = json.loads(r1.stdout.decode("utf-8", "replace"))
        except Exception:
            return None, None, "ajaxrefresh 返回非 JSON(可能被风控/代理拦截)"
        if not all(k in j for k in ("steamID", "nonce", "auth")):
            return None, None, f"ajaxrefresh 响应异常: {str(j)[:160]}"

        # 2) settoken(用 curl config,避免 auth 出现在进程参数里)
        cfg = os.path.join(tmpdir, "curl.cfg")
        with open(cfg, "w", encoding="utf-8", newline="\n") as f:
            f.write('header = "Origin: https://steamcommunity.com"\n')
            f.write('header = "Referer: https://steamcommunity.com/"\n')
            f.write(f'header = "User-Agent: {UA}"\n')
            f.write(f'form = "steamID={j["steamID"]}"\n')
            f.write(f'form = "nonce={j["nonce"]}"\n')
            f.write(f'form = "redir={j.get("redir") or "https://steamcommunity.com"}"\n')
            f.write(f'form = "auth={j["auth"]}"\n')
        os.chmod(cfg, 0o600)
        hdr = os.path.join(tmpdir, "headers.txt")
        r2 = curl(["-b", jar, "-c", jar, "-D", hdr, "--config", cfg,
                   "https://steamcommunity.com/login/settoken"], proxy)
        if r2.returncode != 0:
            return None, None, f"settoken curl 失败: {r2.stderr.decode('utf-8', 'replace')[:120]}"

        cks = jar_cookies(jar)
        new_access = (cks.get("steamLoginSecure") or [None])[0]
        new_refresh = (cks.get("steamRefresh_steam") or [None])[0]
        if not new_access:
            # 兜底:从 Set-Cookie 头解析
            text = open(hdr, encoding="utf-8", errors="replace").read()
            m = re.search(r"steamLoginSecure=([^;\r\n]+)", text)
            if m:
                new_access = m.group(1)
        if not new_access:
            return None, None, "settoken 未返回新的 steamLoginSecure(刷新令牌可能已失效)"
        if new_access == access:
            return None, None, "settoken 返回的仍是旧 access token,未真正续期"
        if new_refresh and "%7C%7C" not in new_refresh and "||" not in new_refresh:
            sid = steamid_of(new_access) or j.get("steamID")
            new_refresh = f"{sid}%7C%7C{new_refresh}"

        if verify:
            vjar = os.path.join(tmpdir, "verify.txt")
            with open(vjar, "w", encoding="utf-8", newline="\n") as f:
                f.write("# Netscape HTTP Cookie File\n")
                f.write(f"steamcommunity.com\tFALSE\t/\tTRUE\t0\tsteamLoginSecure\t{new_access}\n")
            os.chmod(vjar, 0o600)
            import urllib.parse
            name = urllib.parse.quote("AK-47 | Redline (Field-Tested)")
            url = f"https://steamcommunity.com/market/pricehistory/?appid=730&market_hash_name={name}"
            r3 = curl(["-A", UA, "-b", vjar, "-w", "\n__HTTP__%{http_code}", url], proxy)
            text = r3.stdout.decode("utf-8", "replace")
            body, _, code = text.rpartition("__HTTP__")
            try:
                ok = json.loads(body).get("success")
            except Exception:
                ok = None
            if code.strip() != "200" or ok is not True:
                return new_access, new_refresh, f"续期成功但 pricehistory 验证失败(HTTP {code.strip()}, success={ok})"
        return new_access, new_refresh, "OK"
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def config_proxy():
    try:
        with open(os.path.join(ROOT, "data", "config.json"), encoding="utf-8") as f:
            return (json.load(f).get("steam_proxy") or "").strip()
    except Exception:  # noqa
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", choices=steam_session.ROLES,
                    default=steam_session.ROLE_TRADE,
                    help="trade=交易主账号(默认); price=价格观测备用账号")
    ap.add_argument("--cookie-file", default=None,
                    help="覆盖角色默认 cookie 文件路径")
    ap.add_argument("--session-file", default=None,
                    help="覆盖角色默认 sessionid 文件路径")
    ap.add_argument("--proxy", default=os.environ.get("STEAM_PROXY") or config_proxy(),
                    help="socks5h://127.0.0.1:10808 或 http://...;"
                         "默认读 STEAM_PROXY / config.json 的 steam_proxy")
    ap.add_argument("--check", action="store_true", help="只看当前过期时间,不刷新")
    ap.add_argument("--verify", action="store_true", help="刷新后调一次 pricehistory 验证")
    args = ap.parse_args()

    cookie_file = args.cookie_file or steam_session.cookie_file(args.role)
    if args.session_file:
        session_file = args.session_file
    elif args.cookie_file:
        session_file = os.path.join(os.path.dirname(args.cookie_file), "steam_sessionid.txt")
    else:
        session_file = steam_session.session_file(args.role)

    if not os.path.exists(cookie_file):
        sys.exit(f"找不到 {cookie_file}(角色 {args.role};"
                 "可先用 steam_cookie_from_chrome.py / steam_qr_login.py 提取)")
    access, refresh = load_cookie_file(cookie_file)
    print(f"角色: {args.role}")
    print(f"cookie: {cookie_file}")
    print(f"  steamid     : {steamid_of(access) or steamid_of(refresh) or '?'}")
    print(f"  access exp  : {exp_text(access)}")
    print(f"  refresh exp : {exp_text(refresh)}")
    r_exp = int(jwt_payload(refresh).get("exp") or 0)
    if r_exp and r_exp - time.time() < 30 * 86400:
        print(f"  [警告] refresh token 将在 {(r_exp - time.time()) / 86400:.0f} 天内过期,"
              "请重新从 Chrome 提取(steam_cookie_from_chrome.py)")
    if args.check:
        return 0

    new_access, new_refresh, msg = refresh_once(
        access, refresh, args.proxy, args.verify, session_file=session_file)
    print(f"refresh: {msg}")
    if not new_access:
        return 1
    refresh = new_refresh or refresh
    write_cookie_file(cookie_file, new_access, refresh)
    print(f"  new access exp  : {exp_text(new_access)}")
    print(f"  refresh exp     : {exp_text(refresh)}")
    print(f"  已回写 {cookie_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
