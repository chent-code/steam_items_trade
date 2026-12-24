"""Steam 新价格口径单测:零网络,验证近N笔成交均价 / 近M周平均跌幅 / 预测退出价 / 新品剔除"""
import os
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import auto_buy_test as abt

CFG = {
    "steam_trades_window": 100,
    "steam_decay_weeks": 10,
    "steam_min_listed_weeks": 10,
    "steam_launch_exclude_weeks": 2,
    "steam_decay_cap_pct": 10.0,
    "steam_min_decay_weeks": 4,
    # 基础口径测试:关闭新增强的回看/滞后/异常过滤,单独测试见后文
    "steam_price_max_lookback_days": 3650,
    "steam_min_price_trades": 20,
    "steam_price_lag_adjust": False,
    "steam_outlier_pct": 0,
}

# 1) 日期/价格解析
assert abt._parse_steam_dt("Dec 23 2026 01: +0") == datetime(2026, 12, 23, 1)
assert abt._parse_steam_dt("2026-12-23T01:00:00") == datetime(2026, 12, 23, 1)
assert abt._parse_steam_num("¥ 1,234.50") == 1234.5
assert abt._parse_steam_num("0.03") == 0.03

# 2) 正常成熟饰品:15 周、每周 -2%、每周成交量 50
#    → 最近 100 笔 = 最后两周;近 10 周平均周跌幅 = 2%;预测退出价 = 现价 × 0.98
monday = datetime(2026, 3, 2)  # 周一
entries = [(monday + timedelta(weeks=i), 100.0 * (0.98 ** i), 50.0)
           for i in range(15)]
now = monday + timedelta(weeks=14, days=10)  # 最后一周之后的下一周
m = abt.steam_metrics_from_entries(entries, CFG, now=now)
assert m["eligible"] and m["reason"] == "", m
assert m["trades_used"] == 100
exp_now = (100.0 * (0.98 ** 14) + 100.0 * (0.98 ** 13)) / 2
assert abs(m["steam_price_now"] - round(exp_now, 2)) < 0.01
assert abs(m["steam_weekly_decay"] - 0.02) < 1e-4, m
assert m["decay_weeks_used"] == 10
assert abs(m["steam_pred7"] - round(m["steam_price_now"] * 0.98, 2)) < 0.02
assert m["listed_weeks"] >= 15

# 3) 上市不满 10 周 → 直接排除
entries_new = [(monday + timedelta(weeks=i), 100.0 * (0.97 ** i), 50.0)
               for i in range(5)]
now_new = monday + timedelta(weeks=4, days=10)
m_new = abt.steam_metrics_from_entries(entries_new, CFG, now=now_new)
assert not m_new["eligible"] and m_new["reason"] == "new_listing", m_new
assert m_new["listed_weeks"] < 10

# 4) 剔除上市初期异常周:前 2 周每周 -20%,之后 9 周每周 -1%
#    默认 launch_exclude_weeks=2 → 平均跌幅 ≈1%(而不是被初期暴跌拉到 -4.5%)
entries_launch = []
p = 100.0
for i in range(11):
    entries_launch.append((monday + timedelta(weeks=i), p, 50.0))
    p *= 0.80 if i < 2 else 0.99
now_l = monday + timedelta(weeks=10, days=10)
m_l = abt.steam_metrics_from_entries(entries_launch, CFG, now=now_l)
assert m_l["eligible"], m_l
assert abs(m_l["steam_weekly_decay"] - 0.01) < 1e-4, m_l
# 不剔除初期时为 ~4.5%+
m_l0 = abt.steam_metrics_from_entries(
    entries_launch, dict(CFG, steam_launch_exclude_weeks=0), now=now_l)
assert m_l0["steam_weekly_decay"] > 0.04, m_l0

# 5) 价格上涨时跌幅按 0 处理(预测退出价=现价,不用乐观上涨)
entries_up = [(monday + timedelta(weeks=i), 100.0 * (1.02 ** i), 50.0)
              for i in range(15)]
m_up = abt.steam_metrics_from_entries(entries_up, CFG, now=now)
assert m_up["eligible"] and m_up["steam_weekly_decay"] == 0.0, m_up
assert abs(m_up["steam_pred7"] - m_up["steam_price_now"]) < 0.01

