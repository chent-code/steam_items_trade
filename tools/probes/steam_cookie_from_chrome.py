#!/usr/bin/env python3
"""从本机 Google Chrome 的 cookie 库直接提取 Steam 会话(Linux 实测)。

适用场景:
    Chrome 已经登录 Steam,不想再扫码/翻 F12,直接复用浏览器里的登录态。
    需要与 Chrome 同用户运行,且 GNOME keyring 已解锁(桌面登录后通常就是解锁的)。

原理:
    Chrome/Linux 用 keyring 里的 "Chrome Safe Storage" 派生 AES-128-CBC 密钥;
    cookie 值前缀 v10/v11,解密后前 32 字节是 SHA256(host_key),需要剥掉。
    只读取 data/ 下产物,不打印 token 原文。

产物(按 --role 区分账号;默认 trade=交易主账号):
    --role trade: data/steam_cookie.txt / steam_auth.json / steam_sessionid.txt
    --role price: data/steam_cookie_price.txt / steam_auth_price.json / steam_sessionid_price.txt
    cookie 文件为两行制:第1行 steamLoginSecure,第2行 steamRefresh_steam(完整 steamid||token)
    auth json 仅 steamid / 过期时间 / 来源,不含 token

用法:
    python tools/probes/steam_cookie_from_chrome.py --role price   # 提取备用观测账号
    python tools/probes/steam_cookie_from_chrome.py --role trade   # 提取交易主账号(默认)
    python tools/probes/steam_cookie_from_chrome.py --role price --profile ~/.config/google-chrome/Profile 1
    python tools/probes/steam_cookie_from_chrome.py --no-write   # 只检查,不落盘

依赖(本机已有): cryptography, dbus
"""
import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except ImportError:
    sys.exit("缺少 cryptography: pip install cryptography")
try:
    import dbus
except ImportError:
    sys.exit("缺少 dbus: 需要 python3-dbus(系统包) 或 pip install dbus-python")

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_DIR = os.path.join(ROOT, "data")
sys.path.insert(0, os.path.join(ROOT, "core"))
import steam_session  # noqa: E402
DEFAULT_PROFILE = os.path.expanduser("~/.config/google-chrome/Default")


def find_cookies_db(profile):
    for rel in ("Network/Cookies", "Cookies"):
        p = os.path.join(profile, rel)
        if os.path.exists(p):
            return p
    raise FileNotFoundError(f"{profile} 下找不到 Cookies(Network/Cookies 或 Cookies)")


def copy_db(path):
    """复制 cookie DB 及其 journal/wal,避免与运行中的 Chrome 抢锁。"""
    tmpdir = tempfile.mkdtemp(prefix="steamck_")
    dst = os.path.join(tmpdir, "Cookies")
    shutil.copy2(path, dst)
    for suffix in ("-journal", "-wal", "-shm"):
        src = path + suffix
        if os.path.exists(src):
            try:
                shutil.copy2(src, dst + suffix)
            except OSError:
                pass
    return dst


def keyring_password():
    """读取 Chrome 的 keyring 密钥。返回 (bytes, 说明)。找不到时回退 'peanuts'。"""
    try:
        bus = dbus.SessionBus()
        svc = bus.get_object("org.freedesktop.secrets", "/org/freedesktop/secrets")
        iface = dbus.Interface(svc, "org.freedesktop.Secret.Service")
        unlocked, locked = iface.SearchItems({"application": "chrome"})
        items = list(unlocked) + list(locked)
        if not items:
            return b"peanuts", "keyring 无 application=chrome 条目,回退 peanuts"
        item_path = str(items[0])
        if item_path in [str(x) for x in locked]:
            iface.Unlock([items[0]])
        _, session = iface.OpenSession("plain", dbus.String("", variant_level=1))
        item = bus.get_object("org.freedesktop.secrets", item_path)
        secret = item.GetSecret(session, dbus_interface="org.freedesktop.Secret.Item")
        return bytes(secret[2]), f"keyring 条目 {item_path}"
    except Exception as e:  # noqa
        return b"peanuts", f"keyring 读取失败({str(e)[:80]}),回退 peanuts"


def decrypt(enc, password, host_key):
    if enc[:3] not in (b"v10", b"v11"):
        return None
    key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1, 16)
    dec = Cipher(algorithms.AES(key), modes.CBC(b" " * 16)).decryptor()
    out = dec.update(enc[3:]) + dec.finalize()
    pad = out[-1]
    if not (1 <= pad <= 16 and out.endswith(bytes([pad]) * pad)):
        return None
    out = out[:-pad]
    # Chrome 130+ 在明文前加 32 字节 SHA256(host_key)
    if len(out) >= 32 and out[:32] == hashlib.sha256(host_key.encode()).digest():
        out = out[32:]
    try:
        return out.decode("utf-8")
    except UnicodeDecodeError:
        return None


