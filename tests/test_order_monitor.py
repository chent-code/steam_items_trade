"""求购单复查单测:零网络,验证解析/规则判定/自动撤单/观察模式/去重"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import order_monitor as om
import price_obs as po
import auto_buy_test as abt

TMP = tempfile.TemporaryDirectory()
CFG = {
    "obs_db": os.path.join(TMP.name, "obs.db"),
    "order_monitor_state_file": os.path.join(TMP.name, "mon_state.json"),
    "order_monitor_enabled": True, "order_monitor_auto_cancel": True,
    "order_monitor_notify_hours": 6, "order_monitor_max_per_round": 10,
    "order_monitor_sleep": 0,
    "net_multiplier": 0.8696, "min_price": 10, "buy_max_item_price": 100,
    "buy_base_price": 50, "buy_target_ratio": 0.75,
    "buy_ratio_step_per_10": 0.01, "buy_ask_tolerance": 0.10,
    "min_listed_weeks": 10, "steam_min_listed_weeks": 10,
    "notify_only": False, "order_monitor_buff_enable": False,
    "order_monitor_rank_check": False,
}
NET = 0.8696


# 1) 响应/字段解析
raw1 = {"orderNo": "O1", "templateId": 123, "templateHashName": "AK-47 | Redline",
        "commodityName": "红线", "purchasePrice": "30.5", "purchaseNum": 2,
        "statusName": "求购中"}
o1 = om.parse_order(raw1)
assert o1["order_no"] == "O1" and o1["price"] == 30.5 and o1["qty"] == 2
assert o1["name"] == "AK-47 | Redline" and o1["cn_name"] == "红线"
raw2 = {"id": 99, "marketHashName": "M4A1-S | Printstream", "price": 12,
        "quantity": 1, "order_no": "O2"}
o2 = om.parse_order(raw2)
assert o2["order_no"] == "O2" and o2["price"] == 12 and o2["qty"] == 1
assert om._extract_raw_list({"code": 0, "data": [raw1]}) == [raw1]
assert om._extract_raw_list({"Data": {"orderList": [raw2]}}) == [raw2]
assert om._extract_raw_list({"data": []}) == []

# 1b) BUFF「正在求购」页面解析
buff_html = """
<table><tbody>
<tr>
  <td><a href="/goods/777203"><h3><span class="textOne">印花 | 焚化 (全息)</span></h3></a></td>
  <td data-price="14.8"></td>
  <td>0/3</td>
  <td>
    <a href="javascript:;" class="i_Btn i_Btn_mid2 buy-order-change-price"
       data-orderid="261223T1567799362" data-price="14.8" data-remain-num="3"
       data-real-num="0" data-num="3" data-pay-method="94" data-goods-id="777203">改价</a>
    <a href="javascript:" class="cancel-buy-order"
       data-orderid="261223T1567799362" data-price="14.8" data-remain-num="3"
       data-real-num="0" data-num="3" data-pay-method="94">终止求购</a>
  </td>
