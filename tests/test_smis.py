"""smis 发现层单测:零网络,验证 Auth 头/请求体/映射与回退"""
import base64
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import smis
import auto_buy_test as abt

# 1) Auth 头:能被同一 key/iv 解密回毫秒时间戳
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
ts_ms = 1798039371000
hdr = smis.auth_header(ts_ms)
raw = base64.b64decode(hdr)
dec = Cipher(algorithms.AES(smis.KEY), modes.CBC(smis.KEY)).decryptor()
plain = dec.update(raw) + dec.finalize()
unp = padding.PKCS7(128).unpadder()
assert (unp.update(plain) + unp.finalize()).decode() == str(ts_ms)
assert smis.AUTH2 == "3d4b7647-283e-5f5b-8c1c-65ff8b166e97"

# 2) 请求体:平台/价格区间/成交量/比例上限来自我们的配置
cfg = {"min_price": 10, "buy_max_item_price": 100, "min_turnover": 10,
       "prefilter_ratio_max": 1.0, "smis_max_ratio": 0.95}
body = smis.build_exchange_body(cfg, page=2, page_size=50)
assert body["platforms"] == ["buff", "uuyp"] and body["pageNum"] == 2
assert body["minPrice"] == "10" and body["maxPrice"] == 100.0
assert body["minTransactionQuantity"] == "10" and body["maxRate"] == "0.95"
assert body["pageSize"] == 50 and body["model"] == 0

# 3) smis 列表项 → 候选映射(过滤/场地选择/原始行归一化)
sample_items = [
    {"id": 1, "appid": 730, "game": "csgo", "hashName": "Test | Cheap (FN)",
     "cnName": "测试甲", "uuypId": 111, "buffId": 222,
     "uuypSellPrice": 30.0, "uuypSellNum": 5, "uuypBuyPrice": 28.0, "uuypBuyNum": 3,
     "buffSellPrice": 32.0, "buffBuyPrice": 29.0,
     "steamSellPrice": 60.0, "steamBuyPrice": 54.0, "steamTransactionQuantity": 20,
     "extremeRatio": 0.5747, "updateTime": "2026-12-24 00:30:00"},
    {"id": 2, "appid": 730, "game": "csgo", "hashName": "Test | BuffCheap (FN)",
     "cnName": "测试乙", "uuypId": 333, "buffId": 444,
     "uuypSellPrice": 45.0, "uuypBuyPrice": 40.0,
     "buffSellPrice": 35.0, "buffBuyPrice": 33.0,
     "steamSellPrice": 50.0, "steamBuyPrice": 46.0, "steamTransactionQuantity": 15,
     "extremeRatio": 0.8049, "updateTime": "2026-12-24 00:30:00"},
    # 成交量不足 → 过滤
    {"id": 3, "appid": 730, "game": "csgo", "hashName": "Test | Thin (FN)",
     "cnName": "测试丙", "uuypId": 555, "buffId": 666,
     "uuypSellPrice": 20.0, "buffSellPrice": 21.0,
     "steamSellPrice": 40.0, "steamBuyPrice": 38.0, "steamTransactionQuantity": 3,
     "extremeRatio": 0.5747, "updateTime": "2026-12-24 00:30:00"},
    # 平台价超出 100 → 过滤
    {"id": 4, "appid": 730, "game": "csgo", "hashName": "Test | Pricey (FN)",
     "cnName": "测试丁", "uuypId": 777, "buffId": 888,
     "uuypSellPrice": 150.0, "buffSellPrice": 151.0,
     "steamSellPrice": 300.0, "steamBuyPrice": 280.0, "steamTransactionQuantity": 30,
     "extremeRatio": 0.5747, "updateTime": "2026-12-24 00:30:00"},
    # Steam 买一/卖一比 <0.85 → 流动性过滤
    {"id": 5, "appid": 730, "game": "csgo", "hashName": "Test | Wide (FN)",
     "cnName": "测试戊", "uuypId": 999, "buffId": 1000,
     "uuypSellPrice": 20.0, "buffSellPrice": 21.0,
     "steamSellPrice": 40.0, "steamBuyPrice": 30.0, "steamTransactionQuantity": 30,
     "extremeRatio": 0.5747, "updateTime": "2026-12-24 00:30:00"},
]
orig_fetch = smis.fetch_exchange
smis.fetch_exchange = lambda cfg, pages=8, page_size=50, log_fn=None: (sample_items, "smis")
cfg2 = {"min_price": 10, "buy_max_item_price": 100, "min_turnover": 10,
        "min_bid_ask": 0.85, "prefilter_ratio_max": 1.0, "net_multiplier": 0.8696,
        "smis_discovery_enable": True}