# 6) 跌幅上限截断
entries_crash = [(monday + timedelta(weeks=i), 100.0 * (0.5 ** i), 50.0)
                 for i in range(15)]
m_crash = abt.steam_metrics_from_entries(entries_crash, CFG, now=now)
assert abs(m_crash["steam_weekly_decay"] - 0.10) < 1e-6, m_crash

# 7) 数据不足/空
m_empty = abt.steam_metrics_from_entries([], CFG, now=now)
assert not m_empty["eligible"] and m_empty["reason"] == "steam_history_empty"
m_few = abt.steam_metrics_from_entries(entries[:3], CFG, now=now)
assert not m_few["eligible"] and m_few["reason"] == "insufficient_decay_weeks"

# 8) 成交窗口大于历史总成交量:用全部可用成交并标记 trades_used
entries_thin = [(monday + timedelta(weeks=i), 50.0, 5.0) for i in range(15)]
m_thin = abt.steam_metrics_from_entries(entries_thin, CFG, now=now)
assert m_thin["trades_used"] == 75 and m_thin["steam_price_now"] == 50.0

# 9) steam_price_metrics 抓取入口(注入 entries,不触网)
orig = abt._steam_pricehistory_entries
abt._steam_pricehistory_entries = lambda *a, **k: entries
try:
    mm = abt.steam_price_metrics("fake", "AK-47 | Redline", cfg=CFG, now=now)
    assert mm["eligible"] and mm["steam_pred7"] == m["steam_pred7"]
    abt._steam_pricehistory_entries = lambda *a, **k: None
    assert abt.steam_price_metrics("fake", "X", cfg=CFG, now=now) is None
finally:
    abt._steam_pricehistory_entries = orig

# 10) 决策层 enrich:预测退出价 → 卖一/求购比值与目标求购价
import invest_decision as idec
c = {"fresh_ask": 27.0, "steam_pred7": 48.0, "steam_price_now": 50.0,
     "steam_weekly_decay": 0.04, "listed_weeks": 20, "bid_price": 30.0,
     "bid_source": "realtime", "spike": False}
idec.enrich_candidate(c, {"net_multiplier": 0.8696, "buy_target_ratio": 0.75})
assert abs(c["ratio_ask"] - 27.0 / (48.0 * 0.8696)) < 1e-4
assert abs(c["ratio_bid"] - 30.0 / (48.0 * 0.8696)) < 1e-4
assert c["bid_target_price"] == 31.3

print("=== PASS: Steam 新价格口径(近N笔成交/近M周跌幅/预测退出/新品剔除/去上市初期) ===")

# 11) apply_steam_pricing 全流程:指标注入 → 卖一/求购比值 → 审核带内才查实时买一 → 决策
CFG2 = dict(CFG, net_multiplier=0.8696, buy_target_ratio=0.75,
            min_price=10, buy_max_item_price=100, buy_base_price=50,
            buy_ratio_step_per_10=0.01, buy_ask_tolerance=0.10,
            buy_max_per_item=3, max_pos_value=50, daily_budget=1000,
            cooldown_days=7, min_turnover=10, min_bid_ask=0.85)
items = [
    {"name": "Direct", "fresh_ask": 27.0, "fresh_ratio": 0.6, "venue": "UUYP",
     "csqaq_id": 1, "yyyp_buy": 22.0, "ask_levels": [27.0], "qty": 1,
     "turnover": 30, "bid_ask": 0.9, "spike": False, "trend": {}},
    {"name": "Bid", "fresh_ask": 33.0, "fresh_ratio": 0.7, "venue": "UUYP",
     "csqaq_id": 2, "yyyp_buy": 25.0, "ask_levels": [33.0], "qty": 1,
     "turnover": 30, "bid_ask": 0.9, "spike": False, "trend": {}},
    {"name": "BidHigh", "fresh_ask": 33.0, "fresh_ratio": 0.7, "venue": "UUYP",
     "csqaq_id": 3, "yyyp_buy": 25.0, "ask_levels": [33.0], "qty": 1,
     "turnover": 30, "bid_ask": 0.9, "spike": False, "trend": {}},
    {"name": "NewSkin", "fresh_ask": 27.0, "fresh_ratio": 0.6, "venue": "UUYP",
     "csqaq_id": 4, "yyyp_buy": 22.0, "ask_levels": [27.0], "qty": 1,
     "turnover": 30, "bid_ask": 0.9, "spike": False, "trend": {}},
    {"name": "TooExpensive", "fresh_ask": 150.0, "fresh_ratio": 0.7, "venue": "UUYP",
     "csqaq_id": 5, "yyyp_buy": 140.0, "ask_levels": [150.0], "qty": 1,
     "turnover": 30, "bid_ask": 0.9, "spike": False, "trend": {}},
]
bid_calls = []
metrics_calls = []


