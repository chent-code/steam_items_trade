"""投资决策层单测:零网络、临时 DB,验证新口径护栏/求购路径/成交分析/前瞻复盘"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import price_obs as po
import invest_decision as idec

TMP = tempfile.TemporaryDirectory()
DB = os.path.join(TMP.name, "obs.db")
cfg = {"obs_db": DB, "obs_enable": True, "obs_interval_min": 60,
       "net_multiplier": 0.8696,
       "min_price": 10, "buy_max_item_price": 100, "buy_base_price": 50,
       "buy_target_ratio": 0.75, "buy_ratio_step_per_10": 0.01,
       "buy_ask_tolerance": 0.10, "bid_order_qty": 1,
       "steam_min_listed_weeks": 10, "steam_trades_window": 100,
       "steam_decay_weeks": 10, "steam_launch_exclude_weeks": 2,
       "signal_filter_max": 0.75, "min_turnover": 10, "min_bid_ask": 0.85,
       "buy_max_per_item": 3, "max_pos_value": 50, "daily_budget": 1000,
       "cooldown_days": 7, "spike_guard": "reprice",
       "circuit_break_losses": 5, "circuit_break_drawdown": 0.15}
T0 = 1_700_000_000
NET = 0.8696
PRED = 48.0          # 预测一周后 Steam 退出价
EXIT_NET = PRED * NET  # 41.7408
TARGET_PRICE = 0.75 * EXIT_NET  # 31.3056


def cand(**kw):
    c = {"name": "AK-47 | Redline", "cn_name": "红线", "fresh_ask": 27.0,
         "fresh_ratio": 0.621, "steam_sell": 50.0,
         "steam_price_now": 50.0, "steam_pred7": PRED,
         "steam_weekly_decay": 0.04, "listed_weeks": 20,
         "deal7": 48.0, "qty": 3, "venue": "UUYP",
         "turnover": 30, "bid_ask": 0.9, "spike": False,
         "ask_levels": [27.0, 27.5, 28.0],
         "trend": {"weekly_decay": 0.5, "spike_rise": 0}}
    c.update(kw)
    return c


def ctx(**kw):
    c = {"now_ts": T0, "positions": {}, "last_buys": {}, "daily_spent": 0.0,
         "circuit": {"active": False}}
    c.update(kw)
    return c


# 1) enrich + 规则引擎:卖一比值 ≤0.75 → 直接买
c_direct = cand()  # 27 / 41.7408 = 0.6468
idec.enrich_candidate(c_direct, cfg)
assert c_direct["exit_expected"] == 48.0
assert abs(c_direct["ratio_ask"] - 27.0 / EXIT_NET) < 1e-3
assert c_direct["bid_target_price"] == 31.3
d = idec.decide_candidate(c_direct, cfg, ctx())
assert d["action"] == "BUY" and d["route"] == "ask", d
# 单价 27 元在 ≤50 元档:同品种投入上限 50 元 → 50//27=1 件(订单簿有 3 档也只能买 1 件)
assert d["qty"] == 1 and "position_cap" in d["reason_codes"], d
assert abs(d["expected_profit"] - round((EXIT_NET - 27.0) * 1, 2)) < 1e-6
assert "ask_within_target" in d["reason_codes"]

# 1b) 单价 15 元:同品种上限 50 元可买 3 件(同时受数量上限 3 约束)
c15 = cand(fresh_ask=15.0, fresh_ratio=0.36, ask_levels=[15.0, 15.5, 16.0], qty=3)
d15 = idec.decide_candidate(c15, cfg, ctx())
assert d15["action"] == "BUY" and d15["qty"] == 3, d15

# 1c) 分档目标折扣:50 基准 0.75;每多 10 元 -0.01;100 元 0.70,筛选线 0.80
assert abs(idec.target_ratio_for_price(50, cfg) - 0.75) < 1e-9
assert abs(idec.target_ratio_for_price(60, cfg) - 0.74) < 1e-9
assert abs(idec.target_ratio_for_price(70, cfg) - 0.73) < 1e-9
assert abs(idec.target_ratio_for_price(100, cfg) - 0.70) < 1e-9
assert abs(idec.ask_screen_max(50, cfg) - 0.85) < 1e-9
assert abs(idec.ask_screen_max(100, cfg) - 0.80) < 1e-9

# 1d) 100 元物品:卖一比值 0.7187(目标 0.70~筛选 0.80),买一比值 0.6469≤0.70 → 挂 0.70 折扣求购
c100 = cand(fresh_ask=100.0, steam_pred7=160.0, fresh_ratio=0.9,
            bid_price=90.0, bid_source="realtime", qty=1,
            ask_levels=[100.0, 101.0])
d100 = idec.decide_candidate(c100, cfg, ctx())
assert d100["action"] == "BID" and d100["qty"] == 1, d100
exp_order_100 = 0.70 * 160.0 * NET  # 97.3952 → 0.1 步长向下取 97.3
assert abs(d100["order_price"] - 97.3) < 1e-6, d100
assert abs(d100["ratio_ask"] - 100.0 / (160.0 * NET)) < 1e-4
# 100 元档卖一比值 0.75(>0.70 且 ≤0.80),买一 0.75 也 >0.70 → 不能成为买一
c100_bh = cand(fresh_ask=100.0, steam_pred7=153.33, fresh_ratio=0.9,
               bid_price=100.0, qty=1, ask_levels=[100.0])
assert "bid_above_target" in idec.decide_candidate(c100_bh, cfg, ctx())["reason_codes"]
# 100 元档卖一比值 >0.80 → 超出筛选线
c100_over = cand(fresh_ask=100.0, steam_pred7=140.0, fresh_ratio=0.9,
                 bid_price=80.0, qty=1, ask_levels=[100.0])
assert "ask_ratio_over_screen" in idec.decide_candidate(c100_over, cfg, ctx())["reason_codes"]

# 1e) 单件价格上下限:>100 元 / <10 元 直接拦截;50~100 元单件限购 1 件
assert "price_above_max" in idec.decide_candidate(
    cand(fresh_ask=101.0, steam_pred7=200.0), cfg, ctx())["reason_codes"]
assert "price_below_min" in idec.decide_candidate(
    cand(fresh_ask=9.5), cfg, ctx())["reason_codes"]
c60 = cand(fresh_ask=60.0, steam_pred7=110.0, fresh_ratio=0.7,
           ask_levels=[60.0, 61.0, 62.0], qty=3)
d60 = idec.decide_candidate(c60, cfg, ctx())
assert d60["action"] == "BUY" and d60["qty"] == 1, d60
assert "price_tier_qty_cap" in d60["reason_codes"]

# 2) 卖一在 0.75~0.85 筛选带,买一比值 ≤0.75 → 挂求购买一
#    ask=33 → ratio 0.7906; bid=30 → ratio 0.7187 ≤0.75
c_bid = cand(fresh_ask=33.0, bid_price=30.0, bid_source="realtime", qty=1,
             ask_levels=[33.0, 34.0])
idec.enrich_candidate(c_bid, cfg)
assert 0.75 < c_bid["ratio_ask"] <= 0.85
d_bid = idec.decide_candidate(c_bid, cfg, ctx())
assert d_bid["action"] == "BID" and d_bid["route"] == "bid", d_bid
assert d_bid["qty"] == 1 and d_bid["order_price"] == 31.3
assert "bid_eligible" in d_bid["reason_codes"]
assert abs(d_bid["expected_profit"] - round(EXIT_NET - 31.3, 2)) < 1e-6
assert abs(d_bid["ratio_bid"] - 30.0 / EXIT_NET) < 1e-3
# 2b) 买一已等于目标价(31.3):同价新单按时间优先排在队尾成为买二 → 拦截
c_bid_tie = cand(fresh_ask=33.0, bid_price=31.3, bid_source="realtime")
d_tie = idec.decide_candidate(c_bid_tie, cfg, ctx())
assert d_tie["action"] == "REJECT" and "bid_tie_target" in d_tie["reason_codes"], d_tie
# 买一 31.2 < 目标价 31.3 → 挂 31.3 可成为买一
c_bid_beat = cand(fresh_ask=33.0, bid_price=31.2, bid_source="realtime")
assert idec.decide_candidate(c_bid_beat, cfg, ctx())["action"] == "BID"

# 3) 筛选带内但买一已高于 0.75 → 挂 0.75 无法成为买一 → 拦截
c_bid_high = cand(fresh_ask=33.0, bid_price=32.0)
d_bh = idec.decide_candidate(c_bid_high, cfg, ctx())
assert d_bh["action"] == "REJECT" and "bid_above_target" in d_bh["reason_codes"]

# 4) 筛选带内但缺买一数据 → WATCH
c_bid_missing = cand(fresh_ask=33.0, bid_price=None)
d_bm = idec.decide_candidate(c_bid_missing, cfg, ctx())
assert d_bm["action"] == "WATCH" and "bid_missing" in d_bm["reason_codes"]

# 5) 卖一比值超过 0.85 筛选线 → 拦截
d_over = idec.decide_candidate(cand(fresh_ask=36.0), cfg, ctx())  # 36/41.74=0.862
assert d_over["action"] == "REJECT" and "ask_ratio_over_screen" in d_over["reason_codes"]

# 6) 上市不满 10 周 → 拦截;缺 Steam 预测价 → 拦截
d_new = idec.decide_candidate(cand(listed_weeks=8.0), cfg, ctx())
assert d_new["action"] == "REJECT" and "new_listing" in d_new["reason_codes"]
d_nomet = idec.decide_candidate(cand(steam_pred7=None), cfg, ctx())
assert d_nomet["action"] == "REJECT" and "steam_metrics_missing" in d_nomet["reason_codes"]

# 7) 其他护栏:流动性 / 冷却 / 熔断 / 尖峰 / 仓位 / 预算
assert "low_turnover" in idec.decide_candidate(cand(turnover=5), cfg, ctx())["reason_codes"]
assert "low_bid_ask" in idec.decide_candidate(cand(bid_ask=0.6), cfg, ctx())["reason_codes"]
cd = idec.decide_candidate(cand(), cfg, ctx(last_buys={"AK-47 | Redline": T0 - 2 * 86400}))
assert cd["action"] == "REJECT" and "cooldown" in cd["reason_codes"]
cb = idec.decide_candidate(cand(), cfg, ctx(circuit={"active": True, "until": T0 + 86400,
                                                     "reason": "连续5笔亏损"}))
assert cb["action"] == "REJECT" and "circuit_breaker" in cb["reason_codes"]

# 尖峰:无 spike_base 时仍按 pred;仓位上限减半(50→25),15 元从最多 3 件降为 1 件
sp = idec.decide_candidate(cand(spike=True, fresh_ask=15.0, qty=3,
                                ask_levels=[15.0, 15.5, 16.0]), cfg, ctx())
assert sp["action"] == "BUY" and sp["qty"] == 1 and "spike_halved" in sp["reason_codes"]
# 尖峰 + 回落基准则出口价取更保守者:pred=48, spike_base=40 → exit=40
c_sp_base = cand(spike=True, steam_pred7=PRED, ask_levels=[27.0],
                 trend={"weekly_decay": 0.5, "spike_rise": 20, "spike_base": 40.0})
idec.enrich_candidate(c_sp_base, cfg)
assert c_sp_base["exit_expected"] == 40.0
assert abs(c_sp_base["ratio_ask"] - 27.0 / (40.0 * NET)) < 1e-3
# 尖峰且单价 60、pred=100 → 减半后上限 50 买不起 → 拦截
sp0 = idec.decide_candidate(cand(spike=True, fresh_ask=60.0, steam_pred7=100.0,
                                 qty=2, ask_levels=[60.0]), cfg, ctx())
assert sp0["action"] == "REJECT" and "no_size" in sp0["reason_codes"]
# spike_guard=filter 直接剔除
cfg_f = dict(cfg, spike_guard="filter")
assert "spike_filtered" in idec.decide_candidate(cand(spike=True), cfg_f, ctx())["reason_codes"]

# 单品仓位上限 / 日预算
pos_cap = idec.decide_candidate(cand(qty=3), dict(cfg, max_pos_value=30), ctx())
assert pos_cap["action"] == "BUY" and pos_cap["qty"] == 1 and "position_cap" in pos_cap["reason_codes"]
budget = idec.decide_candidate(cand(), cfg, ctx(daily_spent=980.0))
assert budget["action"] == "REJECT" and "daily_budget_exhausted" in budget["reason_codes"]
budget_cap = idec.decide_candidate(cand(), cfg, ctx(daily_spent=975.0))
assert budget_cap["action"] == "REJECT"  # 余 25 元买不起 27 元

# 2) 成交分析 / 持仓 / 每日花费 / 熔断
con = po.connect(cfg=cfg)
idec.mark_trade(cfg, "Item X", "BUY", 10.0, 2, now_ts=T0, con=con)
idec.mark_trade(cfg, "Item X", "BUY", 14.0, 2, now_ts=T0 + 60, con=con)
idec.mark_trade(cfg, "Item X", "SELL", 15.0, 3, now_ts=T0 + 120, con=con, fee=0.01)
trades = idec.load_trades(con)
a = idec.analyze_trades(trades)
assert a["positions"]["Item X"]["qty"] == 1
assert abs(a["positions"]["Item X"]["avg_cost"] - 12.0) < 1e-6
rz = a["realized"][0]
assert abs(rz["pnl"] - (15.0 * 0.99 * 3 - 12.0 * 3)) < 1e-6
assert a["last_buys"]["Item X"] == T0 + 60

ctx_day = idec.build_context(cfg, con, now_ts=T0 + 200)
assert abs(ctx_day["daily_spent"] - 48.0) < 1e-6
ctx_next = idec.build_context(cfg, con, now_ts=T0 + 86400)
assert ctx_next["daily_spent"] == 0.0

losses = [{"ts_epoch": T0 + i * 60, "ret": -0.05} for i in range(5)]
cs = idec.circuit_state(losses, cfg, T0 + 5 * 60 + 86400)
assert cs["active"] and "连续5笔亏损" in cs["reason"]
assert not idec.circuit_state(losses, cfg, T0 + 5 * 60 + 8 * 86400)["active"]
dd = [{"ts_epoch": T0 + i * 60, "ret": -0.20, "cost": 100.0, "pnl": -20.0} for i in range(3)]
cs2 = idec.circuit_state(dd, dict(cfg, circuit_break_losses=99), T0 + 3600)
assert cs2["active"] and "周回撤" in cs2["reason"]
con.close()

# 3) 决策落库 + 前瞻结果 + 匹配基准 + 复盘
con = po.connect(cfg=cfg)
c1 = cand()
c2 = cand(name="M4A1-S | Printstream", cn_name="印花集", fresh_ask=80.0,
          steam_price_now=180.0, steam_pred7=160.0,
          ratio_signal=0.66, fresh_ratio=0.66, deal7=135.0,
          steam_sell=140.0, qty=1, ask_levels=[80.0])
c3 = cand(name="BID-Item", cn_name="求购样", fresh_ask=33.0, bid_price=30.0,
          bid_source="realtime", qty=1, ask_levels=[33.0])
idec.process_candidates(cfg, [c1, c2, c3], con=con, now_ts=T0, log_fn=lambda s: None)
assert c1["decision"]["action"] == "BUY" and c2["decision"]["action"] == "BUY"
assert c3["decision"]["action"] == "BID"
assert con.execute("select count(*) from decisions").fetchone()[0] == 3
assert con.execute("select count(*) from forward_outcomes where status='pending'").fetchone()[0] == 3
row = con.execute("select * from decisions where name=?", ("AK-47 | Redline",)).fetchone()
assert row["action"] == "BUY" and row["qty"] == 1 and row["route"] == "ask"
assert row["steam_pred7"] == PRED and row["listed_weeks"] == 20
assert "ask_within_target" in row["reason_codes"]
assert row["raw_json"]
row_bid = con.execute("select * from decisions where name=?", ("BID-Item",)).fetchone()
assert row_bid["action"] == "BID" and row_bid["route"] == "bid"
assert abs(row_bid["order_price"] - 31.3) < 1e-6
assert abs(row_bid["ratio_bid"] - 30.0 / EXIT_NET) < 1e-3
fob = con.execute(
    "select f.* from forward_outcomes f join decisions d on d.id=f.decision_id"
    " where d.name=?", ("BID-Item",)).fetchone()
assert abs(fob["entry_ask"] - 31.3) < 1e-6

# 构造 T0 与 T0+7 的观测快照:目标 AK 涨到 31,其余 30 个品种统一 +5%
rows0 = [{"market_hash_name": "AK-47 | Redline", "name": "红线", "id": 1,
          "yyyp_sell_price": 27.0, "buff_sell_price": 28.0,
          "steam_sell_price": 50.0, "steam_buy_price": 45.0,
          "yyyp_buy_price": 24.0, "turnover_number": 30}]
rows7 = [{"market_hash_name": "AK-47 | Redline", "name": "红线", "id": 1,
          "yyyp_sell_price": 31.0, "buff_sell_price": 32.0,
          "steam_sell_price": 52.0, "steam_buy_price": 48.0,
          "yyyp_buy_price": 28.0, "turnover_number": 35}]
for i in range(30):
    ent = 10.0 + i
    nm = f"Filler {i:02d}"
    rows0.append({"market_hash_name": nm, "name": nm, "id": 100 + i,
                  "yyyp_sell_price": ent, "steam_sell_price": ent * 2,
                  "steam_buy_price": ent * 1.8, "turnover_number": 20})
    rows7.append({"market_hash_name": nm, "name": nm, "id": 100 + i,
                  "yyyp_sell_price": round(ent * 1.05, 4),
                  "steam_sell_price": ent * 2.1,
                  "steam_buy_price": ent * 1.8, "turnover_number": 20})
po.record_exchange_rows(cfg, rows0, ts_epoch=T0, con=con)
T7 = T0 + 7 * 86400
po.record_exchange_rows(cfg, rows7, ts_epoch=T7, con=con)

res0 = idec.update_forward_outcomes(cfg, con=con, now_ts=T7 - 3600)
assert res0 == {"done": 0, "no_data": 0}

res = idec.update_forward_outcomes(cfg, con=con, now_ts=T7 + 3600)
assert res["done"] >= 1, res
fo = con.execute(
    "select f.* from forward_outcomes f join decisions d on d.id=f.decision_id"
    " where d.name=?", ("AK-47 | Redline",)).fetchone()
assert fo["status"] == "done" and fo["exit_ask"] == 31.0
exp_ask_ret = (31.0 / 27.0 - 1) * 0.99
assert abs(fo["ask_ret"] - exp_ask_ret) < 1e-5, (fo["ask_ret"], exp_ask_ret)
exp_bench = (1.05 - 1) * 0.99
assert abs(fo["benchmark_ret"] - exp_bench) < 1e-4, fo["benchmark_ret"]
assert abs(fo["excess_ret"] - (exp_ask_ret - exp_bench)) < 1e-4
assert fo["ratio_t0"] is not None and fo["ratio_t7"] is not None
exp_r0 = 27.0 / (0.9 * 50.0 * 0.8696)
exp_r7 = 31.0 / (48.0 * 0.8696)
assert abs(fo["ratio_t0"] - exp_r0) < 1e-4
assert abs(fo["ratio_t7"] - exp_r7) < 1e-4

res_nd = idec.update_forward_outcomes(cfg, con=con, now_ts=T7 + 4 * 86400)
assert res_nd["no_data"] >= 1
st2 = con.execute(
    "select f.status from forward_outcomes f join decisions d on d.id=f.decision_id"
    " where d.name=?", ("M4A1-S | Printstream",)).fetchone()
assert st2["status"] == "no_data"

rev = idec.review(cfg, days=60, con=con, now_ts=T7 + 4 * 86400)
assert "投资决策复盘" in rev["text"]
assert rev["summary"]["decisions"] >= 3
assert rev["summary"]["by_action"]["BUY"]["done"] >= 1
assert rev["summary"]["by_action"]["BUY"]["win_rate"] == 1.0
print(rev["text"])

con.close()
TMP.cleanup()
print("=== PASS: 投资决策 新口径/求购路径/护栏/前瞻复盘 ===")