seen_rows = []
try:
    cands, scanned = abt.scan_candidates(cfg2, 2, collect=seen_rows.extend)
finally:
    smis.fetch_exchange = orig_fetch
assert scanned == 5 and len(cands) == 2, (scanned, [c["name"] for c in cands])
by = {c["name"]: c for c in cands}
a = by["Test | Cheap (FN)"]
assert a["venue"] == "UUYP" and a["template_id"] == "111" and a["buff_id"] == 222
assert a["yyyp_ask"] == 30.0 and a["buff_sell"] == 32.0 and a["steam_sell"] == 60.0
assert a["turnover"] == 20 and a["bid_ask"] == 0.9
assert a["csqaq_id"] is None and a["smis_id"] == 1
b = by["Test | BuffCheap (FN)"]
assert b["venue"] == "BUFF" and b["ratio"] == round(35.0 / (50.0 * 0.8696), 3)
# collect 回调收到与 csqaq 同键的归一化原始行(供 price_obs 落库)
assert len(seen_rows) == 5
assert seen_rows[0]["market_hash_name"] == "Test | Cheap (FN)"
assert seen_rows[0]["yyyp_sell_price"] == 30.0 and seen_rows[0]["yyyp_id"] == 111
assert seen_rows[0]["steam_sell_price"] == 60.0 and seen_rows[0]["turnover_number"] == 20

# 4) smis 不可用 → 回退 csqaq 发现层
called = {"csqaq": 0}
orig_csqaq = abt._scan_candidates_csqaq
abt._scan_candidates_csqaq = lambda cfg, pages, collect=None: (called.__setitem__("csqaq", called["csqaq"] + 1) or [], called["csqaq"],)
smis.fetch_exchange = lambda cfg, pages=8, page_size=50, log_fn=None: ([], "error")
try:
    out, n = abt.scan_candidates(dict(cfg2, csqaq_token=""), 1)
finally:
    smis.fetch_exchange = orig_fetch
    abt._scan_candidates_csqaq = orig_csqaq
assert called["csqaq"] == 1 and out == []
print("=== PASS: smis 发现层 Auth/请求体/候选映射/回退 ===")

# 5) 求购单执行计划:BUY 贴卖一挂求购、BID 挂目标折扣限价、BUFF/REJECT 跳过
cands_plan = [
    {"name": "DirectBuy", "cn_name": "直接买", "template_id": "1", "venue": "UUYP",
     "fresh_ask": 15.0, "decision": {"action": "BUY", "qty": 3, "fresh_ask": 15.0}},
    {"name": "PlaceBid", "cn_name": "挂求购", "template_id": "2", "venue": "UUYP",
     "fresh_ask": 13.64, "decision": {"action": "BID", "qty": 1, "order_price": 13.15}},
    {"name": "BuffOnly", "cn_name": "BUFF", "template_id": "3", "buff_id": 777,
     "venue": "BUFF", "fresh_ask": 11.0,
     "decision": {"action": "BID", "qty": 1, "order_price": 10.56}},
    {"name": "Rejected", "cn_name": "拦截", "template_id": "4", "venue": "UUYP",
     "fresh_ask": 10.0, "decision": {"action": "REJECT", "qty": 0}},
]
plan = abt.build_buy_order_plan(cands_plan, {"uuyp_buy_price_step": 0.1})
assert len(plan) == 3
assert plan[2]["venue"] == "BUFF" and plan[2]["buff_id"] == 777 and plan[2]["price"] == 10.5
# 卖一 15.0 本身是0.1倍数,但求购要严格低于卖一 → 14.9
assert plan[0]["action"] == "BUY" and plan[0]["price"] == 14.9 and plan[0]["qty"] == 3
assert plan[0]["route"] == "贴卖一挂求购"
# 13.15 不是 0.1 倍数 → 向下取最高合法求购价 13.1
assert plan[1]["action"] == "BID" and plan[1]["price"] == 13.1 and plan[1]["qty"] == 1
assert plan[1]["route"] == "挂求购"
# 卖一 13.64(2位小数)→ 贴卖一求购向下取 13.6
c_ask = [{"name": "AskTick", "cn_name": "步长", "template_id": "9", "venue": "UUYP",
          "fresh_ask": 13.64, "decision": {"action": "BUY", "qty": 1, "fresh_ask": 13.64}}]
