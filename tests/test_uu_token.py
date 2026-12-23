"""UUYP 令牌:过期解析 / 84101 停手 / Chrome 导入 / 告警去重(零网络)"""
import base64
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import uu_auth
import watcher_inv as wi


def fake_jwt(exp, jti="test"):
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{b64({'alg': 'HS256'})}.{b64({'sub': '1', 'exp': exp, 'jti': jti})}.sig"


# 1) JWT exp 解析
tok = fake_jwt(int(time.time()) + 3600)
assert uu_auth.token_exp(tok) > time.time() + 3500
assert not uu_auth.token_expired(tok)
assert uu_auth.token_expired(fake_jwt(int(time.time()) - 10))
assert uu_auth.token_exp("not-a-jwt") == 0
assert uu_auth.token_exp_text(tok) != "未知"

# 2) UUClient.call: 本地过期直接停手,不发请求
class BoomSession:
    def request(self, *a, **k):
        raise AssertionError("令牌已过期不应发起请求")


u = uu_auth.UUClient.__new__(uu_auth.UUClient)
u.token = fake_jwt(int(time.time()) - 10)
u.token_exp = uu_auth.token_exp(u.token)
u.s = BoomSession()
try:
    u.call("GET", "/x")
    raise AssertionError("应抛 UUTokenExpired")
except uu_auth.UUTokenExpired:
    pass

# 3) UUClient.call: 服务端返回 84101 立即抛 UUTokenExpired
class R84101:
    status_code = 200
    def raise_for_status(self):
        pass
    def json(self):
        return {"Code": 84101, "Msg": "登录信息已失效"}


class S84101:
    def request(self, *a, **k):
        return R84101()


u2 = uu_auth.UUClient.__new__(uu_auth.UUClient)
u2.token = tok
u2.token_exp = uu_auth.token_exp(tok)
u2.s = S84101()
try:
    u2.call("GET", "/x")
    raise AssertionError("84101 应抛 UUTokenExpired")
except uu_auth.UUTokenExpired:
    pass

# 4) Chrome 导入逻辑(monkeypatch 读 cookie / 校验,不碰网络/真实 Chrome)
new_tok = fake_jwt(int(time.time()) + 5 * 86400, jti="new")
cfg = {"uu_token": tok, "uu_device_token": "dt"}
orig_read, orig_val = uu_auth.read_chrome_uu_token, uu_auth.validate_token
try:
    uu_auth.read_chrome_uu_token = lambda profile=None: new_tok
    uu_auth.validate_token = lambda t, d="": (True, "")
    assert uu_auth.sync_token_from_chrome(cfg) is True
    assert cfg["uu_token"] == new_tok
    assert uu_auth.sync_token_from_chrome(cfg) is False  # 相同 token 不重复校验/写
    uu_auth.read_chrome_uu_token = lambda profile=None: fake_jwt(int(time.time()) - 5)
    assert uu_auth.sync_token_from_chrome({}) is False  # 过期 cookie 不导入
finally:
    uu_auth.read_chrome_uu_token, uu_auth.validate_token = orig_read, orig_val

# 5) watcher 令牌告警/停手(临时 state 文件,monkeypatch notify/log)
tmpdir = tempfile.mkdtemp(prefix="uu_token_test_")
alerts = []
wi.notify = lambda cfg, t, c: alerts.append((t, c))
wi.log = lambda cfg, text: None
wcfg = {"auto_state_file": os.path.join(tmpdir, "auto_state.json")}

# 剩余 >24h:不告警
wcfg["uu_token"] = fake_jwt(int(time.time()) + 72 * 3600)
assert wi.check_uu_token(wcfg) is True and not alerts

# 剩余 <24h:提醒一次,不重复
soon = fake_jwt(int(time.time()) + 3600)
wcfg["uu_token"] = soon
assert wi.check_uu_token(wcfg) is True
assert wi.check_uu_token(wcfg) is True
assert len(alerts) == 1 and "即将过期" in alerts[0][0], alerts

# 到期:返回 False(停手),只告警一次
expired = fake_jwt(int(time.time()) - 5)
wcfg["uu_token"] = expired
assert wi.check_uu_token(wcfg) is False
assert wi.check_uu_token(wcfg) is False
assert len(alerts) == 2 and "已失效" in alerts[1][0], alerts

# 新 token 导入后恢复,并清掉旧告警
fresh = fake_jwt(int(time.time()) + 72 * 3600, jti="fresh")
wcfg["uu_token"] = fresh
assert wi.check_uu_token(wcfg) is True

# 服务端提前判 84101(本地 exp 未到):立即停手+告警一次
wcfg["uu_token"] = fake_jwt(int(time.time()) + 72 * 3600, jti="revoked")
wi.alert_uu_token_invalid(wcfg, "84101 测试")
wi.alert_uu_token_invalid(wcfg, "84101 测试")
assert wi.check_uu_token(wcfg) is False
assert len(alerts) == 3 and "已失效" in alerts[2][0], alerts

print("=== PASS: UUYP 令牌解析/84101 停手/自动导入/告警去重 ===")