def read_cookies(db_path, password):
    con = sqlite3.connect(db_path)
    rows = con.execute(
        "select host_key, name, encrypted_value, expires_utc from cookies "
        "where name in ('steamLoginSecure','steamRefresh_steam','sessionid')").fetchall()
    out = {}
    for host, name, enc, exp in rows:
        val = decrypt(bytes(enc), password, host)
        if not val:
            continue
        out.setdefault(name, []).append({"host": host, "value": val, "exp": int(exp)})
    return out


def best_cookie(cookies, name, preferred_hosts):
    """同名 cookie 可能存在于多个域:按 preferred_hosts 顺序挑,否则取过期最晚的。"""
    items = cookies.get(name) or []
    for host in preferred_hosts:
        for it in items:
            if it["host"].lstrip(".") == host:
                return it
    return max(items, key=lambda x: x["exp"]) if items else None


def jwt_payload(value):
    try:
        raw = value
        for sep in ("%7C%7C", "||"):
            if sep in raw:
                raw = raw.split(sep, 1)[1]
                break
        payload = raw.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        import base64
        return json.loads(base64.urlsafe_b64decode(payload))
    except Exception:  # noqa
        return {}


def jwt_exp(value):
    try:
        return int(jwt_payload(value).get("exp") or 0)
    except (TypeError, ValueError):
        return 0


def exp_text(value):
    exp = jwt_exp(value)
    return datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S") if exp else "未知"


def steamid_of(value):
    for sep in ("%7C%7C", "||"):
        if sep in value:
            return value.split(sep, 1)[0]
    return ""


def write_secret(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--profile", default=DEFAULT_PROFILE, help="Chrome profile 目录")
    ap.add_argument("--role", choices=steam_session.ROLES,
                    default=steam_session.ROLE_TRADE,
                    help="trade=交易主账号(默认); price=价格观测备用账号")
    ap.add_argument("--no-write", action="store_true", help="只检查,不写 data/")
    args = ap.parse_args()

    role = args.role
    cookie_file = steam_session.cookie_file(role)
    auth_file = steam_session.auth_file(role)
    session_file = steam_session.session_file(role)
    print(f"账号角色: {role}({cookie_file})")

    profile = os.path.expanduser(args.profile)
    db_path = find_cookies_db(profile)
    print(f"cookie DB: {db_path}")

    password, key_note = keyring_password()
    print(f"keyring: {key_note}(密钥长度 {len(password)})")

    cookies = read_cookies(copy_db(db_path), password)
    access_c = best_cookie(cookies, "steamLoginSecure",
                           ["steamcommunity.com", "store.steampowered.com"])
    refresh_c = best_cookie(cookies, "steamRefresh_steam",
                            ["login.steampowered.com", ".steampowered.com"])
    missing = [n for n, c in (("steamLoginSecure", access_c),
                              ("steamRefresh_steam", refresh_c)) if not c]
    if missing:
        print(f"缺少 cookie: {missing}")
        print("请确认 Chrome 已登录 Steam,并勾选过「记住我」;"
              "或改用 tools/probes/steam_qr_login.py 重新登录。")
        return 1

    access = access_c["value"]
    refresh = refresh_c["value"]
    sid = steamid_of(access) or steamid_of(refresh) or str(jwt_payload(access).get("sub") or "")
    if "%7C%7C" not in refresh and "||" not in refresh and sid:
        refresh = f"{sid}%7C%7C{refresh}"

    print("\n== 提取结果(不打印 token 原文) ==")
    print(f"  steamid        : {sid or '?'}")
    print(f"  access  domain : {access_c['host']}  "
          f"len={len(access)}  exp={exp_text(access)}")
    print(f"  refresh domain : {refresh_c['host']}  "
          f"len={len(refresh)}  exp={exp_text(refresh)}")
    session_c = best_cookie(cookies, "sessionid", ["steamcommunity.com"])
    if session_c:
        print(f"  sessionid len  : {len(session_c['value'])}")

    if args.no_write:
        print("\n--no-write: 未写文件")
        return 0

    write_secret(cookie_file, access + "\n" + refresh + "\n")
    if session_c:
        write_secret(session_file, session_c["value"] + "\n")
    meta = {
        "role": role,
        "steamid": sid,
        "source": "google-chrome cookie db",
        "obtained_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "access_exp": exp_text(access),
        "refresh_exp": exp_text(refresh),
        "cookie_file": cookie_file,
        "note": "token 原文只在 cookie 文件;本文件不含 token",
    }
    with open(auth_file, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    try:
        os.chmod(auth_file, 0o600)
    except OSError:
        pass

    print(f"\n已写入:\n  {cookie_file}\n  {auth_file}"
          + (f"\n  {session_file}" if session_c else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