def fake_metrics(cookie, name, cfg=None, role=None, now=None):
    metrics_calls.append(name)
    base = {"steam_price_now": 50.0, "steam_pred7": 48.0,
            "steam_weekly_decay": 0.04, "decay_weeks_used": 10, "trades_used": 100,
            "listed_weeks": 20.0, "eligible": True, "reason": "", "deal7": 49.0}
    if name == "NewSkin":
        base.update(listed_weeks=5.0, eligible=False, reason="new_listing")
    return base


def fake_yyyp_bid(cfg, gid):
    bid_calls.append(gid)
    return {2: 30.0, 3: 32.0}.get(gid)


orig_metrics = abt.steam_price_metrics
orig_bid = abt.yyyp_bid_now
orig_sleep = abt.time.sleep
abt.steam_price_metrics = fake_metrics
abt.yyyp_bid_now = fake_yyyp_bid
abt.time.sleep = lambda s: None
try:
    abt.apply_steam_pricing(CFG2, items, "fake-cookie", log_fn=lambda s: None)
finally:
    abt.steam_price_metrics = orig_metrics
    abt.yyyp_bid_now = orig_bid
    abt.time.sleep = orig_sleep
by = {c["name"]: c for c in items}
# Direct: 卖一比值 0.647 ≤0.75 → 不查实时买一,仍保留快照买一
assert bid_calls == [2, 3], bid_calls
assert by["Direct"]["bid_source"] == "snapshot" and by["Direct"]["bid_price"] == 22.0
assert by["Direct"]["ratio_ask"] is not None and by["Direct"]["exit_expected"] == 48.0
assert by["Bid"]["bid_price"] == 30.0 and by["Bid"]["bid_source"] == "realtime"
assert by["NewSkin"]["steam_metrics"]["reason"] == "new_listing"
assert by["NewSkin"]["bid_price"] is None if "bid_price" in by["NewSkin"] else True
ctx0 = {"now_ts": 1_700_000_000, "positions": {}, "last_buys": {},
        "daily_spent": 0.0, "circuit": {"active": False}}
assert "TooExpensive" not in metrics_calls, metrics_calls
assert "price_above_max" in idec.decide_candidate(by["TooExpensive"], CFG2, ctx0)["reason_codes"]
assert idec.decide_candidate(by["Direct"], CFG2, ctx0)["action"] == "BUY"
d_bid = idec.decide_candidate(by["Bid"], CFG2, ctx0)
assert d_bid["action"] == "BID" and d_bid["order_price"] == 31.3
assert "bid_above_target" in idec.decide_candidate(by["BidHigh"], CFG2, ctx0)["reason_codes"]
assert "new_listing" in idec.decide_candidate(by["NewSkin"], CFG2, ctx0)["reason_codes"]
print("=== PASS: 购买流程(Steam预测价→卖一筛选→求购成为买一) ===")

# 12) 异常高价日剔除(余额转移等导致的畸高成交记录)
base = datetime(2026, 3, 2)
daily = []
for i in range(80):
    daily.append((base + timedelta(days=i), 100.0, 20.0))
# 第 76 天出现畸高成交(5000 元),应当被剔除,不影响最近 100 笔均价
daily[76] = (base + timedelta(days=76), 5000.0, 20.0)
now_d = base + timedelta(days=79, hours=12)
CFG_LB = dict(CFG, steam_price_max_lookback_days=14, steam_min_price_trades=20,
              steam_price_lag_adjust=True, steam_outlier_pct=0.5,
              steam_outlier_window_days=7, steam_outlier_min_neighbors=2)
