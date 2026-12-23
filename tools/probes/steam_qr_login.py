#!/usr/bin/env python3
"""Steam 一次性登录捕获:浏览器扫码/登录 → 落盘 steamLoginSecure + steamRefresh_steam

必须在能正常访问 Steam 的机器上运行(建议就是跑交易脚本的那台机器,
保证出口 IP 与后续自动刷新一致;refresh token 的 JWT 带 IP 声明,换 IP 会 AccessDenied)。

用法(Windows 示例):
    pip install playwright
    python tools/probes/steam_qr_login.py --role price   # 备用观测账号
    python tools/probes/steam_qr_login.py --role trade   # 交易主账号(默认)

    如果本机没装 Chrome,脚本会提示改用内置 Chromium:
    python -m playwright install chromium

登录方式:
    弹出的浏览器会打开 Steam 登录页,默认就是二维码页;
    用手机 Steam App 扫码确认,或改用账号密码登录均可。
    脚本每 2 秒检查一次 cookie,登录成功自动落盘并退出。

产物(都在 data/,已被 gitignore;按 --role 区分账号):
    trade: steam_cookie.txt / steam_auth.json / steam_browser_profile/
    price: steam_cookie_price.txt / steam_auth_price.json / steam_browser_profile_price/
    cookie 文件第1行 steamLoginSecure,第2行 steamRefresh_steam(完整值)
    auth json 仅元数据(steamid / exp / 时间),不含 token 原文

安全:
    - 不在控制台/日志里打印 token 原文,只打印长度与过期时间
    - 文件权限尽量设为 0600;Windows 上请自行确保 data/ 不在同步盘里
"""
import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sys.exit("缺少 playwright:\n  pip install playwright\n"
             "如果本机没有 Chrome,再执行:\n  python -m playwright install chromium")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(ROOT, "data")
sys.path.insert(0, os.path.join(ROOT, "core"))
import steam_session  # noqa: E402
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def decode_jwt(token_value):
    """从 steamLoginSecure/steamRefresh_steam 的完整值里解 JWT payload。
    值格式: <steamid>%7C%7C<JWT> 或 <steamid>||<JWT>"""
    try:
        raw = token_value
        if "%7C%7C" in raw:
            raw = raw.split("%7C%7C", 1)[1]
        elif "||" in raw:
            raw = raw.split("||", 1)[1]
        payload = raw.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:  # noqa
        return {}


def steamid_of(value):
    for sep in ("%7C%7C", "||"):
        if sep in value:
            return value.split(sep, 1)[0]
    return ""


def exp_text(value):
    exp = int(decode_jwt(value).get("exp") or 0)
    if not exp:
        return "未知"
    return datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S")


def pick_cookie(cookies, name, domain_part):
    hits = [c for c in cookies
            if c.get("name") == name and domain_part in (c.get("domain") or "")]
    return hits[0].get("value") if hits else None


