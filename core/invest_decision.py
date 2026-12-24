#!/usr/bin/env python3
"""投资决策层:规则引擎(护栏) + 决策日志(证据链) + T+7 前瞻结果复盘。

职责:
  - 对买侧候选给出 BUY(直接买卖一) / BID(挂0.75求购) / WATCH / REJECT 决策与证据
  - 护栏(先验锁定,见 docs/research/0.65-0.70档资源准备评估):
      比值带 / 流动性 / 尖峰减半 / 同品种冷却 / 单品仓位 / 日预算 / 熔断
  - 所有候选(放行与未放行)写入 decisions 表,便于事后对比复盘
  - 记录人工成交(trades 表:mark-buy / mark-sell),用于持仓、冷却、预算与熔断判断
  - 前瞻日志:信号后 hold_days(默认 7 天)用价格观测库计算真实 ask 退出收益、
    Steam 退出参考、折扣比值变化,并扣除同价位十分位匹配基准
  - 复盘报告:胜率/均值/超额/未完成样本,提示样本量是否达到"冒烟测试"门槛

数据全部落在 data/price_obs.db(与 price_obs 共用)。

用法:
  python core/invest_decision.py review [--days 90] [--save]
  python core/invest_decision.py outcomes
  python core/invest_decision.py trades
  python core/invest_decision.py mark-buy  "AK-47 | Redline" --price 27.5 --qty 1
  python core/invest_decision.py mark-sell "AK-47 | Redline" --price 31.0 --qty 1
"""
import argparse
import bisect
import json
import math
import os
import statistics
import sys
import time
from datetime import datetime

import price_obs as po
from paths import CONFIG_FILE, REPORT_DIR

NET_DEFAULT = 0.8696
DEFAULTS = {
    "min_price": 10.0,             # 单件最低价(元,减少无效 Steam 请求)
    "buy_max_item_price": 100.0,   # 单件最高价(元,超过不买不挂求购)
    "buy_base_price": 50.0,        # 折扣基准价(元):≤此价用 buy_target_ratio
    "buy_target_ratio": 0.75,      # 基准目标挂刀折扣(含 Steam 15% 费折算后)
    "buy_ratio_step_per_10": 0.01, # 50元以上每多10元,目标比值再降 0.01(100元→0.70)
    "uuyp_buy_price_step": 0.1,    # UUYP求购价最小步长(实测买一均为0.1倍数,向下取整)
    "buy_ask_tolerance": 0.10,     # 卖一筛选线 = 目标比值 + 容忍(基准 0.75+0.10=0.85)
    "bid_order_qty": 1,            # 挂求购单默认件数
    "steam_trades_window": 100,    # Steam 当前价 = 最近 N 笔成交均价
    "steam_decay_weeks": 10,       # 周跌幅 = 最近 N 周平均跌幅
    "steam_min_listed_weeks": 10,  # 上市不满 N 周排除
    "steam_launch_exclude_weeks": 2,  # 计算周跌幅时剔除上市最初 N 周
    "steam_spike_recent_days": 14,    # 近期尖峰检测窗口(天)
    "steam_spike_base_days": 30,      # 尖峰基线窗口(尖峰窗口之前的 N 天)
    "steam_spike_pct": 0.15,          # 日 VWAP ≥ 基线×(1+pct) 视为尖峰日
    "steam_spike_min_days": 2,        # 连续尖峰日 ≥N 天才判定为尖峰
    "steam_spike_exclude": True,      # 尖峰日成交不参与当前 100 笔均价
    "steam_spike_exit_tolerance": 0.20,  # 尖峰退出价上限 = 基线×(1+该值);回测尖峰后中位仍高于基线17~23%
    "band": [0.65, 0.70],
    "signal_filter_max": 0.75,
    "min_turnover": 10,
    "min_bid_ask": 0.85,
    "buy_max_per_item": 3,
    "spike_guard": "reprice",
    "cooldown_days": 7,
    "max_pos_value": 50.0,         # 单价≤50元时同品种投入上限(50~100元只买1件)
    "daily_budget": 1000.0,
    "max_open_orders": 50,
    "max_frozen": 1500.0,
    "circuit_break_losses": 5,
    "circuit_break_drawdown": 0.15,
    "circuit_pause_days": 7,
    "hold_days": 7,
    "outcome_tol_days": 2,
    "sell_fee": 0.01,
    "buff_sell_fee": 0.015,
}


def _cfg(cfg, key):
    v = (cfg or {}).get(key)
    return DEFAULTS.get(key) if v is None else v


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _iso(ts_epoch):
    return datetime.fromtimestamp(ts_epoch).isoformat(timespec="seconds")


def _add(reasons, code, text):
    reasons.append({"code": code, "text": text})


# ---------------------------------------------------------------------------
# 成交分析 / 持仓 / 熔断
# ---------------------------------------------------------------------------

def analyze_trades(trades):
    """按先进先出近似(平均成本法)分析成交:
    → {positions, last_buys, realized}
    realized 每笔卖出: {name, ts_epoch, qty, cost, proceeds, pnl, ret}
    """
    state, last_buys, realized = {}, {}, []
    for t in sorted(trades, key=lambda x: (x["ts_epoch"], x.get("id") or 0)):
        name = t["name"]
        side = (t.get("side") or "").upper()
        price = _num(t.get("price")) or 0.0
        qty = int(t.get("qty") or 0)
        fee = _num(t.get("fee")) or 0.0
        if qty <= 0 or price <= 0:
            continue
        if side == "BUY":
            st = state.setdefault(name, {"qty": 0, "avg_cost": 0.0})
            total = st["avg_cost"] * st["qty"] + price * qty
            st["qty"] += qty
            st["avg_cost"] = total / st["qty"]
            last_buys[name] = int(t["ts_epoch"])
        elif side == "SELL":
            st = state.setdefault(name, {"qty": 0, "avg_cost": 0.0})
            held = st["qty"]
            matched = min(qty, held)
            if matched > 0:
                cost = st["avg_cost"] * matched
                proceeds = price * (1 - fee) * matched
                pnl = proceeds - cost
                ret = pnl / cost if cost > 0 else None
                realized.append({
                    "name": name, "ts_epoch": int(t["ts_epoch"]),
                    "qty": matched, "cost": round(cost, 4),
                    "proceeds": round(proceeds, 4), "pnl": round(pnl, 4),
                    "ret": ret,
                })
                st["qty"] -= matched
                if st["qty"] == 0:
                    st["avg_cost"] = 0.0
            else:
                realized.append({
                    "name": name, "ts_epoch": int(t["ts_epoch"]),
                    "qty": qty, "cost": None, "proceeds": None,
                    "pnl": None, "ret": None,
                })
    positions = {}
    for name, st in state.items():
        if st["qty"] > 0:
            positions[name] = {
                "qty": st["qty"],
                "avg_cost": round(st["avg_cost"], 4),
                "last_buy_ts": last_buys.get(name),
            }
    return {"positions": positions, "last_buys": last_buys, "realized": realized}