mm = abt.steam_metrics_from_entries(daily, CFG_LB, now=now_d)
assert mm["outliers_removed"] == 1 if "outliers_removed" in mm else mm["steam_outliers_removed"] == 1, mm
assert mm["eligible"], mm
assert abs(mm["steam_price_raw"] - 100.0) < 0.01, mm
assert abs(mm["steam_price_now"] - 100.0) < 0.05, mm
# 关闭过滤时会被拉到 100 以上
mm_no = abt.steam_metrics_from_entries(daily, dict(CFG_LB, steam_outlier_pct=0), now=now_d)
assert mm_no["steam_price_raw"] > 120, mm_no

# 13) 低成交品回看天数限制 + 平均成交时点滞后校正
from datetime import datetime as _dt
mon = _dt(2026, 1, 5)  # 周一
daily_dec = [(mon + timedelta(days=i), 100.0 * (0.99 ** (i / 7.0)), 10.0)
             for i in range(105)]
now_dec = mon + timedelta(days=105)  # 第 15 周周一,前 15 周均为完整周
CFG_DEC = dict(CFG, steam_price_max_lookback_days=14, steam_min_price_trades=20,
               steam_price_lag_adjust=True, steam_outlier_pct=0.5)
md = abt.steam_metrics_from_entries(daily_dec, CFG_DEC, now=now_dec)
assert md["eligible"], md
assert 0.009 < md["steam_weekly_decay"] < 0.011, md
assert md["trades_used"] == 100, md  # 10 天×10 笔/天(受回看 14 天上限约束)
assert 4.5 <= md["steam_avg_trade_age_days"] <= 6.5, md
# 滞后校正:现价应低于未校正均价,差值≈ 周跌幅 × 平均年龄/7
lag_ratio = 1 - md["steam_price_now"] / md["steam_price_raw"]
exp_lag = md["steam_weekly_decay"] * md["steam_avg_trade_age_days"] / 7.0
assert 0.3 * exp_lag < lag_ratio < 1.3 * exp_lag, (lag_ratio, exp_lag)
# 关闭滞后校正则等于原始均价
md0 = abt.steam_metrics_from_entries(daily_dec, dict(CFG_DEC, steam_price_lag_adjust=False),
                                     now=now_dec)
assert abs(md0["steam_price_now"] - md0["steam_price_raw"]) < 0.01

# 极低成交:14 天回看内不足 20 笔 → 数据不足,不做决策
daily_thin = [(mon + timedelta(days=i), 100.0, 1.0) for i in range(105)]
thin = abt.steam_metrics_from_entries(daily_thin, CFG_DEC, now=now_dec)
assert not thin["eligible"] and thin["reason"] == "insufficient_recent_trades", thin
assert thin["trades_used"] == 14
# 日成交 3 笔:14 天约 42 笔可算(不足 100 笔用实际笔数)
daily_3 = [(mon + timedelta(days=i), 100.0, 3.0) for i in range(105)]
m3 = abt.steam_metrics_from_entries(daily_3, CFG_DEC, now=now_dec)
assert m3["eligible"] and 20 <= m3["trades_used"] < 100, m3
print("=== PASS: 异常价剔除/低成交回看上限/成交时点滞后校正 ===")

# 14) Steam pricehistory 币种识别与换算
assert abt._steam_currency_factor("¥", "", {})[0] == 1.0
assert abt._steam_currency_factor("￥", "", {})[0] == 1.0
f, cur = abt._steam_currency_factor("$", "", {"steam_usd_cny": 7.1})
assert abs(f - 7.1) < 1e-9 and cur == "USD"

class FakeResp:
    status_code = 200
    cookies = {}

    def json(self):
        return {"success": True, "price_prefix": "$", "price_suffix": "",
                "prices": [["Dec 23 2026 01: +0", 2.0, "10"]]}

orig_get = abt.steam_session.http_get
orig_save = abt._steam_save_cookie
abt.steam_session.http_get = lambda *a, **k: FakeResp()
abt._steam_save_cookie = lambda *a, **k: False
try:
    ents = abt._steam_pricehistory_entries("fake", "X", cfg={"steam_usd_cny": 7.0})
    assert ents and abs(ents[0][1] - 14.0) < 1e-9, ents
    ents_cny = None