def write_cookie_file(path, access, refresh):
    os.makedirs(os.path.dirname(path) or DATA_DIR, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(access + "\n" + refresh + "\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def refresh_test(refresh_value):
    """用 ajaxrefresh -> settoken 实测 refresh token 是否可用。
    返回 (new_access|None, new_refresh|None, 描述)"""
    try:
        import requests
    except ImportError:
        return None, None, "缺少 requests,跳过实测(pip install requests)"
    b1 = "----SteamProbeRefreshA"
    try:
        r1 = requests.post(
            "https://login.steampowered.com/jwt/ajaxrefresh",
            headers={"Content-Type": f"multipart/form-data; boundary={b1}",
                     "Origin": "https://steamcommunity.com",
                     "Referer": "https://steamcommunity.com/",
                     "User-Agent": UA},
            cookies={"steamRefresh_steam": refresh_value},
            data=(f'--{b1}\r\nContent-Disposition: form-data; name="redir"\r\n\r\n'
                  f'https://steamcommunity.com\r\n--{b1}--\r\n'),
            timeout=30)
        j = r1.json()
    except Exception as e:  # noqa
        return None, None, f"ajaxrefresh 请求失败: {str(e)[:120]}"

    if not all(k in j for k in ("steamID", "nonce", "auth")):
        return None, None, f"ajaxrefresh 响应异常: {str(j)[:160]}"

    new_refresh = None
    for c in r1.cookies:
        if c.name == "steamRefresh_steam":
            new_refresh = c.value

    b2 = "----SteamProbeRefreshB"
    try:
        r2 = requests.post(
            "https://steamcommunity.com/login/settoken",
            headers={"Content-Type": f"multipart/form-data; boundary={b2}",
                     "Origin": "https://steamcommunity.com",
                     "Referer": "https://steamcommunity.com/",
                     "User-Agent": UA},
            data=(f'--{b2}\r\nContent-Disposition: form-data; name="steamID"\r\n\r\n'
                  f'{j["steamID"]}\r\n--{b2}\r\n'
                  f'Content-Disposition: form-data; name="nonce"\r\n\r\n'
                  f'{j["nonce"]}\r\n--{b2}\r\n'
                  f'Content-Disposition: form-data; name="redir"\r\n\r\n'
                  f'{j.get("redir") or "https://steamcommunity.com"}\r\n--{b2}\r\n'
                  f'Content-Disposition: form-data; name="auth"\r\n\r\n'
                  f'{j["auth"]}\r\n--{b2}--\r\n'),
            timeout=30)
    except Exception as e:  # noqa
        return None, new_refresh, f"settoken 请求失败: {str(e)[:120]}"

    for c in r2.cookies:
        if c.name == "steamRefresh_steam":
            new_refresh = c.value
    sc = r2.headers.get("Set-Cookie") or ""
    m = re.search(r"steamLoginSecure=([^;]+)", sc)
    if m:
        return m.group(1), new_refresh, "OK"
    return None, new_refresh, f"settoken 未返回新 steamLoginSecure (HTTP {r2.status_code})"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=int, default=600, help="等待登录秒数(默认600)")
    ap.add_argument("--role", choices=steam_session.ROLES,
                    default=steam_session.ROLE_TRADE,
                    help="trade=交易主账号(默认); price=价格观测备用账号")
    ap.add_argument("--profile", default=None,
                    help="浏览器 profile 目录(默认按角色分开,避免账号串用)")
    ap.add_argument("--no-refresh-test", action="store_true",
                    help="跳过 ajaxrefresh 实测(只抓 cookie,不验证续期)")
    ap.add_argument("--screenshot", action="store_true",
                    help="登录页加载后保存一张截图,便于远程查看二维码")
    ap.add_argument("--no-pause", action="store_true", help="结束后不等待回车")
    args = ap.parse_args()

    role = args.role
    cookie_file = steam_session.cookie_file(role)
    auth_file = steam_session.auth_file(role)
    default_profile = os.path.join(
        DATA_DIR, "steam_browser_profile" + ("_price" if role == steam_session.ROLE_PRICE else ""))
    profile_dir = args.profile or default_profile
    os.makedirs(profile_dir, exist_ok=True)
    print("== Steam 登录捕获 ==")
    print(f"账号角色: {role}")
    print(f"浏览器 profile: {profile_dir}")
    print("登录成功后会自动写入:")
    print(f"  {cookie_file}")
    print("不会打印 token 原文。")

    with sync_playwright() as p:
        try:
            ctx = p.chromium.launch_persistent_context(
                profile_dir, headless=False, channel="chrome",
                viewport={"width": 1280, "height": 900})
        except Exception as e:  # noqa
            print(f"Chrome 启动失败({str(e)[:100]}),尝试内置 Chromium...")
            try:
                ctx = p.chromium.launch_persistent_context(
                    profile_dir, headless=False,
                    viewport={"width": 1280, "height": 900})
            except Exception as e2:  # noqa
                sys.exit(f"浏览器启动失败: {str(e2)[:200]}\n"
                         "请先安装 Chrome,或执行: python -m playwright install chromium")

        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.goto("https://store.steampowered.com/login/",
                      wait_until="domcontentloaded", timeout=60000)
        except Exception as e:  # noqa
            print(f"打开登录页失败: {str(e)[:160]}")
            print("请检查本机能否访问 Steam(需要代理/加速器时先开好)。")
            ctx.close()
            sys.exit(1)

        if args.screenshot:
            os.makedirs(DATA_DIR, exist_ok=True)
            time.sleep(3)
            shot_name = ("steam_login_qr_price.png" if role == steam_session.ROLE_PRICE
                         else "steam_login_qr.png")
            shot = os.path.join(DATA_DIR, shot_name)
            try:
                page.screenshot(path=shot)
                print(f"二维码截图: {shot}(若没显示二维码,在浏览器里点「使用二维码登录」再截)")
            except Exception as e:  # noqa
                print(f"截图失败: {str(e)[:100]}")

        print("\n>>> 请在弹出的浏览器里用 Steam 手机 App 扫码,或账号密码登录。")
        print(f">>> 最多等待 {args.timeout} 秒...\n")

        deadline = time.time() + args.timeout
        cookies, access, refresh = [], None, None
        while time.time() < deadline:
            try:
                cookies = ctx.cookies()
            except Exception:  # noqa
                time.sleep(2)
                continue
            access = pick_cookie(cookies, "steamLoginSecure", "steamcommunity")
            refresh = pick_cookie(cookies, "steamRefresh_steam", "steampowered")
            if access and refresh:
                break
            # 有些登录路径只给 .steampowered.com 的 steamLoginSecure;
            # 访问一次社区页,让它下发社区域的 cookie
            if pick_cookie(cookies, "steamLoginSecure", "steampowered") and not access:
                try:
                    page.goto("https://steamcommunity.com/",
                              wait_until="domcontentloaded", timeout=30000)
                    time.sleep(2)
                except Exception:  # noqa
                    pass
            time.sleep(2)

        if not (access and refresh):
            names = sorted({c.get("name") for c in cookies})
            print("登录超时或未拿到所需 cookie。")
            print(f"当前 cookie 名称: {names}")
            print("若没有 steamRefresh_steam,请确认登录时勾选了「记住我」,并用二维码重新登录一次。")
            ctx.close()
            sys.exit(1)

        sid = steamid_of(access) or steamid_of(refresh) or \
            str(decode_jwt(access).get("sub") or "")
        if not sid:
            print("无法从 cookie 中解析 steamid,请把上面的 cookie 名称发我排查。")
            ctx.close()
            sys.exit(1)

        # refresh 值若不是 <steamid>||<token> 形式,补齐
        if "%7C%7C" not in refresh and "||" not in refresh:
            refresh = f"{sid}%7C%7C{refresh}"

        write_cookie_file(cookie_file, access, refresh)
        print("\n== 已写入 ==")
        print(f"  steamid            : {sid}")
        print(f"  access  exp        : {exp_text(access)}")
        print(f"  refresh exp        : {exp_text(refresh)}")
        print(f"  cookie 文件        : {cookie_file}")

        if not args.no_refresh_test:
            print("\n== 实测 refresh token (ajaxrefresh -> settoken) ==")
            new_access, new_refresh, msg = refresh_test(refresh)
            print(f"  结果: {msg}")
            if new_access:
                if new_refresh:
                    refresh = new_refresh if ("%7C%7C" in new_refresh or "||" in new_refresh) \
                        else f"{sid}%7C%7C{new_refresh}"
                access = new_access
                write_cookie_file(cookie_file, access, refresh)
                print(f"  新 access exp: {exp_text(access)}")
                print(f"  已回写 {cookie_file}")
            else:
                print("  注意: refresh 实测未通过,但 cookie 已保存;"
                      "可能是当前网络/代理导致,或 refresh 仅为 web audience。")

        meta = {
            "role": role,
            "steamid": sid,
            "obtained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "access_exp": exp_text(access),
            "refresh_exp": exp_text(refresh),
            "cookie_file": cookie_file,
            "note": "token 原文只在 cookie 文件;本文件不含 token",
        }
        with open(auth_file, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        print(f"  元数据: {auth_file}")

        ctx.close()

    if not args.no_pause and sys.stdin.isatty():
        input("\n按回车退出...")


if __name__ == "__main__":
    main()
