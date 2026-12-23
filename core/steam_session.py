"""Steam Web 会话:按需续期 + 代理感知 HTTP。

核心事实:
  steamLoginSecure   = <steamid>||<access token>   ~24h,Steam 网页/市场接口认它
  steamRefresh_steam = <steamid>||<refresh token>  ~200 天,只能拿去换 access token

账号角色(价格观测与交易隔离,各用各的 cookie,互不串用):
  trade(默认)  主账号:Steam 交易(接/发报价、确认等)
               data/steam_cookie.txt + data/steam_sessionid.txt
  price        备用账号:只做价格观测(pricehistory 等)
               data/steam_cookie_price.txt + data/steam_sessionid_price.txt
  price 文件尚未建立时,兼容旧单账号部署,运行时会回落读/写主账号文件
  (using_legacy_fallback() 可判断);一旦建立 price 文件即完全隔离。

用法:
  from steam_session import ensure_session, http_get, ROLE_PRICE, ROLE_TRADE
  access = ensure_session(cfg, role=ROLE_PRICE)   # 剩余 <6h 才续期,否则直接返回
  r = http_get(url, cfg=cfg, cookie=access, role=ROLE_PRICE)

配置:
  cfg["steam_proxy"] 或环境变量 STEAM_PROXY/HTTPS_PROXY,例如:
      "socks5h://127.0.0.1:10808"   # SOCKS5,本机 Chrome 常用
      "http://127.0.0.1:7890"       # HTTP 代理
  没有 PySocks 时 SOCKS 自动回退到系统 curl。

安全:
  不打印 token;cookie 文件 0600;临时文件用完即删。
"""
import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime
from urllib.parse import urlsplit

from paths import DATA_DIR

ROLE_TRADE = "trade"   # 主账号:Steam 交易
ROLE_PRICE = "price"   # 备用账号:仅价格观测
DEFAULT_ROLE = ROLE_TRADE
ROLES = (ROLE_TRADE, ROLE_PRICE)