finally:
    abt.steam_session.http_get = orig_get
    abt._steam_save_cookie = orig_save
print("=== PASS: Steam 币种识别与 CNY 换算 ===")


# 15) 近期尖峰回落:FURIA 式 6 天急涨高成交量 → 剔除尖峰日成交,给出回落基准
spike_now = datetime(2026, 12, 24, 8, 0)
spike_entries = []
start_d = spike_now - timedelta(days=120)
for i in range(121):
    d = start_d + timedelta(days=i)
    age = (spike_now.date() - d.date()).days
    if 7 <= age <= 12:            # 6 天尖峰:130 元 × 30 笔/天
        spike_entries.append((d, 130.0, 30.0))
    elif age < 7:                 # 回落后:103 元 × 10 笔/天
        spike_entries.append((d, 103.0, 10.0))
    else:                         # 急涨前平台:100 元 × 10 笔/天
        spike_entries.append((d, 100.0, 10.0))
CFG_SP = dict(CFG, steam_price_max_lookback_days=14, steam_min_price_trades=20,
              steam_price_lag_adjust=False, steam_outlier_pct=0.5,
              steam_spike_recent_days=14, steam_spike_base_days=30,
              steam_spike_pct=0.15, steam_spike_min_days=2,
              steam_spike_exclude=True)
ms = abt.steam_metrics_from_entries(spike_entries, CFG_SP, now=spike_now)
assert ms["eligible"], ms
assert ms["spike"] is True, ms
assert len(ms["spike_days"]) == 6, ms["spike_days"]
assert abs(ms["spike_baseline"] - 100.0) < 0.01, ms
assert abs(ms["spike_base"] - 120.0) < 0.01, ms
# 剔除尖峰日后当前价 = 回落后正常成交均价(略含急涨前 100 元平台),而不是被尖峰拉高的 ~111
assert 101.0 < ms["steam_price_now"] < 103.5, ms
assert 80 <= ms["trades_used"] <= 100, ms
assert ms["spike_excluded_trades"] == 180, ms
assert abs(ms["steam_pred7"] - ms["steam_price_now"]) < 0.01, ms
# 关闭剔除时,尖峰成交会明显抬高均价
ms_keep = abt.steam_metrics_from_entries(spike_entries, dict(CFG_SP, steam_spike_exclude=False),
                                         now=spike_now)
assert ms_keep["steam_price_now"] > ms["steam_price_now"] + 3.0, ms_keep
# 尖峰仍在持续(最新成交日仍在阈值上方)→ 不按回落尖峰处理
ongoing = list(spike_entries)
for i, (d, p, v) in enumerate(ongoing):
    if (spike_now - d).days <= 6:
        ongoing[i] = (d, 130.0, 30.0)
mo = abt.steam_metrics_from_entries(ongoing, CFG_SP, now=spike_now)
assert mo["spike"] is False, mo
# 注入 steam_price_metrics:trend.spike / spike_base 被尖峰检测覆写
orig_entries = abt._steam_pricehistory_entries
abt._steam_pricehistory_entries = lambda *a, **k: spike_entries
try:
    mm_sp = abt.steam_price_metrics("fake", "SpikeItem", cfg=CFG_SP, now=spike_now)
    assert mm_sp["spike"] is True and mm_sp["trend"]["spike"] is True, mm_sp
    assert abs(mm_sp["trend"]["spike_base"] - 120.0) < 0.01, mm_sp["trend"]
finally:
    abt._steam_pricehistory_entries = orig_entries
print("=== PASS: 近期尖峰回落剔除与回落基准 ===")


# 16) smis 来源候选(csqaq_id=None)进入筛选带 → 先算比值再补 goodId 查实时买一
# 回归:此前 need_good 在 enrich 之前读 ratio_ask 永远为 None,导致实时买一查不到、误用快照
items_smis = [
    {"name": "SmisTie", "fresh_ask": 33.0, "fresh_ratio": 0.7, "venue": "UUYP",
     "csqaq_id": None, "yyyp_buy": 33.0, "ask_levels": [33.0], "qty": 1,
     "turnover": 30, "bid_ask": 0.9, "spike": False, "trend": {}},
]
good_calls, bid_calls2 = [], []


