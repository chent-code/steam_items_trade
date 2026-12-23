"""steam_session 纯函数/按需续期/角色隔离单测:零网络、不碰真实 data/"""
import base64
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import steam_session as ss


def fake_jwt(steamid, exp, aud=("web:community",)):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    header = b64({"alg": "EdDSA", "typ": "JWT"})
    payload = b64({"sub": steamid, "exp": exp, "aud": list(aud)})
    return f"{steamid}%7C%7C{header}.{payload}.sig"


SID_TRADE = "76561198244190012"
SID_PRICE = "76561198000000001"
tmp = tempfile.mkdtemp(prefix="steam_session_test_")
# 角色路径全部指到临时目录,绝不触碰真实 data/steam_cookie*.txt
ss.COOKIE_FILES = {
    ss.ROLE_TRADE: os.path.join(tmp, "steam_cookie.txt"),
    ss.ROLE_PRICE: os.path.join(tmp, "steam_cookie_price.txt"),
}
ss.SESSION_FILES = {
    ss.ROLE_TRADE: os.path.join(tmp, "steam_sessionid.txt"),
    ss.ROLE_PRICE: os.path.join(tmp, "steam_sessionid_price.txt"),
}
ss.AUTH_FILES = {
    ss.ROLE_TRADE: os.path.join(tmp, "steam_auth.json"),
    ss.ROLE_PRICE: os.path.join(tmp, "steam_auth_price.json"),
}
for _role in ss.ROLES:
    ss._STATE[_role].update({"last_refresh_ts": 0.0, "last_error": None})

# 1) normalize: 去前缀、补 steamid
access_hint = f"{SID_TRADE}%7C%7Cjwt"
assert ss.normalize_refresh(access_hint, "abc123") == f"{SID_TRADE}%7C%7Cabc123"
assert ss.normalize_refresh("", "steamRefresh_steam=abc123") == "abc123"
assert ss.normalize_refresh("", f"steamRefresh_steam={SID_TRADE}%7C%7Cabc123") == f"{SID_TRADE}%7C%7Cabc123"

# 2) 角色校验:未知角色必须报错,避免拼错角色串用主账号
for call in (lambda: ss.load_cookies("obs"),
             lambda: ss.cookie_file("obs"),
             lambda: ss.ensure_session({}, role="obs")):
    try:
        call()
    except ValueError:
        pass
    else:
        raise AssertionError("未知角色应抛 ValueError")

# 3) trade 角色 save/load 往返
trade_refresh = fake_jwt(SID_TRADE, int(time.time()) + 100 * 86400, aud=("web", "renew", "derive"))
trade_access = fake_jwt(SID_TRADE, int(time.time()) + 10 * 3600)
ss.save_cookies(trade_access, trade_refresh, role=ss.ROLE_TRADE)
a, r = ss.load_cookies(ss.ROLE_TRADE)
assert a == trade_access and r == trade_refresh
assert ss.steamid_of(a) == SID_TRADE
assert ss.jwt_exp(a) > time.time() + 9 * 3600
assert os.path.exists(ss.cookie_file(ss.ROLE_TRADE))
assert not os.path.exists(ss.cookie_file(ss.ROLE_PRICE))

# 4) price 文件缺失:兼容旧部署,回落使用主账号文件;绝不跨账号混 sessionid
assert ss.using_legacy_fallback(ss.ROLE_PRICE)
pa, pr = ss.load_cookies(ss.ROLE_PRICE)
assert pa == trade_access and pr == trade_refresh
with open(ss.session_file(ss.ROLE_TRADE), "w", encoding="utf-8") as f:
    f.write("sid-trade\n")
assert ss.sessionid(ss.ROLE_TRADE) == "sid-trade"
assert ss.sessionid(ss.ROLE_PRICE) == "sid-trade"  # 整套回落才用主账号 sessionid
assert ss.cookie_file(ss.ROLE_PRICE) != ss.cookie_file(ss.ROLE_TRADE)

# 5) 建立 price 独立文件后:两账号完全隔离
price_refresh = fake_jwt(SID_PRICE, int(time.time()) + 90 * 86400, aud=("web", "renew", "derive"))
price_access = fake_jwt(SID_PRICE, int(time.time()) + 12 * 3600)
ss.save_cookies(price_access, price_refresh, role=ss.ROLE_PRICE)
assert not ss.using_legacy_fallback(ss.ROLE_PRICE)
pa, pr = ss.load_cookies(ss.ROLE_PRICE)
ta, tr = ss.load_cookies(ss.ROLE_TRADE)
assert pa == price_access and pr == price_refresh
assert ta == trade_access and tr == trade_refresh
assert ss.steamid_of(pa) == SID_PRICE
with open(ss.session_file(ss.ROLE_PRICE), "w", encoding="utf-8") as f:
    f.write("sid-price\n")
assert ss.sessionid(ss.ROLE_PRICE) == "sid-price"
assert ss.sessionid(ss.ROLE_TRADE) == "sid-trade"

# 6) 剩余 >6h:不触发续期
calls = []


def fake_refresh(cfg=None, force=False, role=ss.DEFAULT_ROLE):
    calls.append((force, role))
    sid = SID_PRICE if role == ss.ROLE_PRICE else SID_TRADE
    return fake_jwt(sid, int(time.time()) + 86400), None


ss.refresh = fake_refresh
out = ss.ensure_session({}, role=ss.ROLE_PRICE)
assert out == price_access and not calls, (len(out), calls)

# 7) price 剩余 <6h:按 price 角色续期,只回写 price 文件
near = fake_jwt(SID_PRICE, int(time.time()) + 3600)
ss.save_cookies(near, price_refresh, role=ss.ROLE_PRICE)
new_price_access = fake_jwt(SID_PRICE, int(time.time()) + 86400)
calls.clear()
ss.refresh = lambda cfg=None, force=False, role=ss.DEFAULT_ROLE: (
    calls.append((force, role)), (new_price_access, None))[1]
out = ss.ensure_session({}, role=ss.ROLE_PRICE)
assert out == new_price_access and calls == [(False, ss.ROLE_PRICE)], (len(out), calls)

# 8) trade 角色续期只动 trade 文件,price 文件保持独立
ss.refresh = lambda cfg=None, force=False, role=ss.DEFAULT_ROLE: (
    calls.append((force, role)), (fake_jwt(SID_TRADE, int(time.time()) + 86400), None))[1]
near_trade = fake_jwt(SID_TRADE, int(time.time()) + 1800)
ss.save_cookies(near_trade, trade_refresh, role=ss.ROLE_TRADE)
calls.clear()
ss.ensure_session({}, role=ss.ROLE_TRADE)
assert calls == [(False, ss.ROLE_TRADE)], calls
assert ss.load_cookies(ss.ROLE_TRADE)[0].startswith(SID_TRADE)
assert ss.load_cookies(ss.ROLE_PRICE)[0].startswith(SID_PRICE)

# 9) status 带角色与实际生效路径
st = ss.status({}, role=ss.ROLE_PRICE)
assert st["role"] == ss.ROLE_PRICE and st["legacy_fallback"] is False

print("=== PASS: steam_session 解析/落盘/按需续期/角色隔离 ===")