def circuit_state(realized, cfg, now_ts):
    """熔断判断(先验规则):
      - 连续 circuit_break_losses 笔亏损 → 自最后一笔亏损起停 circuit_pause_days 天
      - 近 7 天已实现回撤 ≤ -circuit_break_drawdown(至少 3 笔已平仓) → 同样停牌
    """
    pause_days = float(_cfg(cfg, "circuit_pause_days"))
    max_losses = int(_cfg(cfg, "circuit_break_losses"))
    dd = float(_cfg(cfg, "circuit_break_drawdown"))
    known = sorted([r for r in realized if r.get("ret") is not None],
                   key=lambda x: x["ts_epoch"])
    consec, last_loss_ts = 0, None
    for r in known:
        if r["ret"] < 0:
            consec += 1
            last_loss_ts = r["ts_epoch"]
        else:
            consec = 0
    pause_sec = pause_days * 86400
    if consec >= max_losses and last_loss_ts is not None \
            and now_ts - last_loss_ts < pause_sec:
        return {"active": True, "until": last_loss_ts + pause_sec,
                "reason": f"连续{consec}笔亏损", "consecutive_losses": consec}
    window = [r for r in known if 0 <= now_ts - r["ts_epoch"] <= 7 * 86400]
    if len(window) >= 3:
        cost = sum(r["cost"] for r in window if r.get("cost"))
        pnl = sum(r["pnl"] for r in window if r.get("pnl") is not None)
        if cost > 0 and pnl / cost <= -dd:
            last_ts = max(r["ts_epoch"] for r in window)
            if now_ts - last_ts < pause_sec:
                return {"active": True, "until": last_ts + pause_sec,
                        "reason": f"周回撤{pnl / cost * 100:.1f}%",
                        "consecutive_losses": consec}
    return {"active": False, "until": 0, "reason": "", "consecutive_losses": consec}


def load_trades(con):
    rows = con.execute("select * from trades order by ts_epoch, id").fetchall()
    return [dict(r) for r in rows]


def build_context(cfg, con, now_ts=None):
    """形成决策上下文:持仓 / 最后买入时间 / 今日已花费 / 熔断状态"""
    now_ts = int(now_ts if now_ts is not None else time.time())
    trades = load_trades(con)
    a = analyze_trades(trades)
    today = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d")
    daily_spent = 0.0
    for t in trades:
        if (t.get("side") or "").upper() != "BUY":
            continue
        if datetime.fromtimestamp(t["ts_epoch"]).strftime("%Y-%m-%d") == today:
            daily_spent += (_num(t.get("price")) or 0.0) * int(t.get("qty") or 0)
    return {
        "now_ts": now_ts,
        "positions": a["positions"],
        "last_buys": a["last_buys"],
        "daily_spent": round(daily_spent, 2),
        "circuit": circuit_state(a["realized"], cfg, now_ts),
    }


# ---------------------------------------------------------------------------
# 规则引擎
# ---------------------------------------------------------------------------

def _ask_tolerance(cfg):
    """卖一筛选容忍度:优先 buy_ask_tolerance;兼容旧配置 buy_ask_max(差值推容忍)"""
    tol = (cfg or {}).get("buy_ask_tolerance")
    if tol is not None:
        return float(tol)
    legacy = (cfg or {}).get("buy_ask_max")
    if legacy is not None:
        return max(0.0, float(legacy) - float(_cfg(cfg, "buy_target_ratio")))
    return float(DEFAULTS["buy_ask_tolerance"])


def target_ratio_for_price(price, cfg):
    """按单价分档的目标折扣比值:
      ≤buy_base_price(默认50元) → buy_target_ratio(0.75)
      50~100元: 每多10元目标比值降 buy_ratio_step_per_10(默认0.01)
      → 60元 0.74 / 70元 0.73 / 80元 0.72 / 90元 0.71 / 100元 0.70
    """
    base_price = float(_cfg(cfg, "buy_base_price"))
    target = float(_cfg(cfg, "buy_target_ratio"))
    step = float(_cfg(cfg, "buy_ratio_step_per_10"))
    p = _num(price)
    if p is None or p <= base_price:
        return target
    steps = (p - base_price) / 10.0
    return max(0.0, target - steps * step)


def ask_screen_max(price, cfg):
    """卖一筛选上限 = 该价格档目标比值 + 容忍度(基准 0.75+0.10=0.85;100元档 0.70+0.10=0.80)"""
    return target_ratio_for_price(price, cfg) + _ask_tolerance(cfg)


def floor_order_price(price, cfg=None):
    """把求购价向下取到平台合法步长(默认 0.1 元,UUYP/BUFF 买一实测均为 0.1 倍数)"""
    p = _num(price)
    if p is None:
        return None
    step = float(_cfg(cfg or {}, "uuyp_buy_price_step") or 0)
    if step > 0:
        p = math.floor(p / step + 1e-9) * step
    return round(p, 2)


def _effective_exit(c, cfg):
    """预测一周后 Steam 退出价:新口径 steam_pred7;
    若判为尖峰且存在回落基准,取两者更保守者(避免用尖峰价做出口估值)"""
    pred = _num(c.get("steam_pred7"))
    if pred is None or pred <= 0:
        return None
    spike = bool(c.get("spike"))
    sb = _num((c.get("trend") or {}).get("spike_base"))
    if spike and sb and 0 < sb < pred:
        return sb
    return pred