def fake_metrics2(cookie, name, cfg=None, role=None, now=None):
    return {"steam_price_now": 50.0, "steam_pred7": 48.0,
            "steam_weekly_decay": 0.04, "decay_weeks_used": 10, "trades_used": 100,
            "listed_weeks": 20.0, "eligible": True, "reason": "", "deal7": 49.0}


def fake_good_ids(cfg, names):
    good_calls.extend(names)
    return {"SmisTie": 999}


def fake_bid2(cfg, gid):
    bid_calls2.append(gid)
    return 31.3  # 与目标价 31.3 持平 → 只能当买二


orig_metrics, orig_good, orig_bid = (abt.steam_price_metrics, abt.csqaq_good_ids,
                                      abt.yyyp_bid_now)
orig_sleep2 = abt.time.sleep
abt.steam_price_metrics = fake_metrics2
abt.csqaq_good_ids = fake_good_ids
abt.yyyp_bid_now = fake_bid2
abt.time.sleep = lambda s: None
try:
    abt.apply_steam_pricing(CFG2, items_smis, "fake-cookie", log_fn=lambda s: None)
finally:
    abt.steam_price_metrics, abt.csqaq_good_ids, abt.yyyp_bid_now = orig_metrics, orig_good, orig_bid
    abt.time.sleep = orig_sleep2
it = items_smis[0]
assert good_calls == ["SmisTie"], good_calls
assert it["csqaq_id"] == 999 and bid_calls2 == [999], (it["csqaq_id"], bid_calls2)
assert it["bid_price"] == 31.3 and it["bid_source"] == "realtime", it
assert it["bid_target_price"] == 31.3, it
d_smis = idec.decide_candidate(it, CFG2, ctx0)
assert d_smis["action"] == "REJECT" and "bid_tie_target" in d_smis["reason_codes"], d_smis
print("=== PASS: smis 来源候选 goodId 补查/实时买一/同价买二拦截 ===")


# 17) 有 template_id 的 UUYP 候选:挂单前用真实求购订单簿取买一(不走 csqaq goodId)
items_book = [
    {"name": "BookTie", "fresh_ask": 33.0, "fresh_ratio": 0.7, "venue": "UUYP",
     "template_id": "888", "csqaq_id": None, "yyyp_buy": 33.0, "ask_levels": [33.0],
     "qty": 1, "turnover": 30, "bid_ask": 0.9, "spike": False, "trend": {}},
]
calls_book = []
def fake_book_bid(cfg, tid):
    calls_book.append(tid)
    return 31.3
orig_book_bid = abt.uuyp_order_book_best_bid
orig_metrics2, orig_good2, orig_bid2 = (abt.steam_price_metrics, abt.csqaq_good_ids,
                                         abt.yyyp_bid_now)
orig_sleep3 = abt.time.sleep
abt.steam_price_metrics = fake_metrics2
abt.csqaq_good_ids = lambda cfg, names: (_ for _ in ()).throw(AssertionError("不应查 goodId"))
abt.yyyp_bid_now = lambda cfg, gid: (_ for _ in ()).throw(AssertionError("不应查 csqaq"))
abt.uuyp_order_book_best_bid = fake_book_bid
abt.time.sleep = lambda s: None
try:
    abt.apply_steam_pricing(CFG2, items_book, "fake-cookie", log_fn=lambda s: None)
finally:
    abt.uuyp_order_book_best_bid = orig_book_bid
    abt.steam_price_metrics, abt.csqaq_good_ids, abt.yyyp_bid_now = (orig_metrics2, orig_good2, orig_bid2)
    abt.time.sleep = orig_sleep3
itb = items_book[0]
assert calls_book == ["888"], calls_book
assert itb["bid_price"] == 31.3 and itb["bid_source"] == "realtime", itb
assert idec.decide_candidate(itb, CFG2, ctx0)["reason_codes"][0] == "bid_tie_target"
print("=== PASS: UUYP 真实求购订单簿买一/同价拦截 ===")
