"""Steam 半自动报价交易单测:零网络、零真实资产操作"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import steam_session as ss
import steam_trade as stt
import watcher_inv as wi


class Resp:
    def __init__(self, status=200, data=None, text=""):
        self.status_code = status
        self._data = data
        self.text = text
        self.cookies = {}

    def json(self):
        if self._data is None:
            raise ValueError("no json")
        return self._data


# 1) 交易链接解析
acc_id = "12345"
assert stt.account_id_to_steamid64(acc_id) == str(int(acc_id) + 76561197960265728)
assert stt.account_id_to_steamid64("76561198244190012") == "76561198244190012"
sid64, tk = stt.parse_trade_url(
    "https://steamcommunity.com/tradeoffer/new/?partner=12345&token=abcXYZ")
assert sid64 == str(int(acc_id) + 76561197960265728) and tk == "abcXYZ"

# monkeypatch 会话与 HTTP,不触网
orig_ready = stt._session_ready
stt._session_ready = lambda cfg: ("access-token", "sid-123")
orig_get, orig_post = ss.http_get, ss.http_post

try:
    # 2) 接受报价 -> 需要手机确认,推送提醒
    ss.http_get = lambda url, **kw: Resp(
        200, text="var g_ulTradePartnerSteamID = '76561198244190012';")
    cap, pushed = {}, []

    def post_accept(url, **kw):
        cap.update(url=url, fields=kw.get("fields"), role=kw.get("role"),
                   headers=kw.get("headers"))
        return Resp(200, {"tradeid": "999", "needs_mobile_confirmation": True})

    ss.http_post = post_accept
    res = stt.accept_trade_offer(
        "999", {}, context="UUYP 订单 O1  Item A  ¥10",
        notify_fn=lambda cfg, t, c: pushed.append((t, c)) or True)
    assert res["status"] == "needs_confirm" and res["notified"] is True
    assert cap["url"].endswith("/tradeoffer/999/accept")
    assert cap["role"] == ss.ROLE_TRADE
    assert cap["fields"]["sessionid"] == "sid-123"
    assert cap["fields"]["tradeofferid"] == "999"
    assert cap["fields"]["partner"] == "76561198244190012"
    assert len(pushed) == 1
    assert "待手机确认" in pushed[0][0] and "999" in pushed[0][1]
    assert "UUYP 订单 O1" in pushed[0][1]

    # 3) 接受报价: Steam 返回错误
    ss.http_post = lambda url, **kw: Resp(200, {"strError": "Offer not active"})
    res = stt.accept_trade_offer("999", {}, notify_fn=lambda *a: True)
    assert res["status"] == "error" and "not active" in res["error"]

    # 4) 接受报价: 无需手机确认直接成功
    ss.http_post = lambda url, **kw: Resp(200, {"tradeid": "999"})
    pushed.clear()
    res = stt.accept_trade_offer(
        "999", {}, notify_fn=lambda cfg, t, c: pushed.append((t, c)) or True)
    assert res["status"] == "accepted" and not pushed

    # 5) 发送报价: 构造 730/2 assets + token,并要求手机确认
    cap = {}

    def post_send(url, **kw):
        cap.update(url=url, fields=kw.get("fields"))
        return Resp(200, {"tradeofferid": "321", "needs_mobile_confirmation": True})

    ss.http_post = post_send
    pushed.clear()
    res = stt.send_trade_offer(
        "76561198244190012", "tok123", ["111", "222"], {},
        message="hi", context="订单 O2",
        notify_fn=lambda cfg, t, c: pushed.append((t, c)) or True)
    assert res["status"] == "needs_confirm" and res["offer_id"] == "321"
    assert cap["url"].endswith("/tradeoffer/new/send")
    f = cap["fields"]
    assert f["sessionid"] == "sid-123" and f["partner"] == "76561198244190012"
    assert f["tradeoffermessage"] == "hi"
    offer = json.loads(f["json_tradeoffer"])
    assert offer["me"]["assets"] == [
        {"appid": "730", "contextid": "2", "amount": "1", "assetid": "111"},
        {"appid": "730", "contextid": "2", "amount": "1", "assetid": "222"},
    ]
    assert offer["them"]["assets"] == []
    assert json.loads(f["trade_offer_create_params"])["trade_offer_access_token"] == "tok123"
    assert len(pushed) == 1 and "发送报价" in pushed[0][0] and "321" in pushed[0][1]

    # 6) check_deliver 集成: 非观察模式自动接受,只调用一次
    calls, alerts = [], []
    orig_accept = stt.accept_trade_offer
    stt.accept_trade_offer = lambda offer_id, cfg, context="": (
        calls.append((offer_id, context)) or {"status": "needs_confirm"})
    wi.notify = lambda cfg, t, c: alerts.append((t, c))
    wi.log = lambda cfg, text: None
    tmp = tempfile.mkdtemp(prefix="steam_trade_test_")
    cfg = {"auto_state_file": os.path.join(tmp, "state.json"),
           "steam_auto_accept": True}

    class FakeUU:
        def wait_deliver_list(self):
            return ([{"order_no": "O1", "name": "Item A", "price": 10,
                      "offer_id": "777", "offer_type": 2, "buyer_uid": "u1"}], {})

    wi.check_deliver(cfg, FakeUU())
    wi.check_deliver(cfg, FakeUU())
    assert len(calls) == 1 and calls[0][0] == "777"
    assert "O1" in calls[0][1]
    assert not alerts, ("needs_confirm 由 steam_trade 推送,不应重复", alerts)
    state = json.load(open(cfg["auto_state_file"], encoding="utf-8"))
    assert state["deliver_O1"]["accept_status"] == "needs_confirm"

    # 7) 观察模式(notify_only=true)默认不自动接受,只提醒
    calls.clear(); alerts.clear()
    cfg2 = {"auto_state_file": os.path.join(tmp, "state2.json"), "notify_only": True}
    wi.check_deliver(cfg2, FakeUU())
    assert not calls
    assert any(t == "UUYP 待发货提醒" for t, _ in alerts)
finally:
    stt._session_ready = orig_ready
    if "orig_accept" in globals():
        stt.accept_trade_offer = orig_accept
    ss.http_get, ss.http_post = orig_get, orig_post

print("=== PASS: steam_trade 接/发报价+手机确认提醒+check_deliver 集成 ===")
