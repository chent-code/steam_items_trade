"""价格观测层单测:零网络、临时 DB,验证落库/节流/查询"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import price_obs as po

TMP = tempfile.TemporaryDirectory()
DB = os.path.join(TMP.name, "obs.db")
cfg = {"obs_db": DB, "obs_enable": True, "obs_interval_min": 60,
       "net_multiplier": 0.8696, "csqaq_token": "x",
       "smis_discovery_enable": False}


def raw_row(name="AK-47 | Redline", yyyp=27.0, buff=28.0, steam=50.0, steam_bid=45.0):
    return {
        "market_hash_name": name, "name": "红线", "id": 123, "yyyp_id": 456, "buff_id": 789,
        "yyyp_sell_price": yyyp, "yyyp_sell_num": 5,
        "yyyp_buy_price": 24.0, "yyyp_buy_num": 10,
        "buff_sell_price": buff, "buff_sell_num": 3,
        "buff_buy_price": 25.0, "buff_buy_num": 4,
        "steam_sell_price": steam, "steam_sell_num": 20,
        "steam_buy_price": steam_bid, "steam_buy_num": 15,
        "turnover_number": 30, "max_price": 1.6,
    }


# 1) 原始快照写入 + 比值计算
con = po.connect(cfg=cfg)
rows = [raw_row(), raw_row("M4A1-S | Printstream", 80.0, 82.0, 140.0, 130.0)]
n = po.record_scan_rows(cfg, rows, now_ts=1_000_000, con=con)
assert n == 2
r = con.execute("select * from market_snaps where name=?", ("AK-47 | Redline",)).fetchone()
assert abs(r["ratio_yyyp"] - round(27.0 / (50.0 * 0.8696), 4)) < 1e-6
assert abs(r["ratio_bid_yyyp"] - round(27.0 / (45.0 * 0.8696), 4)) < 1e-6
assert abs(r["ratio_buff"] - round(28.0 / (50.0 * 0.8696), 4)) < 1e-6
assert r["turnover"] == 30 and r["yyyp_ask_num"] == 5

# 2) 节流:间隔内第二次不写;超过间隔再写
assert po.record_scan_rows(cfg, rows, now_ts=1_000_000 + 600, con=con) == 0
assert po.record_scan_rows(cfg, rows, now_ts=1_000_000 + 3700, con=con) == 2
assert con.execute("select count(*) from market_snaps").fetchone()[0] == 4
# force 忽略节流
assert po.record_scan_rows(cfg, rows, now_ts=1_000_000 + 3701, con=con, force=True) == 2

# 3) 候选信号观测
cand = {"name": "AK-47 | Redline", "venue": "UUYP", "fresh_ask": 27.0,
        "fresh_ratio": 0.621, "ratio_signal": 0.68, "ratio_ask": 0.647,
        "ratio_bid": 0.719, "exit_expected": 48.0, "deal7": 48.0,
        "steam_price_now": 50.0, "steam_pred7": 48.0, "steam_weekly_decay": 0.04,
        "listed_weeks": 20.0, "bid_price": 30.0, "bid_source": "realtime",
        "bid_target_price": 31.3, "qty": 3, "turnover": 30, "bid_ask": 0.9,
        "trend": {"weekly_decay": 0.5, "spike_rise": 4, "spike_base": None},
        "snap": False}
n_obs = po.record_signals(cfg, [cand], now_ts=2_000_000, con=con)
assert n_obs > 0
obs = po.observations_for(cfg, "AK-47 | Redline", days=30, con=con, now_ts=2_000_000)
kinds = {o["kind"]: o["value"] for o in obs}
assert kinds["deal7"] == 48.0 and kinds["weekly_decay"] == 0.5
assert kinds["fresh_ask"] == 27.0 and kinds["ratio_bid"] == 0.719
assert kinds["steam_pred7"] == 48.0 and kinds["bid_price"] == 30.0
assert next(o for o in obs if o["kind"] == "fresh_ask")["meta"] == "UUYP"
assert next(o for o in obs if o["kind"] == "bid_price")["meta"] == "realtime"

# 4) 持仓快照:同名多件聚合 + 节流
hrows = [
    {"name": "AK-47 | Redline", "cn": "红线", "yyyp": 27.0, "steam": 50.0,
     "ratio": 0.621, "yyyp_bid": 24.0, "steam_ref": 50.0},
    {"name": "AK-47 | Redline", "cn": "红线", "yyyp": 26.0, "steam": 50.0,
     "ratio": 0.60, "yyyp_bid": 25.0, "steam_ref": 50.0},
]
assert po.record_holdings(cfg, hrows, now_ts=3_000_000, con=con) == 1
h = con.execute("select * from holdings_snaps").fetchone()
assert h["qty"] == 2 and h["yyyp"] == 26.0 and h["yyyp_bid"] == 25.0
assert po.record_holdings(cfg, hrows, now_ts=3_000_600, con=con) == 0
assert po.record_holdings(cfg, hrows, now_ts=3_003_700, con=con) == 1

# 5) 查询与统计
hist = po.item_history(cfg, "AK-47 | Redline", days=365, con=con, now_ts=1_100_000)
assert len(hist) >= 1 and hist[0]["name"] == "AK-47 | Redline"
st = po.stats(con=con)
assert st["market_snaps"] >= 4 and st["market_items"] == 2
assert st["holdings_snaps"] == 2 and st["observations"] == n_obs

# 6) maybe_auto:到期才抓取,抓取用注入函数(不触网)
calls = {"n": 0}


def fake_fetch(cfg_, pages=None, log_fn=None):
    calls["n"] += 1
    return [raw_row()]


orig_fetch = po.fetch_exchange_rows
po.fetch_exchange_rows = fake_fetch
try:
    # 最近一次 last_scan_ts 是 1_003_701, now=1_003_800 未到 60 分钟
    assert po.maybe_auto(cfg, now_ts=1_003_800, con=con) == 0
    # 超过间隔 → 拉取并写入
    n_auto = po.maybe_auto(cfg, now_ts=1_003_701 + 3601, con=con)
    assert n_auto == 1 and calls["n"] == 1
    # 刚写完,再次调用跳过
    assert po.maybe_auto(cfg, now_ts=1_003_701 + 3602, con=con) == 0 and calls["n"] == 1
finally:
    po.fetch_exchange_rows = orig_fetch

con.close()

# 7) 买侧扫描 collect 回调:原始行透传给观测层(不触网)
import auto_buy_test as abt
orig_bind, orig_post = abt.csqaq_bind, abt.csqaq_post
seen = []
abt.csqaq_bind = lambda cfg_, force=False: None
abt.csqaq_post = lambda cfg_, path, payload: {"code": 200, "data": [raw_row()]}
try:
    cands, scanned = abt.scan_candidates(cfg, 1, collect=seen.extend)
finally:
    abt.csqaq_bind, abt.csqaq_post = orig_bind, orig_post
assert scanned == 1 and len(seen) == 1
assert len(cands) == 1 and cands[0]["name"] == "AK-47 | Redline"
TMP.cleanup()
print("=== PASS: 价格观测 落库/节流/信号/持仓/查询/扫描回调 ===")
