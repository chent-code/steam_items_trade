"""读取本机 Chrome cookie 库(Linux: keyring 密钥 + AES-CBC v10/v11 解密)。

只做读取,不打印 cookie 原文;供 UUYP 网页 token 自动导入等本机流程使用。
Chrome 运行时也可读取(复制 Cookie DB 及 wal/shm 到临时目录再查)。
"""
import hashlib
import os
import shutil
import sqlite3
import tempfile

DEFAULT_PROFILE = os.path.expanduser("~/.config/google-chrome/Default")


class ChromeCookieError(RuntimeError):
    pass


def find_cookies_db(profile=None):
    profile = os.path.expanduser(profile or DEFAULT_PROFILE)
    for rel in ("Network/Cookies", "Cookies"):
        p = os.path.join(profile, rel)
        if os.path.exists(p):
            return p
    raise ChromeCookieError(f"{profile} 下找不到 Cookies(Network/Cookies 或 Cookies)")


def _copy_db(path):
    """复制 cookie DB 及其 journal/wal,避免与运行中的 Chrome 抢锁。"""
    tmpdir = tempfile.mkdtemp(prefix="chromeck_")
    dst = os.path.join(tmpdir, "Cookies")
    shutil.copy2(path, dst)
    for suffix in ("-journal", "-wal", "-shm"):
        src = path + suffix
        if os.path.exists(src):
            try:
                shutil.copy2(src, dst + suffix)
            except OSError:
                pass
    return tmpdir, dst


def _keyring_password():
    """读取 Chrome 的 keyring 密钥。返回 (bytes, 说明);找不到时回退 'peanuts'。"""
    try:
        import dbus
    except ImportError:
        return b"peanuts", "dbus 缺失,回退 peanuts"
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


def _decrypt(enc, password, host_key):
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as e:
        raise ChromeCookieError("缺少 cryptography: pip install cryptography") from e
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


def read_chrome_cookies(profile=None, names=None, host_like=None):
    """读取并解密 Chrome cookie → [{host, name, value, expires_utc}]
    names: 只取指定 cookie 名(集合);host_like: host_key LIKE %x%。"""
    profile = os.path.expanduser(profile or DEFAULT_PROFILE)
    db_path = find_cookies_db(profile)
    password, _note = _keyring_password()
    tmpdir, cp = _copy_db(db_path)
    try:
        con = sqlite3.connect(cp)
        try:
            sql = "select host_key, name, encrypted_value, expires_utc from cookies"
            conds, params = [], []
            if names:
                names = list(names)
                conds.append("name in (%s)" % ",".join("?" * len(names)))
                params += names
            if host_like:
                conds.append("host_key like ?")
                params.append("%" + host_like + "%")
            if conds:
                sql += " where " + " and ".join(conds)
            rows = con.execute(sql, params).fetchall()
        finally:
            con.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    out = []
    for host, name, enc, exp in rows:
        val = _decrypt(bytes(enc), password, host)
        if not val:
            continue
        out.append({"host": host, "name": name, "value": val,
                    "expires_utc": int(exp or 0)})
    return out