def enrich_candidate(c, cfg):
    """按新 Steam 价格口径计算候选的比值字段(原地修改并返回):
      exit_expected = 预测一周后 Steam 退出价(供比较的口径)
      ratio_ask = 卖一 ÷ (exit_expected × net_multiplier)
      ratio_bid = 求购买一 ÷ (exit_expected × net_multiplier)
      bid_target_price = floor(目标折扣比 × exit_expected × net_multiplier, 2)
    """
    net = float((cfg or {}).get("net_multiplier", NET_DEFAULT))
    exit_price = _effective_exit(c, cfg)
    ask = _num(c.get("fresh_ask"))
    bid = _num(c.get("bid_price"))
    target = target_ratio_for_price(ask, cfg)
    c["target_ratio"] = round(target, 4)
    c["ask_max"] = round(ask_screen_max(ask, cfg), 4)
    c["exit_expected"] = round(exit_price, 2) if exit_price else None
    if exit_price and exit_price > 0:
        c["ratio_ask"] = round(ask / (exit_price * net), 4) if ask else None
        c["ratio_bid"] = round(bid / (exit_price * net), 4) if bid else None
        c["ratio_signal"] = c["ratio_ask"]
        c["bid_target_price"] = floor_order_price(target * exit_price * net, cfg)
    else:
        c["ratio_ask"] = None
        c["ratio_bid"] = None
        c["ratio_signal"] = None
        c["bid_target_price"] = None
    return c