</tr>
</tbody></table>
"""
bo = om._parse_buff_wait_supply_html(buff_html)
assert len(bo) == 1, bo
assert bo[0]["order_no"] == "261223T1567799362" and bo[0]["buff_id"] == "777203"
assert bo[0]["price"] == 14.8 and bo[0]["qty"] == 3 and bo[0]["filled"] == 0
assert bo[0]["cn_name"] == "印花 | 焚化 (全息)" and bo[0]["venue"] == "BUFF"

# 2) 规则判定(纯函数)
def metrics(pred, eligible=True, reason="", listed_weeks=20.0):
    return {"eligible": eligible, "reason": reason,
            "steam_pred7": pred, "steam_price_now": pred + 1,
            "steam_weekly_decay": 0.02, "listed_weeks": listed_weeks}


order = {"order_no": "O1", "name": "AK-47 | Redline", "price": 30.0, "qty": 1}
# 预测退出 48 → 到手 41.74;30/41.74=0.7187 ≤ 0.75 → 保留
d_keep = om.evaluate_order(order, metrics(48.0), CFG, ref_price=30.0)
assert d_keep["action"] == "keep" and abs(d_keep["ratio"] - 30.0 / (48.0 * NET)) < 1e-3
assert d_keep["target_ratio"] == 0.75
# Steam 价跌到预测退出 40 → 30/(40*0.8696)=0.862 > 0.75 → 撤单
d_cancel = om.evaluate_order(order, metrics(40.0), CFG, ref_price=30.0)
assert d_cancel["action"] == "cancel" and d_cancel["reason"] == "ratio_too_high", d_cancel
assert abs(d_cancel["new_target_price"] - 0.75 * 40.0 * NET) < 0.02  # floor 到分
# 60 元档目标比值 0.74
d60 = om.evaluate_order({"price": 60.0}, metrics(100.0), CFG, ref_price=60.0)
assert abs(d60["target_ratio"] - 0.74) < 1e-6
# 近期尖峰回落:退出估值取预测价与尖峰回落基准的较小者
m_spike = metrics(60.0)
m_spike.update({"spike": True, "spike_base": 40.0})
d_spike = om.evaluate_order(order, m_spike, CFG, ref_price=30.0)
assert d_spike["action"] == "cancel" and d_spike["reason"] == "ratio_too_high", d_spike
assert abs(d_spike["steam_pred7"] - 40.0) < 1e-9, d_spike
# 回落基准高于预测价时仍用预测价
m_spike2 = metrics(48.0)
m_spike2.update({"spike": True, "spike_base": 52.0})
d_spike2 = om.evaluate_order(order, m_spike2, CFG, ref_price=30.0)
assert d_spike2["action"] == "keep" and abs(d_spike2["steam_pred7"] - 48.0) < 1e-9, d_spike2
# 新品 → 撤单;数据不足/抓取失败 → 跳过不撤单
dn = om.evaluate_order(order, metrics(40.0, eligible=False, reason="new_listing",
                                      listed_weeks=5.0), CFG, ref_price=30.0)
assert dn["action"] == "cancel" and dn["reason"] == "new_listing"
ds = om.evaluate_order(order, metrics(40.0, eligible=False,
                                      reason="insufficient_recent_trades"), CFG)
assert ds["action"] == "skip"
assert om.evaluate_order(order, None, CFG)["action"] == "skip"
# 价格越界 / 价格单位异常
assert om.evaluate_order({"price": 120.0}, metrics(200.0), CFG, ref_price=120.0)["reason"] == "price_out_of_range"
assert om.evaluate_order({"price": 3130.0}, metrics(200.0), CFG)["action"] == "skip"


# 3) 调度全流程:保留 / 自动撤单 / 观察模式 / 跳过 / 撤单失败
class FakeUU:
    def __init__(self, orders, del_rsp=None):
        self.orders = orders
        self.del_rsp = del_rsp or {"code": 0}
        self.deleted = []

    def search_purchase_order_list(self, page_index=1, page_size=40, status=20):
        if page_index > 1:
            return {"code": 0, "data": []}
        return {"code": 0, "data": self.orders}

    def delete_purchase_order(self, ids):
        self.deleted.append(list(ids))
        return self.del_rsp


raws = [
    {"orderNo": "D1", "templateHashName": "DropItem", "commodityName": "跌价品",
     "purchasePrice": 30.0, "purchaseNum": 1},
    {"orderNo": "K1", "templateHashName": "KeepItem", "commodityName": "达标品",
     "purchasePrice": 12.0, "purchaseNum": 1},
    {"orderNo": "S1", "templateHashName": "NoDataItem", "commodityName": "无数据",
     "purchasePrice": 20.0, "purchaseNum": 1},
]
PREDS = {"DropItem": 40.0, "KeepItem": 48.0, "NoDataItem": None}


def fake_metrics(cookie, name, cfg=None, role=None, now=None):
    p = PREDS.get(name)
    if p is None:
        return None
    return metrics(p)


orig_cookie, orig_metrics, orig_sleep = abt.steam_cookie, abt.steam_price_metrics, om.time.sleep
abt.steam_cookie = lambda cfg=None, role=None: "fake-cookie"
abt.steam_price_metrics = fake_metrics
om.time.sleep = lambda s: None
try:
    notes = []
    uu = FakeUU(raws)
    res = om.monitor_purchase_orders(CFG, uu, now_ts=1_700_000_000,
                                     log_fn=lambda s: None,
                                     notify_fn=lambda cfg, t, c: notes.append((t, c)))
    assert res["checked"] == 3 and res["keep"] == 1 and res["cancelled"] == 1 and res["skip"] == 1, res
    assert uu.deleted == [["D1"]], uu.deleted
    assert any(t == "求购单已自动撤单" and "跌价品" in c for t, c in notes), notes

    # 观察模式:不撤单,只推建议;冷却期内不重复推
    cfg_obs = dict(CFG, notify_only=True, order_monitor_follow_notify_only=True,
                   order_monitor_state_file=os.path.join(TMP.name, "obs_state.json"))
    notes.clear()
    uu2 = FakeUU(raws[:1])
    res2 = om.monitor_purchase_orders(cfg_obs, uu2, now_ts=1_700_000_000,
                                      log_fn=lambda s: None,
                                      notify_fn=lambda cfg, t, c: notes.append((t, c)))
    assert res2["suggest"] == 1 and uu2.deleted == []
    assert any(t == "求购复查:建议撤单" for t, _ in notes)
    notes.clear()
    res3 = om.monitor_purchase_orders(cfg_obs, uu2, now_ts=1_700_000_600,
                                      log_fn=lambda s: None,
                                      notify_fn=lambda cfg, t, c: notes.append((t, c)))
    assert res3["suggest"] == 0 and not notes  # 6h 冷却
    res4 = om.monitor_purchase_orders(cfg_obs, uu2, now_ts=1_700_000_000 + 7 * 3600,
                                      log_fn=lambda s: None,
                                      notify_fn=lambda cfg, t, c: notes.append((t, c)))
    assert res4["suggest"] == 1 and notes

    # 撤单失败:通知失败,不改结果
    notes.clear()
    cfg_fail = dict(CFG, order_monitor_state_file=os.path.join(TMP.name, "fail_state.json"))
    uu3 = FakeUU(raws[:1], del_rsp={"code": 500, "msg": "fail"})
    res5 = om.monitor_purchase_orders(cfg_fail, uu3, now_ts=1_700_000_000,
                                      log_fn=lambda s: None,
                                      notify_fn=lambda cfg, t, c: notes.append((t, c)))
    assert res5["failed"] == 1 and not res5["cancelled"]
    assert any(t == "求购单自动撤单失败" for t, _ in notes)
finally:
    abt.steam_cookie, abt.steam_price_metrics, om.time.sleep = orig_cookie, orig_metrics, orig_sleep

# 4) 缺 market_hash_name 时用 template_id/中文名从观测库反查
con = po.connect(cfg=CFG)
po.record_exchange_rows(CFG, [{
    "market_hash_name": "Resolved | Skin", "name": "反查品", "id": 1,
    "yyyp_id": 777, "yyyp_sell_price": 30.0, "steam_sell_price": 50.0,
    "turnover_number": 30}], ts_epoch=1_700_000_000, con=con)
assert om.resolve_order_name(con, {"name": "", "template_id": "777", "cn_name": ""}) == "Resolved | Skin"
assert om.resolve_order_name(con, {"name": "", "template_id": "", "cn_name": "反查品"}) == "Resolved | Skin"

# 4b) 平台卖一跌破求购价 → 撤单/改价提示
d_ask = om.evaluate_order(order, metrics(48.0), CFG, ref_price=30.0, current_ask=25.0)
assert d_ask["action"] == "cancel" and d_ask["reason"] == "ask_below_bid", d_ask
d_ask_eq = om.evaluate_order(order, metrics(48.0), CFG, ref_price=30.0, current_ask=30.0)
assert d_ask_eq["action"] == "keep"
d_ask_hi = om.evaluate_order(order, metrics(48.0), CFG, ref_price=30.0, current_ask=32.0)
assert d_ask_hi["action"] == "keep"

# 4b2) 被超价但仍在买一~买三 → 不撤单;跌出前 3 → 撤单;book_rank 定价/同价时间优先
book_u = [
    {"purchaseNo": "TOP", "purchasePrice": 31.5, "surplusQuantity": 2},
    {"purchaseNo": "O1", "purchasePrice": 30.0, "surplusQuantity": 1},
    {"purchaseNo": "O2", "purchasePrice": 30.0, "surplusQuantity": 1},
    {"purchaseNo": "O3", "purchasePrice": 29.0, "surplusQuantity": 1},
]
assert om.book_rank("UUYP", "TOP", book_u) == (1, 31.5)
assert om.book_rank("UUYP", "O1", book_u) == (2, 31.5)
assert om.book_rank("UUYP", "O2", book_u) == (3, 31.5)
assert om.book_rank("UUYP", "O3", book_u) == (4, 31.5)
assert om.book_rank("UUYP", "MISSING", book_u) == (None, 31.5)
# 名次 2/3:即使已被超价(当前买一 31.5 > 我方 30)仍保留
d_r2 = om.evaluate_order(order, metrics(48.0), CFG, ref_price=30.0, rank=2, best_bid=31.5)
assert d_r2["action"] == "keep" and d_r2["rank"] == 2, d_r2
d_r3 = om.evaluate_order(order, metrics(48.0), CFG, ref_price=30.0, rank=3, best_bid=31.5)
assert d_r3["action"] == "keep", d_r3
# 名次 4:跌出前 3 → 撤单
d_r4 = om.evaluate_order(order, metrics(48.0), CFG, ref_price=30.0, rank=4, best_bid=31.5)
assert d_r4["action"] == "cancel" and d_r4["reason"] == "rank_too_low", d_r4
# 可通过配置放宽/收紧前三规则
assert om.evaluate_order(order, metrics(48.0), dict(CFG, order_monitor_max_rank=5),
                         ref_price=30.0, rank=4, best_bid=31.5)["action"] == "keep"
# BUFF 订单簿字段(price/id)同样计算名次
book_b = [{"id": "B9", "price": "31.8"}, {"id": "B8", "price": "31.8"},
          {"id": "B7", "price": "30.0"}]
assert om.book_rank("BUFF", "B8", book_b) == (2, 31.8)
assert om.book_rank("BUFF", "B7", book_b) == (3, 31.8)

class AskFakeUU(FakeUU):
    def call(self, method, path, data=None):
        if "GetCsGoPagedList" in path:
            return {"Data": {"CommodityList": [{"Price": "25.0"}]}}
        return {"Data": {}}

abt.steam_cookie = lambda cfg=None, role=None: "fake-cookie"
abt.steam_price_metrics = fake_metrics
om.time.sleep = lambda s: None
try:
    notes_ask = []
    uu_ask = AskFakeUU([{"orderNo": "A1", "templateId": 123,
                         "templateHashName": "KeepItem", "commodityName": "达标品",
                         "purchasePrice": 30.0, "purchaseNum": 1}])
    cfg_ask = dict(CFG, order_monitor_state_file=os.path.join(TMP.name, "ask_state.json"))
    res_ask = om.monitor_purchase_orders(cfg_ask, uu_ask, now_ts=1_700_000_000,
                                         log_fn=lambda s: None,
                                         notify_fn=lambda cfg, t, c: notes_ask.append((t, c)))
    assert res_ask["cancelled"] == 1 and uu_ask.deleted == [["A1"]], (res_ask, uu_ask.deleted)
    assert any("已自动撤单" in t for t, _ in notes_ask)
finally:
    abt.steam_cookie, abt.steam_price_metrics, om.time.sleep = orig_cookie, orig_metrics, orig_sleep


# 4c) 求购单消失 → 推送"状态变化/可能已成交"
abt.steam_cookie = lambda cfg=None, role=None: "fake-cookie"
abt.steam_price_metrics = fake_metrics
om.time.sleep = lambda s: None
try:
    cfg_trk = dict(CFG, order_monitor_state_file=os.path.join(TMP.name, "track_state.json"))
    notes_trk = []
    uu_t1 = FakeUU([{"orderNo": "T1", "templateId": 123,
                     "templateHashName": "KeepItem", "commodityName": "达标品",
                     "purchasePrice": 12.0, "purchaseNum": 1}])
    r_t1 = om.monitor_purchase_orders(cfg_trk, uu_t1, now_ts=1_700_000_000,
                                      log_fn=lambda s: None,
                                      notify_fn=lambda cfg, t, c: notes_trk.append((t, c)))
    assert r_t1["keep"] == 1 and not notes_trk
    uu_t2 = FakeUU([])
    r_t2 = om.monitor_purchase_orders(cfg_trk, uu_t2, now_ts=1_700_000_600,
                                      log_fn=lambda s: None,
                                      notify_fn=lambda cfg, t, c: notes_trk.append((t, c)))
    assert r_t2["disappeared"] == 1, r_t2
    assert any(t == "求购单状态变化/可能已成交" and "T1" in c for t, c in notes_trk), notes_trk
    # 第三轮不重复推送
    notes_trk.clear()
    r_t3 = om.monitor_purchase_orders(cfg_trk, uu_t2, now_ts=1_700_001_200,
                                      log_fn=lambda s: None,
                                      notify_fn=lambda cfg, t, c: notes_trk.append((t, c)))
    assert r_t3.get("disappeared", 0) == 0 and not notes_trk
finally:
    abt.steam_cookie, abt.steam_price_metrics, om.time.sleep = orig_cookie, orig_metrics, orig_sleep

# 4d) BUFF 求购单复查:自动撤单 / 消失通知 / 部分成交通知
abt.steam_cookie = lambda cfg=None, role=None: "fake-cookie"
abt.steam_price_metrics = fake_metrics
om.time.sleep = lambda s: None
orig_list_buff = om.list_active_buff_orders
orig_cancel_buff = getattr(abt, "buff_cancel_buy_order", None)
orig_sell_order = getattr(abt, "buff_sell_order", None)
try:
    notes_b = []
    buff_raw = {"order_no": "B9", "name": "DropItem", "cn_name": "跌价品",
                "buff_id": "777203", "template_id": "", "price": 30.0, "qty": 1,
                "filled": 0, "remaining": 1, "venue": "BUFF"}
    om.list_active_buff_orders = lambda cfg, log_fn=None: [dict(buff_raw)]
    abt.buff_sell_order = lambda cfg, gid: (40.0, 3)
    cancels = []
    def fake_cancel(cfg, ids):
        cancels.append(list(ids))
        return {"status": "ok"}
    abt.buff_cancel_buy_order = fake_cancel
    cfg_b = dict(CFG, order_monitor_buff_enable=True,
                 order_monitor_state_file=os.path.join(TMP.name, "buff_state.json"))
    res_b = om.monitor_purchase_orders(cfg_b, FakeUU([]), now_ts=1_700_000_000,
                                       log_fn=lambda s: None,
                                       notify_fn=lambda cfg, t, c: notes_b.append((t, c)))
    assert res_b["cancelled"] == 1 and cancels == [["B9"]], (res_b, cancels)
    assert any(t == "求购单已自动撤单" and "BUFF" in c for t, c in notes_b), notes_b
    # 消失 → 通知含 BUFF 平台
    notes_b.clear()
    om.list_active_buff_orders = lambda cfg, log_fn=None: []
    uu_tmp = FakeUU([])
    # 先让状态里存在 act_B9
    with open(os.path.join(TMP.name, "buff_state.json"), "w", encoding="utf-8") as f:
        import json as _json
        _json.dump({"act_B9": {"cn_name": "跌价品", "price": 30.0, "qty": 1,
                               "venue": "BUFF", "filled": 0}}, f)
    res_b2 = om.monitor_purchase_orders(cfg_b, uu_tmp, now_ts=1_700_000_600,
                                        log_fn=lambda s: None,
                                        notify_fn=lambda cfg, t, c: notes_b.append((t, c)))
    assert res_b2["disappeared"] == 1, res_b2
    assert any(t == "求购单状态变化/可能已成交" and "平台 BUFF" in c for t, c in notes_b), notes_b
    # 部分成交(filled 增加)→ 通知
    notes_b.clear()
    om.list_active_buff_orders = lambda cfg, log_fn=None: [
        dict(buff_raw, name="KeepItem", cn_name="达标品", filled=1, qty=2)]
    with open(os.path.join(TMP.name, "buff_state.json"), "w", encoding="utf-8") as f:
        import json as _json
        _json.dump({"act_B9": {"cn_name": "达标品", "price": 30.0, "qty": 2,
                               "venue": "BUFF", "filled": 0}}, f)
    res_b3 = om.monitor_purchase_orders(cfg_b, FakeUU([]), now_ts=1_700_000_700,
                                        log_fn=lambda s: None,
                                        notify_fn=lambda cfg, t, c: notes_b.append((t, c)))
    assert any(t == "求购单部分成交" for t, _ in notes_b), notes_b
finally:
    om.list_active_buff_orders = orig_list_buff
    if orig_cancel_buff is not None:
        abt.buff_cancel_buy_order = orig_cancel_buff
    if orig_sell_order is not None:
        abt.buff_sell_order = orig_sell_order
    abt.steam_cookie, abt.steam_price_metrics, om.time.sleep = orig_cookie, orig_metrics, orig_sleep

con.close()
TMP.cleanup()
print("=== PASS: 求购单复查 解析/规则/自动撤单/观察模式/反查/BUFF ===")