assert abt.build_buy_order_plan(c_ask, {"uuyp_buy_price_step": 0.1})[0]["price"] == 13.6
# 卖一 10.0 → 卖一之下最高合法价 9.9 < 最低价 10 → 不挂
c_min = [{"name": "AskMin", "cn_name": "最低价", "template_id": "8", "venue": "UUYP",
          "fresh_ask": 10.0, "decision": {"action": "BUY", "qty": 1, "fresh_ask": 10.0}}]
assert abt.build_buy_order_plan(c_min, {"uuyp_buy_price_step": 0.1, "min_price": 10}) == []
# BUFF 缺 buff_id → 不执行
c_nobuf = [{"name": "NoBuffId", "cn_name": "缺ID", "template_id": "5", "venue": "BUFF",
            "fresh_ask": 10.0, "decision": {"action": "BID", "qty": 1, "order_price": 9.5}}]
assert abt.build_buy_order_plan(c_nobuf, {"uuyp_buy_price_step": 0.1}) == []
print("=== PASS: BUY/BID 求购单执行计划(UUYP+BUFF) ===")

# 6) 自动挂单:BUY/BID 转 UUYP 求购单、已有同品种跳过、通知结果
class PlaceFakeUU:
    def __init__(self, active=None):
        self.active = active or []
        self.calls = []

    def search_purchase_order_list(self, page_index=1, page_size=40, status=20):
        return {"code": 0, "data": self.active if page_index == 1 else []}

    def publish_purchase_order(self, tid, hash_name, cn_name, price, qty):
        self.calls.append((tid, hash_name, cn_name, price, qty))
        return {"code": 0, "data": {"orderNo": "N1"}}

cfg_place = {"buy_auto_place_enable": True, "uuyp_buy_price_step": 0.1,
             "buy_auto_place_buff_enable": False, "buy_auto_place_live_check": False,
             "min_price": 10, "max_open_orders": 50, "max_frozen": 100,
             "obs_db": os.path.join(TMP.name if "TMP" in dir() else "/tmp", "x.db")}
# 用临时目录避免依赖前面 TMP 清理后的路径
import tempfile as _tf
_tmpd = _tf.TemporaryDirectory()
cfg_place["obs_db"] = os.path.join(_tmpd.name, "o.db")
notes_place = []
uu_place = PlaceFakeUU()
res_place = abt.auto_place_buy_orders(
    cfg_place, uu_place,
    [{"name": "DirectTick", "cn_name": "贴卖一", "template_id": "11", "venue": "UUYP",
      "fresh_ask": 13.64, "decision": {"action": "BUY", "qty": 2, "fresh_ask": 13.64}},
     {"name": "BidTick", "cn_name": "挂求购", "template_id": "12", "venue": "UUYP",
      "fresh_ask": 13.64, "decision": {"action": "BID", "qty": 1, "order_price": 13.15}}],
    log_fn=lambda s: None, notify_fn=lambda cfg, t, c: notes_place.append((t, c)))
assert res_place["placed"] == 2 and res_place["failed"] == 0, res_place
assert uu_place.calls[0][3] == 13.6 and uu_place.calls[0][4] == 2
assert uu_place.calls[1][3] == 13.1 and uu_place.calls[1][4] == 1
assert notes_place and "求购单已自动挂出" in notes_place[0][0]

# 已有同品种求购中 → 跳过
uu_dup = PlaceFakeUU(active=[{"orderNo": "A1", "templateId": 11,
                              "commodityName": "贴卖一", "unitPrice": "13.6", "quantity": 1}])
res_dup = abt.auto_place_buy_orders(
    cfg_place, uu_dup,
    [{"name": "DirectTick", "cn_name": "贴卖一", "template_id": "11", "venue": "UUYP",
      "fresh_ask": 13.64, "decision": {"action": "BUY", "qty": 1, "fresh_ask": 13.64}}],
    log_fn=lambda s: None)