def decide_candidate(c, cfg, ctx):
    """纯函数:候选 → 投资决策 {action, route, qty, max_qty, ratio_ask, ...}

    新购买决策(Steam 出口价 = 预测一周后售价 steam_pred7):
      - 上市不满 steam_min_listed_weeks 周 → REJECT new_listing
      - 卖一比值 = 卖一 ÷ (steam_pred7 × 0.8696)
      - 卖一比值 > buy_ask_max(默认 0.85) → REJECT ask_ratio_over_screen
      - 卖一比值 ≤ buy_target_ratio(默认 0.75) → BUY 直接买卖一(route=ask)
      - 0.75 < 卖一比值 ≤ 0.85 → 查求购买一比值:
          * 买一比值 ≤ 0.75 → BID 挂 0.75 目标折扣求购单即成为买一(route=bid)
          * 买一比值 > 0.75  → REJECT bid_above_target(挂 0.75 无法成为买一)
          * 缺买一数据      → WATCH bid_missing
    其余护栏沿用:熔断 / 流动性 / 同品种冷却 / 尖峰过滤或减半 /
    单品仓位上限 / 冻结余额上限 / 日预算 / 负预期毛利。
    """
    now_ts = int(ctx.get("now_ts") or time.time())
    net = float(cfg.get("net_multiplier", NET_DEFAULT))
    reasons = []
    ask = _num(c.get("fresh_ask"))
    steam_sell = _num(c.get("steam_sell"))
    venue = (c.get("venue") or "UUYP").upper()
    target_ratio = target_ratio_for_price(ask, cfg)
    ask_max = ask_screen_max(ask, cfg)
    min_listed = float(_cfg(cfg, "steam_min_listed_weeks"))
    min_item_price = float(_cfg(cfg, "min_price"))
    max_item_price = float(_cfg(cfg, "buy_max_item_price"))
    steam_now = _num(c.get("steam_price_now"))
    pred_raw = _num(c.get("steam_pred7"))
    listed_weeks = _num(c.get("listed_weeks"))
    exit_price = _effective_exit(c, cfg)
    ask_ratio = (ask / (exit_price * net)) if ask and exit_price else None
    bid_price = _num(c.get("bid_price"))
    bid_ratio = (bid_price / (exit_price * net)) if bid_price and exit_price else None
    target_price = (floor_order_price(target_ratio * exit_price * net, cfg)
                    if exit_price else None)
    rf = _num(c.get("fresh_ratio"))

    def _r4(v):
        return round(v, 4) if v is not None else None

    def result(action, qty=0, max_qty=0, expected_profit=None,
               route=None, order_price=None):
        return {
            "action": action, "route": route,
            "qty": int(qty), "max_qty": int(max_qty),
            "ratio": _r4(ask_ratio), "ratio_ask": _r4(ask_ratio),
            "ratio_bid": _r4(bid_ratio), "ratio_fresh": rf,
            "ratio_signal": _r4(ask_ratio),
            "target_ratio": target_ratio, "ask_max": ask_max,
            "bid_price": bid_price, "bid_source": c.get("bid_source"),
            "order_price": order_price, "bid_target_price": target_price,
            "steam_price_now": steam_now, "steam_pred7": pred_raw,
            "steam_weekly_decay": _num(c.get("steam_weekly_decay")),
            "listed_weeks": listed_weeks, "exit_expected": exit_price,
            "venue": venue, "fresh_ask": ask,
            "expected_profit": expected_profit,
            "reasons": reasons,
            "reason_codes": [r["code"] for r in reasons],
            "text": "; ".join(r["text"] for r in reasons),
        }

    if not ask or ask <= 0:
        _add(reasons, "invalid_price", "缺少有效实时卖价")
        return result("REJECT")
    if ask < min_item_price - 1e-9:
        _add(reasons, "price_below_min",
             f"单价 ¥{ask:.2f} < 最低价 ¥{min_item_price:g},不参与(省 Steam 请求)")
        return result("REJECT")
    if ask > max_item_price + 1e-9:
        _add(reasons, "price_above_max",
             f"单价 ¥{ask:.2f} > 上限 ¥{max_item_price:g},不购买/不挂求购")
        return result("REJECT")
    if pred_raw is None or pred_raw <= 0 or exit_price is None:
        _add(reasons, "steam_metrics_missing",
             "缺少 Steam 预测退出价(历史数据不足或本轮未取到)")
        return result("REJECT")
    if listed_weeks is not None and listed_weeks < min_listed:
        _add(reasons, "new_listing",
             f"上市 {listed_weeks:g} 周 < 最低 {min_listed:g} 周,新品价格不稳,排除")
        return result("REJECT")

    # 熔断 → 一律不建仓
    circuit = ctx.get("circuit") or {}
    if circuit.get("active"):
        _add(reasons, "circuit_breaker",
             f"熔断中:{circuit.get('reason') or '风险停牌'},至 {_iso(circuit.get('until', now_ts))}")
        return result("REJECT")

    spike = bool(c.get("spike"))
    if spike and str(_cfg(cfg, "spike_guard")) == "filter":
        _add(reasons, "spike_filtered",
             f"尖峰标的按配置剔除(涨幅 {c.get('trend', {}).get('spike_rise')}%)")
        return result("REJECT")

    # 流动性护栏(买侧扫描已过滤,这里对直接调用/数据缺失再兜底)
    turnover = _num(c.get("turnover"))
    if turnover is not None and turnover < float(_cfg(cfg, "min_turnover")):
        _add(reasons, "low_turnover", f"日成交 {turnover:g} < 下限 {_cfg(cfg, 'min_turnover')}")
        return result("REJECT")
    bid_ask = _num(c.get("bid_ask"))
    if bid_ask is not None and bid_ask < float(_cfg(cfg, "min_bid_ask")):
        _add(reasons, "low_bid_ask", f"求购比 {bid_ask:.2f} < 下限 {_cfg(cfg, 'min_bid_ask')}")
        return result("REJECT")
    if turnover is None or bid_ask is None:
        _add(reasons, "liquidity_unknown", "流动性字段缺失,按已有数据判断")

    # 同品种冷却(自上次实际买入起 N 天)
    name = c.get("name") or ""
    last_buy = (ctx.get("last_buys") or {}).get(name)
    cd_days = float(_cfg(cfg, "cooldown_days"))
    if last_buy and now_ts - last_buy < cd_days * 86400:
        left_h = (cd_days * 86400 - (now_ts - last_buy)) / 3600
        _add(reasons, "cooldown",
             f"同品种 {cd_days:g} 天冷却中(剩余 {left_h:.1f} 小时)")
        return result("REJECT")

    if ask_ratio is None:
        _add(reasons, "missing_ratio", "缺少卖一比值(数据不足)")
        return result("REJECT")

    # 1) 卖一筛选线
    if ask_ratio > ask_max + 1e-9:
        _add(reasons, "ask_ratio_over_screen",
             f"卖一比值 {ask_ratio:.3f} > 筛选线 {ask_max:g}(预测退出价 ¥{exit_price:.2f})")
        return result("REJECT")

    # 2) 决策路径:卖一已达 0.75 → 直接买;否则看求购买一能否挂 0.75 成为买一
    if ask_ratio <= target_ratio + 1e-9:
        action, route, entry_price = "BUY", "ask", ask
        _add(reasons, "ask_within_target",
             f"卖一比值 {ask_ratio:.3f} ≤ 目标 {target_ratio:g},直接买卖一 ¥{ask:.2f}"
             f"(预测退出 ¥{exit_price:.2f})")
    else:
        if bid_price is None or bid_price <= 0:
            _add(reasons, "bid_missing",
                 f"卖一比值 {ask_ratio:.3f} 在筛选带内,但缺少求购买一数据")
            return result("WATCH", max_qty=0)
        tie_target = (target_price is not None and target_price > 0
                      and bid_price >= target_price - 1e-9)
        if bid_ratio is not None and bid_ratio <= target_ratio + 1e-9 and not tie_target:
            action, route, entry_price = "BID", "bid", target_price
            _add(reasons, "bid_eligible",
                 f"卖一比值 {ask_ratio:.3f} 在 {target_ratio:g}~{ask_max:g} 筛选带;"
                 f"买一 ¥{bid_price:.2f}(比值 {bid_ratio:.3f}) ≤ {target_ratio:g} → "
                 f"挂 ¥{target_price:.2f} 求购即成为买一")
        elif tie_target and bid_ratio is not None and bid_ratio <= target_ratio + 1e-9:
            # 同价情况下平台按时间优先,新挂单排在已有买一之后(买二+),不能"成为买一"
            _add(reasons, "bid_tie_target",
                 f"当前买一 ¥{bid_price:.2f} 已等于目标价 ¥{target_price:.2f}"
                 f"(买一比值 {bid_ratio:.3f} ≤ {target_ratio:g}),挂同价会排在队尾成为买二,"
                 f"无法成为买一 → 拦截")
            return result("REJECT")
        else:
            _add(reasons, "bid_above_target",
                 f"卖一比值 {ask_ratio:.3f} 在筛选带,但买一比值 "
                 f"{bid_ratio:.3f} 高于 {target_ratio:g},挂 {target_ratio:g} 无法成为买一")
            return result("REJECT")

    # 3) 仓位:直接买按卖一目标价内档位深度;挂求购默认 bid_order_qty(1 件)
    if action == "BUY":
        levels = c.get("ask_levels") or []
        line = target_ratio * exit_price * net
        vals = [_num(p) for p in levels]
        vals = [p for p in vals if p is not None]
        depth = sum(1 for p in vals if p <= line + 0.005) if vals else 0
        qty = max(1, depth or int(c.get("qty") or 1))
        if venue == "BUFF" and c.get("qty"):
            qty = max(qty, min(int(c.get("qty") or 1),
                               int(_cfg(cfg, "buy_max_per_item")) or 99))
    else:
        qty = max(1, int(c.get("bid_order_qty") or _cfg(cfg, "bid_order_qty")))
    item_cap = int(_cfg(cfg, "buy_max_per_item"))
    if item_cap:
        qty = min(qty, item_cap)
    max_qty = qty
    block_code = None

    base_price = float(_cfg(cfg, "buy_base_price"))
    if ask > base_price + 1e-9:
        # 50~100元价格带:单件采购,避免同品种投入过大(数量上限仍≤3)
        if qty > 1:
            qty = 1
            _add(reasons, "price_tier_qty_cap",
                 f"单价 ¥{ask:.2f} 在 {base_price:g}~{max_item_price:g} 元带,单件限购 1 件")
        max_pos = float(max_item_price)
    else:
        max_pos = float(_cfg(cfg, "max_pos_value"))
    if spike:
        max_pos *= 0.5
        _add(reasons, "spike_halved", f"尖峰标的,仓位上限减半至 ¥{max_pos:.0f}")
    if max_pos > 0 and entry_price > 0:
        cap = int(max_pos // entry_price)
        if cap < qty:
            qty = cap
            block_code = "position_cap"
            _add(reasons, "position_cap",
                 f"单品仓位上限 ¥{max_pos:.0f} → 最多 {max(0, cap)} 件")

    open_orders = ctx.get("open_orders")
    if open_orders is not None and open_orders >= int(_cfg(cfg, "max_open_orders")):
        _add(reasons, "max_open_orders", f"挂单数已达上限 {_cfg(cfg, 'max_open_orders')}")
        return result("REJECT", max_qty=max_qty)

    frozen = _num(ctx.get("frozen"))
    max_frozen = float(_cfg(cfg, "max_frozen"))
    if frozen is not None and max_frozen > 0 and frozen + qty * entry_price > max_frozen:
        cap = int(max(0.0, max_frozen - frozen) // entry_price)
        if cap < qty:
            qty = cap
            block_code = "max_frozen"
            _add(reasons, "max_frozen",
                 f"冻结余额上限 ¥{max_frozen:.0f}(已冻结 ¥{frozen:.0f}) → 最多 {max(0, cap)} 件")

    budget = float(_cfg(cfg, "daily_budget"))
    if budget > 0:
        rem = max(0.0, budget - float(ctx.get("daily_spent") or 0.0))
        cap = int(rem // entry_price)
        if cap < qty:
            qty = cap
            block_code = "daily_budget_exhausted"
            _add(reasons, "daily_budget_cap",
                 f"日预算 ¥{budget:.0f} 剩余 ¥{rem:.2f} → 最多 {max(0, cap)} 件")

    if qty <= 0:
        code = block_code or "sizing_blocked"
        if code == "position_cap":
            _add(reasons, "no_size", "当前价格超出单品仓位上限")
        elif code == "daily_budget_exhausted":
            _add(reasons, "daily_budget_exhausted", "今日买入预算已用尽")
            _add(reasons, "no_size", "今日买入预算已用尽")
        elif code == "max_frozen":
            _add(reasons, "no_size", "冻结余额已接近上限")
        else:
            _add(reasons, "no_size", "仓位计算后无可用数量")
        return result("REJECT", qty=0, max_qty=max_qty)

    # 4) 预期毛利 = (预测退出价 × Steam 到手系数 − 实际入场价) × 件数
    unit_profit = exit_price * net - entry_price
    expected_profit = round(unit_profit * qty, 2)
    if unit_profit <= 0:
        _add(reasons, "negative_profit", f"预期单位毛利 {unit_profit:.2f} ≤ 0")
        return result("REJECT", qty=0, max_qty=max_qty)
    _add(reasons, "profit_ok", f"预期毛利 +{expected_profit:.2f} / {qty} 件")
    _add(reasons, "size_ok", f"建议 {qty} 件(入场 ¥{entry_price:.2f} × {qty} = ¥{entry_price * qty:.2f})")
    return result(action, qty=qty, max_qty=max_qty, expected_profit=expected_profit,
                  route=route, order_price=entry_price if route == "bid" else None)


# ---------------------------------------------------------------------------
# 决策落库
# ---------------------------------------------------------------------------

def record_decision(con, cand, decision, ts_epoch=None, commit=True):
    ts_epoch = int(ts_epoch if ts_epoch is not None else time.time())
    ts = _iso(ts_epoch)
    trend = cand.get("trend") or {}
    raw = {}
    for k, v in cand.items():
        if k == "raw":
            continue
        raw[k] = v
    cur = con.execute(
        "insert into decisions("
        "ts, ts_epoch, name, cn_name, action, reason_codes, reasons_json,"
        "ratio, ratio_fresh, ratio_signal, fresh_ask, qty, max_qty, venue,"
        "exit_expected, expected_profit, steam_sell, deal7, weekly_decay, spike,"
        "turnover, bid_ask, route, order_price, bid_price, bid_source,"
        "ratio_ask, ratio_bid, bid_target_price, steam_price_now,"
        "steam_weekly_decay, steam_pred7, listed_weeks, raw_json)"
        " values (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ts, ts_epoch, cand.get("name") or "", cand.get("cn_name") or "",
         decision.get("action"), json.dumps(decision.get("reason_codes") or [],
                                           ensure_ascii=False),
         json.dumps(decision.get("reasons") or [], ensure_ascii=False),
         decision.get("ratio"), decision.get("ratio_fresh"),
         decision.get("ratio_signal"), decision.get("fresh_ask"),
         decision.get("qty"), decision.get("max_qty"), decision.get("venue"),
         decision.get("exit_expected") if decision.get("exit_expected") is not None
         else _num(cand.get("exit_expected")),
         decision.get("expected_profit"),
         _num(cand.get("steam_sell")), _num(cand.get("deal7")),
         _num(trend.get("weekly_decay")), 1 if cand.get("spike") else 0,
         _num(cand.get("turnover")), _num(cand.get("bid_ask")),
         decision.get("route"), decision.get("order_price"),
         decision.get("bid_price"), cand.get("bid_source") or decision.get("bid_source"),
         decision.get("ratio_ask"), decision.get("ratio_bid"),
         decision.get("bid_target_price"), decision.get("steam_price_now"),
         decision.get("steam_weekly_decay"), decision.get("steam_pred7"),
         decision.get("listed_weeks"),
         json.dumps(raw, ensure_ascii=False, default=str)[:20000]))
    did = cur.lastrowid
    if decision.get("fresh_ask"):
        # 前瞻结果入场价:BID 按目标求购价记账,BUY 按实时卖一
        if decision.get("route") == "bid" and decision.get("order_price"):
            entry_ask = decision.get("order_price")
            entry_ratio = decision.get("ratio_bid")
        else:
            entry_ask = decision.get("fresh_ask")
            entry_ratio = decision.get("ratio_ask") or decision.get("ratio_fresh")
        con.execute(
            "insert or ignore into forward_outcomes("
            "decision_id, name, signal_ts_epoch, entry_ask, entry_ratio, status, computed_ts)"
            " values (?,?,?,?,?,?,?)",
            (did, cand.get("name") or "", ts_epoch, entry_ask,
             entry_ratio, "pending", ts))
    if commit:
        con.commit()
    return did


def process_candidates(cfg, cands, con=None, now_ts=None, log_fn=None):
    """对一批买侧候选生成决策并写入日志,同时在候选 dict 上挂 decision 字段"""
    if not cands:
        return cands
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or po.connect(cfg=cfg)
    ctx = build_context(cfg, con, now_ts)
    for c in cands:
        enrich_candidate(c, cfg)
        d = decide_candidate(c, cfg, ctx)
        c["decision"] = d
        try:
            record_decision(con, c, d, ts_epoch=now_ts, commit=False)
        except Exception as e:  # noqa
            if log_fn:
                log_fn(f"[decision] 写入失败 {str(c.get('name'))[:30]}: {str(e)[:80]}")
    con.commit()
    if own:
        con.close()
    if log_fn:
        buys = sum(1 for c in cands if (c.get("decision") or {}).get("action") == "BUY")
        bids = sum(1 for c in cands if (c.get("decision") or {}).get("action") == "BID")
        watches = sum(1 for c in cands if (c.get("decision") or {}).get("action") == "WATCH")
        rejects = sum(1 for c in cands if (c.get("decision") or {}).get("action") == "REJECT")
        log_fn(f"[decision] 候选 {len(cands)} → 直接买 {buys} / 挂求购 {bids} / "
               f"观察 {watches} / 拦截 {rejects}")
    return cands


def mark_trade(cfg, name, side, price, qty, venue=None, fee=None, note="",
               now_ts=None, con=None):
    """手工记录实际成交(BUY/SELL),用于持仓、冷却、预算与熔断"""
    side = (side or "").upper()
    if side not in ("BUY", "SELL"):
        raise ValueError("side 必须是 BUY/SELL")
    if fee is None:
        if side == "BUY":
            fee = 0.0
        else:
            fee = float(_cfg(cfg, "buff_sell_fee")) if (venue or "").upper() == "BUFF" \
                else float(_cfg(cfg, "sell_fee"))
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or po.connect(cfg=cfg)
    cur = con.execute(
        "insert into trades(ts, ts_epoch, name, side, price, qty, venue, fee, note)"
        " values (?,?,?,?,?,?,?,?,?)",
        (_iso(now_ts), now_ts, name, side, float(price), int(qty),
         venue or "", float(fee), note or ""))
    con.commit()
    tid = cur.lastrowid
    if own:
        con.close()
    return tid


# ---------------------------------------------------------------------------
# 前瞻结果(T+hold_days)与匹配基准
# ---------------------------------------------------------------------------

def _ratio_ask(ask, steam_bid, steam_ask, net):
    ref = steam_bid if steam_bid and steam_bid > 0 else steam_ask
    if ask and ref and ref > 0:
        return ask / (ref * net)
    return None


def _best_platform_ask(snap):
    vals = [snap.get("yyyp_ask"), snap.get("buff_ask")]
    vals = [v for v in vals if v and v > 0]
    return min(vals) if vals else None


def _snap_at(con, name, target_ts, tol_days):
    lo = target_ts - tol_days * 86400
    hi = target_ts + tol_days * 86400
    row = con.execute(
        "select * from market_snaps where name=? and ts_epoch between ? and ?"
        " order by abs(ts_epoch - ?) asc, ts_epoch desc limit 1",
        (name, lo, hi, target_ts)).fetchone()
    return dict(row) if row else None


def _batch_epoch_near(con, target_ts, tol_days):
    lo = target_ts - tol_days * 86400
    hi = target_ts + tol_days * 86400
    row = con.execute(
        "select distinct ts_epoch from market_snaps where ts_epoch between ? and ?"
        " order by abs(ts_epoch - ?) asc, ts_epoch desc limit 1",
        (lo, hi, target_ts)).fetchone()
    return int(row[0]) if row else None


def _pool_returns(con, e0, e1, fee):
    rows = con.execute(
        "select a.name, a.yyyp_ask ay, a.buff_ask ab, b.yyyp_ask by, b.buff_ask bb"
        " from market_snaps a join market_snaps b on a.name=b.name"
        " where a.ts_epoch=? and b.ts_epoch=?", (e0, e1)).fetchall()
    out = []
    for r in rows:
        ent = _best_platform_ask({"yyyp_ask": r["ay"], "buff_ask": r["ab"]})
        ext = _best_platform_ask({"yyyp_ask": r["by"], "buff_ask": r["bb"]})
        if not ent or not ext:
            continue
        out.append((ent, (ext / ent - 1.0) * (1 - fee)))
    return out


def _benchmark_for(con, signal_ts, target_ts, entry_ask, tol_days, fee_pool):
    """同价位十分位匹配基准中位收益;样本不足回退全池中位"""
    e0 = _batch_epoch_near(con, signal_ts, tol_days)
    e1 = _batch_epoch_near(con, target_ts, tol_days)
    if e0 is None or e1 is None or e0 == e1:
        return None
    pool = _pool_returns(con, e0, e1, fee_pool)
    if len(pool) < 3:
        return None
    pool.sort(key=lambda x: x[0])
    n = len(pool)
    all_rets = [r for _, r in pool]
    prices = [p for p, _ in pool]
    rank = bisect.bisect_left(prices, entry_ask)
    decile = min(9, int(rank * 10 / n)) if n else 0
    bucket = [r for i, (_, r) in enumerate(pool)
              if min(9, int(i * 10 / n)) == decile]
    if len(bucket) < 3:
        bucket = all_rets
    return round(statistics.median(bucket), 6)


def update_forward_outcomes(cfg, con=None, now_ts=None, log_fn=None):
    """为到期的决策计算 T+hold_days 结果(只处理 pending),返回 {done,no_data}"""
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or po.connect(cfg=cfg)
    hold_days = float(_cfg(cfg, "hold_days"))
    tol_days = float(_cfg(cfg, "outcome_tol_days"))
    net = float(cfg.get("net_multiplier", NET_DEFAULT))
    fee_u = float(_cfg(cfg, "sell_fee"))
    fee_b = float(_cfg(cfg, "buff_sell_fee"))
    rows = con.execute(
        "select f.decision_id, f.name, f.signal_ts_epoch, f.entry_ask, f.entry_ratio,"
        " d.venue, d.bid_ask, d.steam_sell, d.ratio_fresh"
        " from forward_outcomes f join decisions d on d.id=f.decision_id"
        " where f.status='pending'").fetchall()
    done = no_data = 0
    for r in rows:
        signal_ts = int(r["signal_ts_epoch"])
        target = signal_ts + int(hold_days * 86400)
        if now_ts < target:
            continue
        snap = _snap_at(con, r["name"], target, tol_days)
        entry_ask = _num(r["entry_ask"])
        deadline = target + int((tol_days + 1) * 86400)
        if not snap or not entry_ask or entry_ask <= 0:
            if now_ts > deadline:
                con.execute(
                    "update forward_outcomes set status='no_data', computed_ts=?"
                    " where decision_id=?", (_iso(now_ts), r["decision_id"]))
                no_data += 1
            continue
        venue = (r["venue"] or "UUYP").upper()
        if venue == "BUFF":
            exit_ask = snap.get("buff_ask") or snap.get("yyyp_ask")
            sell_fee = fee_b
            plat_bid = snap.get("buff_bid")
        else:
            exit_ask = snap.get("yyyp_ask") or snap.get("buff_ask")
            sell_fee = fee_u
            plat_bid = snap.get("yyyp_bid")
        if not exit_ask or exit_ask <= 0:
            if now_ts > deadline:
                con.execute(
                    "update forward_outcomes set status='no_data', computed_ts=?"
                    " where decision_id=?", (_iso(now_ts), r["decision_id"]))
                no_data += 1
            continue
        ask_ret = (exit_ask / entry_ask - 1.0) * (1 - sell_fee)
        steam_bid_exit = _num(snap.get("steam_bid"))
        steam_exit_ret = (steam_bid_exit * net / entry_ask - 1.0) \
            if steam_bid_exit and steam_bid_exit > 0 else None
        bid_ret = (plat_bid * (1 - sell_fee) / entry_ask - 1.0) \
            if plat_bid and plat_bid > 0 else None
        bid_ask_t0 = _num(r["bid_ask"])
        steam_sell_t0 = _num(r["steam_sell"])
        steam_bid_t0 = (bid_ask_t0 * steam_sell_t0
                        if bid_ask_t0 is not None and steam_sell_t0 else None)
        ratio_t0 = _ratio_ask(entry_ask, steam_bid_t0, steam_sell_t0, net)
        if ratio_t0 is None:
            ratio_t0 = _num(r["ratio_fresh"])
        ratio_t7 = _ratio_ask(exit_ask, _num(snap.get("steam_bid")),
                              _num(snap.get("steam_ask")), net)
        ratio_change = (ratio_t7 - ratio_t0) \
            if ratio_t7 is not None and ratio_t0 is not None else None
        bench = _benchmark_for(con, signal_ts, target, entry_ask, tol_days, fee_u)
        excess = (ask_ret - bench) if bench is not None else None
        con.execute(
            "update forward_outcomes set exit_ts_epoch=?, exit_ask=?, ask_ret=?,"
            " steam_exit_ret=?, bid_ret=?, ratio_t0=?, ratio_t7=?, ratio_change=?,"
            " benchmark_ret=?, excess_ret=?, status='done', computed_ts=?"
            " where decision_id=?",
            (int(snap["ts_epoch"]), exit_ask, round(ask_ret, 6),
             round(steam_exit_ret, 6) if steam_exit_ret is not None else None,
             round(bid_ret, 6) if bid_ret is not None else None,
             round(ratio_t0, 6) if ratio_t0 is not None else None,
             round(ratio_t7, 6) if ratio_t7 is not None else None,
             round(ratio_change, 6) if ratio_change is not None else None,
             bench, round(excess, 6) if excess is not None else None,
             _iso(now_ts), r["decision_id"]))
        done += 1
    con.commit()
    if own:
        con.close()
    if log_fn and (done or no_data):
        log_fn(f"[outcome] 前瞻结果更新: 完成 {done}, 无数据 {no_data}")
    return {"done": done, "no_data": no_data}


# ---------------------------------------------------------------------------
# 复盘
# ---------------------------------------------------------------------------

def review(cfg, days=90, con=None, now_ts=None):
    """汇总近期信号决策与 T+7 前瞻结果,返回 {text, summary}"""
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or po.connect(cfg=cfg)
    # 先推进到期结果
    update_forward_outcomes(cfg, con=con, now_ts=now_ts)
    start = now_ts - int(days) * 86400
    rows = [dict(r) for r in con.execute(
        "select d.id, d.ts, d.ts_epoch, d.name, d.cn_name, d.action, d.ratio,"
        " d.ratio_signal, d.fresh_ask, d.qty, d.venue, d.expected_profit,"
        " f.status, f.ask_ret, f.steam_exit_ret, f.bid_ret, f.ratio_t0,"
        " f.ratio_t7, f.ratio_change, f.benchmark_ret, f.excess_ret"
        " from decisions d left join forward_outcomes f on f.decision_id=d.id"
        " where d.ts_epoch>=? order by d.ts_epoch desc", (start,)).fetchall()]

    def avg(xs):
        xs = [x for x in xs if x is not None]
        return sum(xs) / len(xs) if xs else None

    def pct(x):
        return f"{x * 100:+.2f}%" if x is not None else "—"

    by_action = {}
    for r in rows:
        a = r["action"] or "?"
        s = by_action.setdefault(a, {"n": 0, "done": 0, "pending": 0,
                                     "no_data": 0, "rets": [], "excess": [],
                                     "ratio_chg": [], "steam_ret": []})
        s["n"] += 1
        st = r.get("status")
        if st == "done" and r.get("ask_ret") is not None:
            s["done"] += 1
            s["rets"].append(r["ask_ret"])
            if r.get("excess_ret") is not None:
                s["excess"].append(r["excess_ret"])
            if r.get("ratio_change") is not None:
                s["ratio_chg"].append(r["ratio_change"])
            if r.get("steam_exit_ret") is not None:
                s["steam_ret"].append(r["steam_exit_ret"])
        elif st == "no_data":
            s["no_data"] += 1
        else:
            s["pending"] += 1

    trades = load_trades(con)
    ta = analyze_trades(trades)
    realized = [r for r in ta["realized"] if r.get("pnl") is not None]
    summary = {
        "days": days,
        "decisions": len(rows),
        "by_action": {},
        "open_positions": ta["positions"],
        "realized_count": len(realized),
        "realized_pnl": round(sum(r["pnl"] for r in realized), 2) if realized else 0.0,
        "realized_win_rate": (sum(1 for r in realized if r["pnl"] > 0) / len(realized))
        if realized else None,
    }
    lines = [f"== 投资决策复盘(近 {days} 天)== ",
             f"决策记录 {len(rows)} 条"]
    for a in ("BUY", "BID", "WATCH", "REJECT"):
        s = by_action.get(a)
        if not s:
            continue
        wins = sum(1 for x in s["rets"] if x > 0)
        win_rate = wins / len(s["rets"]) if s["rets"] else None
        summary["by_action"][a] = {
            "n": s["n"], "done": s["done"], "pending": s["pending"],
            "no_data": s["no_data"], "win_rate": win_rate,
            "avg_ask_ret": avg(s["rets"]),
            "avg_excess_ret": avg(s["excess"]),
            "avg_ratio_change": avg(s["ratio_chg"]),
            "avg_steam_exit_ret": avg(s["steam_ret"]),
        }
        lines.append(
            f"  {a:<6} 记录 {s['n']:>3} | 已出结果 {s['done']:>3} "
            f"(胜率 {(f'{win_rate * 100:.0f}%' if win_rate is not None else '—')} | "
            f"ask退出 {pct(avg(s['rets']))} | "
            f"超额 {pct(avg(s['excess']))} | 比值变化 {avg(s['ratio_chg']) if s['ratio_chg'] else '—'} | "
            f"Steam退出 {pct(avg(s['steam_ret']))}) | "
            f"待到期 {s['pending']} | 无数据 {s['no_data']}")
    for a, s in by_action.items():
        if a not in ("BUY", "BID", "WATCH", "REJECT"):
            lines.append(f"  {a:<6} 记录 {s['n']}")
    done_total = sum(v["done"] for v in summary["by_action"].values())
    lines.append(f"前瞻样本: 已完成 {done_total} 条"
                 + ("(不足 26 个 cohort,仅作冒烟测试,不能称验证)"
                    if done_total < 26 else "(样本量达到 ≥26 个 cohort)"))
    lines.append(f"实盘成交: 已平仓 {len(realized)} 笔, 累计盈亏 ¥{summary['realized_pnl']:.2f}, "
                 f"胜率 {summary['realized_win_rate'] * 100 if summary['realized_win_rate'] is not None else 0:.0f}%, "
                 f"持仓 {len(ta['positions'])} 个品种")
    for name, p in sorted(ta["positions"].items()):
        lines.append(f"  · {name} ×{p['qty']} 均价 {p['avg_cost']:.2f}")
    if own:
        con.close()
    return {"text": "\n".join(lines), "summary": summary}


def save_review(cfg, text, now_ts=None):
    now_ts = int(now_ts if now_ts is not None else time.time())
    os.makedirs(REPORT_DIR, exist_ok=True)
    day = datetime.fromtimestamp(now_ts).strftime("%Y%m%d_%H%M")
    path = os.path.join(REPORT_DIR, f"invest_review_{day}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    return path


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load_cfg_file():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def main():
    ap = argparse.ArgumentParser(description="投资决策:护栏/决策日志/前瞻复盘")
    sub = ap.add_subparsers(dest="cmd")

    p_rev = sub.add_parser("review", help="复盘决策与 T+7 结果")
    p_rev.add_argument("--days", type=int, default=90)
    p_rev.add_argument("--save", action="store_true", help="同时保存到 data/reports/")

    sub.add_parser("outcomes", help="推进到期前瞻结果")

    p_tr = sub.add_parser("trades", help="查看成交与持仓")
    p_tr.add_argument("--name", default=None)

    for side in ("mark-buy", "mark-sell"):
        p = sub.add_parser(side, help=f"记录一笔实际{'买入' if side == 'mark-buy' else '卖出'}成交")
        p.add_argument("name")
        p.add_argument("--price", type=float, required=True)
        p.add_argument("--qty", type=int, default=1)
        p.add_argument("--venue", default="UUYP")
        p.add_argument("--fee", type=float, default=None)
        p.add_argument("--note", default="")

    args = ap.parse_args()
    cfg = _load_cfg_file()

    if args.cmd == "review":
        res = review(cfg, days=args.days)
        print(res["text"])
        if args.save:
            print(f"\n[report] {save_review(cfg, res['text'])}")
        return
    if args.cmd == "outcomes":
        print(update_forward_outcomes(cfg))
        return
    if args.cmd == "trades":
        con = po.connect(cfg=cfg)
        trades = load_trades(con)
        if args.name:
            trades = [t for t in trades if t["name"] == args.name]
        for t in trades:
            print(f"{t['ts'][:19]}  {t['side']:<4} {t['name']}  ¥{t['price']} ×{t['qty']}  "
                  f"{t.get('venue') or ''} fee={t.get('fee')} {t.get('note') or ''}")
        a = analyze_trades(load_trades(con))
        print("\n== 持仓 ==")
        for name, p in sorted(a["positions"].items()):
            print(f"{name} ×{p['qty']} 均价 {p['avg_cost']:.2f}")
        con.close()
        return
    if args.cmd in ("mark-buy", "mark-sell"):
        side = "BUY" if args.cmd == "mark-buy" else "SELL"
        tid = mark_trade(cfg, args.name, side, args.price, args.qty,
                         venue=args.venue, fee=args.fee, note=args.note)
        print(f"已记录成交 #{tid}: {side} {args.name} ¥{args.price} ×{args.qty}")
        return
    ap.print_help()


if __name__ == "__main__":
    main()