COOKIE_FILES = {
    ROLE_TRADE: os.path.join(DATA_DIR, "steam_cookie.txt"),
    ROLE_PRICE: os.path.join(DATA_DIR, "steam_cookie_price.txt"),
}
SESSION_FILES = {
    ROLE_TRADE: os.path.join(DATA_DIR, "steam_sessionid.txt"),
    ROLE_PRICE: os.path.join(DATA_DIR, "steam_sessionid_price.txt"),
}
AUTH_FILES = {
    ROLE_TRADE: os.path.join(DATA_DIR, "steam_auth.json"),
    ROLE_PRICE: os.path.join(DATA_DIR, "steam_auth_price.json"),
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
REFRESH_MARGIN = 6 * 3600       # access token 剩余不足 6 小时就续
REFRESH_COOLDOWN = 10 * 60      # 同进程内两次续期尝试的最小间隔
_CURL_MIN_INTERVAL = 1.0        # 连续 curl 请求的最小间隔(避免打爆 Steam)
_STATE = {r: {"last_refresh_ts": 0.0, "last_error": None} for r in ROLES}
_THROTTLE = {"last_curl_ts": 0.0}

try:
    import requests
except ImportError:  # pragma: no cover
    requests = None

try:
    import socks  # noqa: F401
    HAS_SOCKS = True
except ImportError:
    HAS_SOCKS = False


# ---------------------------------------------------------------- role paths

def _check_role(role):
    if role not in ROLES:
        raise ValueError(f"未知 Steam 角色: {role!r}(可选: {', '.join(ROLES)})")
    return role


def cookie_file(role=DEFAULT_ROLE):
    """该角色应写入的 cookie 路径(显式,不做旧文件回落;探针脚本用)。"""
    return COOKIE_FILES[_check_role(role)]


def session_file(role=DEFAULT_ROLE):
    return SESSION_FILES[_check_role(role)]


def auth_file(role=DEFAULT_ROLE):
    return AUTH_FILES[_check_role(role)]


def using_legacy_fallback(role=DEFAULT_ROLE):
    """price 角色尚未建立独立 cookie 文件,运行时暂用主账号(旧单账号兼容)。"""
    return (_check_role(role) == ROLE_PRICE
            and not os.path.exists(COOKIE_FILES[ROLE_PRICE]))


def _active_cookie_file(role):
    _check_role(role)
    if using_legacy_fallback(role):
        return COOKIE_FILES[ROLE_TRADE]
    return COOKIE_FILES[role]


def _active_session_file(role):
    _check_role(role)
    # 账号隔离:只有整套回落主账号时才用主账号 sessionid,绝不跨账号混用
    if using_legacy_fallback(role):
        return SESSION_FILES[ROLE_TRADE]
    return SESSION_FILES[role]


# ---------------------------------------------------------------- token utils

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


def _clean_cookie_value(value, name):
    value = (value or "").strip()
    if f"{name}=" in value:
        value = value.split(f"{name}=", 1)[1].split(";", 1)[0].strip()
    return value


def normalize_refresh(access, refresh):
    refresh = _clean_cookie_value(refresh, "steamRefresh_steam")
    if not refresh:
        return ""
    sid = steamid_of(access) or steamid_of(refresh)
    if "%7C%7C" not in refresh and "||" not in refresh and sid:
        refresh = f"{sid}%7C%7C{refresh}"
    return refresh


def load_cookies(role=DEFAULT_ROLE):
    """→ (access, refresh);文件不存在返回 ('','')"""
    path = _active_cookie_file(role)
    if not os.path.exists(path):
        return "", ""
    lines = [l.strip() for l in open(path, encoding="utf-8") if l.strip()]
    if not lines:
        return "", ""
    access = _clean_cookie_value(lines[0], "steamLoginSecure")
    refresh = _clean_cookie_value(lines[1] if len(lines) > 1 else "", "steamRefresh_steam")
    refresh = normalize_refresh(access, refresh)
    return access, refresh


def save_cookies(access, refresh=None, role=DEFAULT_ROLE, path=None):
    """写入 cookie 文件。默认写该角色的显式文件(不回落);
    path 可显式指定目标(续期时写回实际读取的文件)。"""
    _check_role(role)
    if refresh is None:
        _, refresh = load_cookies(role)
    refresh = normalize_refresh(access, refresh)
    target = path or cookie_file(role)
    os.makedirs(os.path.dirname(target) or DATA_DIR, exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(access + "\n" + refresh + "\n")
    os.replace(tmp, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass


def save_access(access, role=DEFAULT_ROLE):
    """只更新 access token,保留 refresh token。
    写回当前实际生效的文件(price 旧文件回落时写主账号文件,不凭空复制一份)。"""
    _, refresh = load_cookies(role)
    save_cookies(access, refresh, role=role, path=_active_cookie_file(role))
    return True


def sessionid(role=DEFAULT_ROLE):
    path = _active_session_file(role)
    if os.path.exists(path):
        return open(path, encoding="utf-8").read().strip()
    return ""


# ---------------------------------------------------------------- http layer

def proxy(cfg=None):
    cfg = cfg or {}
    return (cfg.get("steam_proxy") or os.environ.get("STEAM_PROXY")
            or os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "")


def _proxy_args(proxy_url):
    if not proxy_url:
        return []
    if proxy_url.startswith("socks5h://"):
        return ["--socks5-hostname", proxy_url[len("socks5h://"):]]
    if proxy_url.startswith("socks5://"):
        return ["--socks5-hostname", proxy_url[len("socks5://"):]]
    if "://" not in proxy_url:
        proxy_url = "http://" + proxy_url
    return ["--proxy", proxy_url]


def _curl_available():
    return shutil.which("curl") is not None


def _throttle_curl():
    now = time.time()
    wait = _CURL_MIN_INTERVAL - (now - _THROTTLE["last_curl_ts"])
    if wait > 0:
        time.sleep(wait)
    _THROTTLE["last_curl_ts"] = time.time()


class CurlResponse:
    def __init__(self, status, header_text, body, jar_cookies):
        self.status_code = status
        self.headers = {}
        for line in header_text.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                self.headers[k.strip().lower()] = v.strip()
        self.content = body
        self.text = body.decode("utf-8", "replace")
        self.cookies = dict(jar_cookies or {})
        # Set-Cookie 兜底(有些会话 cookie 不进 jar)
        for m in re.finditer(r"(?im)^set-cookie:\s*([^=\s]+)=([^;\r\n]*)", header_text):
            self.cookies[m.group(1)] = m.group(2)

    def json(self):
        return json.loads(self.text)


def _jar_cookies(path):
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
            out[parts[5]] = parts[6]
    return out


def _write_jar(path, host, access="", refresh="", sid=""):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("# Netscape HTTP Cookie File\n")
        if access:
            f.write(f"{host}\tFALSE\t/\tTRUE\t0\tsteamLoginSecure\t{access}\n")
        if refresh:
            f.write(f"{host}\tFALSE\t/\tTRUE\t0\tsteamRefresh_steam\t{refresh}\n")
        if sid:
            f.write(f"{host}\tFALSE\t/\tTRUE\t0\tsessionid\t{sid}\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _curl_get(url, cfg=None, cookie=None, headers=None, follow=True, timeout=30,
              role=DEFAULT_ROLE):
    _check_role(role)
    if not _curl_available():
        raise RuntimeError("系统没有 curl,且当前无法使用 requests 代理")
    tmpdir = tempfile.mkdtemp(prefix="steamhttp_")
    try:
        host = urlsplit(url).hostname or "steamcommunity.com"
        jar = os.path.join(tmpdir, "jar.txt")
        _write_jar(jar, host, access=cookie or "",
                   sid=sessionid(role) if cookie else "")
        hdr = os.path.join(tmpdir, "headers.txt")
        body = os.path.join(tmpdir, "body.bin")
        args = ["curl", "-sS", "--compressed", "--max-time", str(max(5, timeout)),
                "-b", jar, "-c", jar, "-D", hdr, "-o", body, "-w", "%{http_code}"]
        if follow:
            args.append("-L")
        args += _proxy_args(proxy(cfg))
        headers = dict(headers or {})
        if not any(k.lower() == "user-agent" for k in headers):
            args += ["-A", UA]
        for k, v in headers.items():
            args += ["-H", f"{k}: {v}"]
        args.append(url)
        _throttle_curl()
        cp = subprocess.run(args, capture_output=True, timeout=timeout + 15)
        if cp.returncode != 0:
            raise RuntimeError(f"curl 失败({cp.returncode}): "
                               f"{cp.stderr.decode('utf-8', 'replace')[:120]}")
        status = int((cp.stdout.decode("utf-8", "replace").strip() or "0").splitlines()[-1])
        return CurlResponse(status,
                            open(hdr, encoding="utf-8", errors="replace").read(),
                            open(body, "rb").read(),
                            _jar_cookies(jar))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _requests_get(url, cfg=None, cookie=None, headers=None, follow=True, timeout=30,
                  role=DEFAULT_ROLE):
    _check_role(role)
    p = proxy(cfg)
    proxies = {"http": p, "https": p} if p else None
    return requests.get(url, headers=headers or None,
                        cookies={"steamLoginSecure": cookie} if cookie else None,
                        allow_redirects=follow, timeout=timeout, proxies=proxies)


def _curl_post(url, cfg=None, cookie=None, fields=None, headers=None, timeout=30,
               role=DEFAULT_ROLE):
    """POST application/x-www-form-urlencoded(curl 回退路径,用于 SOCKS 无 PySocks)。"""
    _check_role(role)
    if not _curl_available():
        raise RuntimeError("系统没有 curl,且当前无法使用 requests 代理")
    tmpdir = tempfile.mkdtemp(prefix="steampost_")
    try:
        host = urlsplit(url).hostname or "steamcommunity.com"
        jar = os.path.join(tmpdir, "jar.txt")
        _write_jar(jar, host, access=cookie or "",
                   sid=sessionid(role) if cookie else "")
        hdr = os.path.join(tmpdir, "headers.txt")
        body = os.path.join(tmpdir, "body.bin")
        data_path = os.path.join(tmpdir, "post.bin")
        from urllib.parse import urlencode
        with open(data_path, "w", encoding="utf-8", newline="") as f:
            f.write(urlencode(fields or {}))
        try:
            os.chmod(data_path, 0o600)
        except OSError:
            pass
        args = ["curl", "-sS", "--compressed", "--max-time", str(max(5, timeout)),
                "-X", "POST", "-b", jar, "-c", jar, "-D", hdr, "-o", body,
                "-w", "%{http_code}",
                "-H", "Content-Type: application/x-www-form-urlencoded",
                "--data-binary", "@" + data_path]
        args += _proxy_args(proxy(cfg))
        headers = dict(headers or {})
        if not any(k.lower() == "user-agent" for k in headers):
            args += ["-A", UA]
        for k, v in headers.items():
            args += ["-H", f"{k}: {v}"]
        args.append(url)
        _throttle_curl()
        cp = subprocess.run(args, capture_output=True, timeout=timeout + 15)
        if cp.returncode != 0:
            raise RuntimeError(f"curl POST 失败({cp.returncode}): "
                               f"{cp.stderr.decode('utf-8', 'replace')[:120]}")
        status = int((cp.stdout.decode("utf-8", "replace").strip() or "0").splitlines()[-1])
        return CurlResponse(status,
                            open(hdr, encoding="utf-8", errors="replace").read(),
                            open(body, "rb").read(),
                            _jar_cookies(jar))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _requests_post(url, cfg=None, cookie=None, fields=None, headers=None, timeout=30,
                   role=DEFAULT_ROLE):
    _check_role(role)
    p = proxy(cfg)
    proxies = {"http": p, "https": p} if p else None
    cookies = {}
    if cookie:
        cookies["steamLoginSecure"] = cookie
        sid = sessionid(role)
        if sid:
            cookies["sessionid"] = sid
    return requests.post(url, data=fields or {}, headers=headers or None,
                         cookies=cookies or None, timeout=timeout, proxies=proxies)


def http_get(url, cfg=None, cookie=None, headers=None, follow=True, timeout=30,
             role=DEFAULT_ROLE):
    """GET 统一入口:有 SOCKS 代理且无 PySocks 时走 curl,否则走 requests。
    role 决定 curl 临时 jar 使用哪套 sessionid(必须与 cookie 所属账号一致)。"""
    _check_role(role)
    p = proxy(cfg)
    use_curl = (p.startswith("socks") and not HAS_SOCKS) or requests is None
    if use_curl:
        return _curl_get(url, cfg=cfg, cookie=cookie, headers=headers,
                         follow=follow, timeout=timeout, role=role)
    return _requests_get(url, cfg=cfg, cookie=cookie, headers=headers,
                         follow=follow, timeout=timeout, role=role)


def http_post(url, cfg=None, cookie=None, fields=None, headers=None, timeout=30,
              role=DEFAULT_ROLE):
    """POST form 统一入口(Steam 交易/报价接口用):与 http_get 相同的代理/curl 回退策略。"""
    _check_role(role)
    p = proxy(cfg)
    use_curl = (p.startswith("socks") and not HAS_SOCKS) or requests is None
    if use_curl:
        return _curl_post(url, cfg=cfg, cookie=cookie, fields=fields,
                          headers=headers, timeout=timeout, role=role)
    return _requests_post(url, cfg=cfg, cookie=cookie, fields=fields,
                          headers=headers, timeout=timeout, role=role)


# ---------------------------------------------------------------- refresh

def _curl_post_form(url, fields, cfg=None, headers=None, jar=None, timeout=30):
    """multipart POST;fields 写进临时 curl config,避免 auth/nonce 出现在进程参数。"""
    tmpdir = tempfile.mkdtemp(prefix="steampost_")
    try:
        cfg_path = os.path.join(tmpdir, "curl.cfg")
        hdr = os.path.join(tmpdir, "headers.txt")
        body = os.path.join(tmpdir, "body.bin")
        with open(cfg_path, "w", encoding="utf-8", newline="\n") as f:
            for k, v in (headers or {}).items():
                f.write(f'header = "{k}: {v}"\n')
            for k, v in fields.items():
                f.write(f'form = "{k}={v}"\n')
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass
        args = ["curl", "-sS", "--compressed", "--max-time", str(max(5, timeout)),
                "-D", hdr, "-o", body, "-w", "%{http_code}", "--config", cfg_path]
        if jar:
            args += ["-b", jar, "-c", jar]
        args += _proxy_args(proxy(cfg))
        args.append(url)
        _throttle_curl()
        cp = subprocess.run(args, capture_output=True, timeout=timeout + 15)
        if cp.returncode != 0:
            raise RuntimeError(f"curl POST 失败({cp.returncode}): "
                               f"{cp.stderr.decode('utf-8', 'replace')[:120]}")
        status = int((cp.stdout.decode("utf-8", "replace").strip() or "0").splitlines()[-1])
        return CurlResponse(status,
                            open(hdr, encoding="utf-8", errors="replace").read(),
                            open(body, "rb").read(),
                            _jar_cookies(jar) if jar else {})
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def refresh(cfg=None, force=False, role=DEFAULT_ROLE):
    """用 refresh token 换新 access token。→ (access|None, error|None)"""
    _check_role(role)
    st = _STATE[role]
    access, refresh_token = load_cookies(role)
    now = time.time()
    if not force and access and jwt_exp(access) > now + REFRESH_MARGIN:
        return access, None
    if not refresh_token:
        return None, (f"缺少 steamRefresh_steam"
                      f"({os.path.basename(_active_cookie_file(role))} 第 2 行)")
    if now - st["last_refresh_ts"] < REFRESH_COOLDOWN and st["last_error"]:
        return None, st["last_error"]
    st["last_refresh_ts"] = now

    tmpdir = tempfile.mkdtemp(prefix="steamrefresh_")
    try:
        jar = os.path.join(tmpdir, "jar.txt")
        _write_jar(jar, "login.steampowered.com", refresh=refresh_token,
                   sid=sessionid(role))
        headers = {
            "Origin": "https://steamcommunity.com",
            "Referer": "https://steamcommunity.com/",
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/plain, */*",
            "User-Agent": UA,
        }
        try:
            r1 = _curl_post_form("https://login.steampowered.com/jwt/ajaxrefresh",
                                 {"redir": "https://steamcommunity.com"},
                                 cfg=cfg, headers=headers, jar=jar)
        except Exception as e:  # noqa
            st["last_error"] = f"ajaxrefresh 失败: {str(e)[:120]}"
            return None, st["last_error"]
        try:
            j = r1.json()
        except Exception:
            st["last_error"] = "ajaxrefresh 返回非 JSON(代理/风控?)"
            return None, st["last_error"]
        if not all(k in j for k in ("steamID", "nonce", "auth")):
            st["last_error"] = f"ajaxrefresh 响应异常: {str(j)[:140]}"
            return None, st["last_error"]

        try:
            r2 = _curl_post_form(
                "https://steamcommunity.com/login/settoken",
                {"steamID": str(j["steamID"]), "nonce": str(j["nonce"]),
                 "redir": str(j.get("redir") or "https://steamcommunity.com"),
                 "auth": str(j["auth"])},
                cfg=cfg, headers=headers, jar=jar)
        except Exception as e:  # noqa
            st["last_error"] = f"settoken 失败: {str(e)[:120]}"
            return None, st["last_error"]

        new_access = r2.cookies.get("steamLoginSecure")
        new_refresh = r2.cookies.get("steamRefresh_steam")
        if not new_access:
            st["last_error"] = f"settoken 未返回新 access token(HTTP {r2.status_code})"
            return None, st["last_error"]
        if new_access == access:
            st["last_error"] = "settoken 返回的仍是旧 access token"
            return None, st["last_error"]
        if new_refresh:
            new_refresh = normalize_refresh(new_access, new_refresh)
        save_cookies(new_access, new_refresh or refresh_token, role=role,
                     path=_active_cookie_file(role))
        st["last_error"] = None
        return new_access, None
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def ensure_session(cfg=None, force=False, role=DEFAULT_ROLE):
    """按需续期:剩余 <6h 才换票。→ access(可能仍是旧 token)"""
    _check_role(role)
    access, refresh_token = load_cookies(role)
    if not access and not refresh_token:
        return ""
    if not force and access and jwt_exp(access) > time.time() + REFRESH_MARGIN:
        return access
    # 只有 refresh token、没有 access token 时也强制换一次
    new_access, _err = refresh(cfg, force=force or not access, role=role)
    return new_access or access


def last_error(role=DEFAULT_ROLE):
    return _STATE[_check_role(role)]["last_error"]


def status(cfg=None, role=DEFAULT_ROLE):
    _check_role(role)
    access, refresh_token = load_cookies(role)
    return {
        "role": role,
        "steamid": steamid_of(access) or steamid_of(refresh_token),
        "access_exp": exp_text(access),
        "refresh_exp": exp_text(refresh_token),
        "access_seconds_left": max(0, jwt_exp(access) - int(time.time())),
        "refresh_seconds_left": max(0, jwt_exp(refresh_token) - int(time.time())),
        "proxy": proxy(cfg),
        "legacy_fallback": using_legacy_fallback(role),
        "last_error": _STATE[role]["last_error"],
    }