assert res_dup["skipped"] == 1 and res_dup["placed"] == 0 and not uu_dup.calls

# 挂单前实时复核:当前买一已 ≥ 目标价 → 跳过不挂
orig_live = abt.live_order_book_best_bid
abt.live_order_book_best_bid = lambda cfg, venue, template_id=None, buff_id=None: (13.9, [])
try:
    uu_live = PlaceFakeUU()
    res_live = abt.auto_place_buy_orders(
        dict(cfg_place, buy_auto_place_live_check=True), uu_live,
        [{"name": "DirectTick", "cn_name": "贴卖一", "template_id": "11", "venue": "UUYP",
          "fresh_ask": 13.64, "decision": {"action": "BUY", "qty": 1, "fresh_ask": 13.64}}],
        log_fn=lambda s: None)
    assert res_live["skipped"] == 1 and res_live["placed"] == 0 and not uu_live.calls, res_live
    # 当前买一 13.5 < 目标价 13.6 → 可挂
    abt.live_order_book_best_bid = lambda cfg, venue, template_id=None, buff_id=None: (13.5, [])
    uu_live2 = PlaceFakeUU()
    res_live2 = abt.auto_place_buy_orders(
        dict(cfg_place, buy_auto_place_live_check=True), uu_live2,
        [{"name": "DirectTick", "cn_name": "贴卖一", "template_id": "11", "venue": "UUYP",
          "fresh_ask": 13.64, "decision": {"action": "BUY", "qty": 1, "fresh_ask": 13.64}}],
        log_fn=lambda s: None)
    assert res_live2["placed"] == 1 and uu_live2.calls[0][3] == 13.6, res_live2
finally:
    abt.live_order_book_best_bid = orig_live

# BUFF 自动挂单:调 buff_create_buy_order,已有同 buff_id 跳过
orig_create = abt.buff_create_buy_order
orig_list_buff = getattr(om if "om" in globals() else None, "list_active_buff_orders", None)
created = []
def fake_create(cfg, gid, price, qty):
    created.append((gid, price, qty))
    return {"status": "ok", "order_id": "B1"}
abt.buff_create_buy_order = fake_create
try:
    cfg_buff = dict(cfg_place, buy_auto_place_buff_enable=True)
    # 无现有 BUFF 挂单
    import order_monitor as _om
    _orig_lb = _om.list_active_buff_orders
    _om.list_active_buff_orders = lambda cfg, log_fn=None: []
    try:
        notes_b = []
        res_buff = abt.auto_place_buy_orders(
            cfg_buff, PlaceFakeUU([]),
            [{"name": "BuffOnly", "cn_name": "BUFF", "buff_id": 777, "venue": "BUFF",
              "fresh_ask": 11.0, "decision": {"action": "BID", "qty": 1, "order_price": 10.56}}],
            log_fn=lambda s: None, notify_fn=lambda cfg, t, c: notes_b.append((t, c)))
        assert res_buff["placed"] == 1 and created == [(777, 10.5, 1)], (res_buff, created)
        assert notes_b and "[BUFF]" in notes_b[0][1]
        # 已有同 buff_id → 跳过
        _om.list_active_buff_orders = lambda cfg, log_fn=None: [
            {"order_no": "B9", "buff_id": "777", "cn_name": "BUFF", "price": 9.5, "qty": 1, "venue": "BUFF"}]
        res_buff2 = abt.auto_place_buy_orders(
            cfg_buff, PlaceFakeUU([]),
            [{"name": "BuffOnly", "cn_name": "BUFF", "buff_id": 777, "venue": "BUFF",
              "fresh_ask": 11.0, "decision": {"action": "BID", "qty": 1, "order_price": 10.56}}],
            log_fn=lambda s: None)
        assert res_buff2["skipped"] == 1 and res_buff2["placed"] == 0, res_buff2
    finally:
        _om.list_active_buff_orders = _orig_lb
finally:
    abt.buff_create_buy_order = orig_create
_tmpd.cleanup()
print("=== PASS: 自动挂单(BUY贴卖一/BID限价/步长向下取/去重/BUFF) ===")
