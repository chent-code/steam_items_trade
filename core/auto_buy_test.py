#!/usr/bin/env python3
"""自动收购测试脚本(独立于 auto 调度,先测试后整合)

流程:
  ① 扫描:csqaq 挂刀榜(exchange_detail,分页) → 双扣费比值 = yyyp卖价/(steam卖价×0.8696)
  ② 过滤:比值 ≤ 0.70 | 平台价 ≥ 10 | Steam日成交 ≥ 10
  ③ 实时验证:每候选经 GetCsGoPagedList(templateId=yyyp_id) 取 UUYP 当前卖一 → 重算比值 → 仍达标才确认
  ④ 报告:CSV + 控制台(默认);--mode qiugou 且 --yes 时对确认标的挂求购单

用法:
  python auto_buy_test.py scan                       # 扫描+验证+报告
  python auto_buy_test.py scan --pages 10            # 扫更多页
  python auto_buy_test.py scan --mode qiugou --yes   # 确认后挂求购单
"""
import argparse
import csv
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timedelta

import statistics
import requests
from urllib.parse import quote

from uu_auth import UUClient, UUTokenExpired
from watcher_inv import (dwidth, trunc, fmt_table,
                         sync_uu_token_from_chrome, check_uu_token,
                         alert_uu_token_invalid)
from paths import DATA_DIR, REPORT_DIR, LOG_DIR, CONFIG_FILE
import steam_session

HERE = DATA_DIR  # 运行时数据基准:repo/data/(cookie/state 等沿用 HERE 拼接)
CFG = CONFIG_FILE
CSQAQ = "https://api.csqaq.com/api/v1"
# BUFF 行情入口:api.buff.163.com 在本机 DNS 不可达,主域 /api 等价且可直连
BUFF_API = "https://buff.163.com/api"
NET = 0.8696


def load_cfg():
    with open(CFG, encoding="utf-8") as f:
        return json.load(f)


def weekly_buy_log_path():
    os.makedirs(LOG_DIR, exist_ok=True)
    now = datetime.now()
    monday = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
    return os.path.join(LOG_DIR, f"buy_log_{monday}.txt")


import time  # noqa: E402


def log(text):
    ts = datetime.now().strftime("%m-%d %H:%M:%S")
    line = f"[{ts}] {text}"
    print(line)
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(weekly_buy_log_path(), "a", encoding="utf-8") as f:
        f.write(line + "\n")


def csqaq_post(cfg, path, payload):
    hdr = {"ApiToken": cfg["csqaq_token"], "Content-Type": "application/json"}
    for i in range(3):
        try:
            r = requests.post(CSQAQ + path, json=payload, headers=hdr, timeout=30)
            if r.status_code == 429:
                time.sleep(10 * (i + 1))
                continue
            return r.json()
        except Exception as e:  # noqa
            time.sleep(3)
            last = e
    print(f"[csqaq] {path} 失败: {last}")
    return {}


_BIND_TS = {"t": 0.0}  # 进程内绑定节流(接口限 30s/次)


def csqaq_bind(cfg, force=False):
    """运行环境 IP 变化时自动重绑(谁跑绑谁,30s 限速,失败不致命);
    30s 内已绑过则跳过(force=True 强制重绑)"""
    if not force and time.time() - _BIND_TS["t"] < 30:
        return
    try:
        r = requests.post(CSQAQ + "/sys/bind_local_ip", json={},
                          headers={"ApiToken": cfg["csqaq_token"]}, timeout=20).json()
        print(f"[csqaq] IP绑定: {r.get('data') or r.get('msg')}")
        _BIND_TS["t"] = time.time()
    except Exception as e:  # noqa
        print(f"[csqaq] IP绑定跳过: {e}")
    time.sleep(2)


def _smis_raw_row(it):
    """smis 列表项 → 与 csqaq exchange_detail 同键的原始行(供 price_obs 落库复用)"""
    return {
        "market_hash_name": it.get("hashName") or "",
        "name": it.get("cnName") or "",
        "id": None,
        "yyyp_id": it.get("uuypId"),
        "buff_id": it.get("buffId"),
        "yyyp_sell_price": it.get("uuypSellPrice"),
        "yyyp_sell_num": it.get("uuypSellNum"),
        "yyyp_buy_price": it.get("uuypBuyPrice"),
        "yyyp_buy_num": it.get("uuypBuyNum"),
        "buff_sell_price": it.get("buffSellPrice"),
        "buff_sell_num": it.get("buffSellNum"),
        "buff_buy_price": it.get("buffBuyPrice"),
        "buff_buy_num": it.get("buffBuyNum"),
        "steam_sell_price": it.get("steamSellPrice"),
        "steam_sell_num": it.get("steamSellNum"),
        "steam_buy_price": it.get("steamBuyPrice"),
        "steam_buy_num": it.get("steamBuyNum"),
        "turnover_number": it.get("steamTransactionQuantity"),
    }


def _scan_candidates_smis(cfg, pages, collect=None, log_fn=None):
    """smis.club 发现层:UUYP/BUFF/Steam 卖一买一与成交量同源返回,按准确 Steam 算出的挂刀比例升序。
    返回 (candidates, scanned, ok);ok=False 时调用方回退 csqaq。"""
    _log = log_fn or log
    try:
        import smis
        items, source = smis.fetch_exchange(
            cfg, pages=pages, page_size=int(cfg.get("smis_page_size", 50)),
            log_fn=_log)
    except Exception as e:  # noqa
        _log(f"[smis] 发现层不可用: {str(e)[:80]}")
        return [], 0, False
    if source == "error" or not items:
        return [], 0, (source != "error")
    raw_rows = [_smis_raw_row(it) for it in items]
    if collect is not None:
        try:
            collect(raw_rows)
        except Exception:  # noqa
            pass
    prefilter_max = float(cfg.get("prefilter_ratio_max", 1.0))
    min_price = float(cfg.get("min_price", 10))
    max_price = float(cfg.get("buy_max_item_price", 100))
    min_turn = cfg.get("min_turnover", 10)
    min_ba = cfg.get("min_bid_ask", 0.85)
    out, scanned = [], 0
    for it in items:
        if not isinstance(it, dict):
            continue
        if it.get("appid") not in (None, 730) or (it.get("game") not in (None, "csgo")):
            continue
        name = (it.get("hashName") or "").strip()
        if not name:
            continue
        scanned += 1
        yyyp = it.get("uuypSellPrice")
        buff = it.get("buffSellPrice")
        steam = it.get("steamSellPrice")
        steam_bid = it.get("steamBuyPrice")
        yyyp_buy = it.get("uuypBuyPrice")
        buff_buy = it.get("buffBuyPrice")
        if not steam or steam <= 0 or (not yyyp and not buff):
            continue
        ratio_yyyp = round(yyyp / (steam * NET), 3) if yyyp and yyyp > 0 else None
        ratio_buff = round(buff / (steam * NET), 3) if buff and buff > 0 else None
        effs = [x for x in (ratio_yyyp, ratio_buff) if x is not None]
        if not effs:
            continue
        eff = min(effs)
        turnover = it.get("steamTransactionQuantity") or 0
        bid_ask = (round(steam_bid / steam, 2) if steam_bid and steam_bid > 0 else None)
        if turnover < min_turn:
            continue
        if bid_ask is None or bid_ask < min_ba:
            continue
        if eff > prefilter_max:
            continue
        venue = "UUYP" if (ratio_buff is None or (ratio_yyyp is not None and ratio_yyyp <= ratio_buff)) else "BUFF"
        venue_ask = yyyp if venue == "UUYP" else buff
        if not venue_ask or venue_ask < min_price or venue_ask > max_price:
            continue
        ratio_bid = (round(yyyp / (steam_bid * NET), 3)
                     if yyyp and yyyp > 0 and steam_bid and steam_bid > 0 else None)
        to_hand = round(steam_bid * NET, 2) if steam_bid and steam_bid > 0 else None
        out.append({
            "name": name, "cn_name": it.get("cnName") or "",
            "template_id": str(it.get("uuypId") or ""),
            "csqaq_id": None,
            "smis_id": it.get("id"),
            "smis_ratio": it.get("extremeRatio"),
            "smis_update_time": it.get("updateTime") or "",
            "buff_id": it.get("buffId"),
            "yyyp_ask": yyyp, "buff_sell": buff,
            "yyyp_buy": yyyp_buy, "buff_buy": buff_buy,
            "steam_sell": steam, "steam_bid": steam_bid,
            "snap_ratio_bid": ratio_bid,
            "snap_ratio_yyyp": ratio_yyyp, "snap_ratio_buff": ratio_buff,
            "venue": venue, "ratio": eff,
            "turnover": turnover,
            "bid_ask": bid_ask,
            "to_hand": to_hand,
            "spread": round(to_hand - venue_ask, 2) if to_hand is not None else None,
        })
    _log(f"smis 扫描完成({source}): {scanned} 件中候选 {len(out)}")
    return out, scanned, True


def scan_candidates(cfg, pages, collect=None):
    """发现层入口:默认 smis(平台+Steam 同源准确数据),失败自动回退 csqaq 发现层"""
    if cfg.get("smis_discovery_enable", True):
        out, scanned, ok = _scan_candidates_smis(cfg, pages, collect=collect)
        if ok:
            return out, scanned
        log("[smis] 回退 csqaq 发现层")
    return _scan_candidates_csqaq(cfg, pages, collect=collect)


def csqaq_good_ids(cfg, names):
    """名称 → csqaq goodId(仅用于给 smis 来源候选查 UUYP 求购曲线;不信任 csqaq Steam 价)"""
    names = [n for n in dict.fromkeys(names) if n]
    out = {}
    if not names or not cfg.get("csqaq_token"):
        return out
    try:
        csqaq_bind(cfg)
    except Exception:  # noqa
        pass
    for i in range(0, len(names), 50):
        r = csqaq_post(cfg, "/goods/getPriceByMarketHashName",
                       {"marketHashNameList": names[i:i + 50]})
        if r.get("code") != 200:
            continue
        for _, o in ((r.get("data") or {}).get("success") or {}).items():
            if o.get("marketHashName") and o.get("goodId"):
                out[o["marketHashName"]] = o["goodId"]
        if i + 50 < len(names):
            time.sleep(1.2)
    return out


def _scan_candidates_csqaq(cfg, pages, collect=None):
    csqaq_bind(cfg)
    """csqaq 挂刀榜分页扫描 → ratio ≤ 上限的候选(快照口径)
    collect: 可选回调,每页原始行列表传入(价格观测层复用,零额外请求)"""
    out, scanned = [], 0
    for page in range(1, pages + 1):
        r = csqaq_post(cfg, "/info/exchange_detail", {
            "page_index": page, "res": 0, "platforms": "BUFF-YYYP",
            "sort_by": 1, "min_price": cfg.get("min_price", 10),
            "max_price": cfg.get("max_price", 5000),
            "turnover": cfg.get("min_turnover", 10)})
        if r.get("code") != 200:
            log(f"扫描 page {page} 失败: {r.get('msg')}")
            break
        rows = r.get("data") or []
        if not rows:
            break
        if collect is not None:
            try:
                collect(rows)
            except Exception:  # noqa
                pass
        scanned += len(rows)
        for it in rows:
            yyyp, steam = it.get("yyyp_sell_price"), it.get("steam_sell_price")
            steam_bid = it.get("steam_buy_price")  # Steam 最高求购价
            buff = it.get("buff_sell_price")  # BUFF 卖一(买家无手续费,可直接比价)
            yyyp_buy = it.get("yyyp_buy_price")  # UUYP 求购买一(快照)
            buff_buy = it.get("buff_buy_price")  # BUFF 求购买一(快照)
            if not yyyp or not steam or steam <= 0:
                continue
            ratio_ask = round(yyyp / (steam * NET), 3)  # 快照口径(UUYP 卖一/Steam卖一)
            ratio_buff = (round(buff / (steam * NET), 3)
                          if buff and buff > 0 else None)  # 快照口径 BUFF
            ratio_bid = (round(yyyp / (steam_bid * NET), 3)
                         if steam_bid and steam_bid > 0 else None)  # 参照:立刻砸单
            eff = min([x for x in (ratio_ask, ratio_buff) if x is not None], default=ratio_ask)
            # 流动性过滤 v2(用户洞察:清货天数公式错误——挂最低价不需要等全簿清完,
            # 只需要等买家抬卖一;而低成交量品类成交多为卖家砸求购单,卖一无人抬)
            # 求购比 = Steam买一/卖一:接近1=双边活跃(买家贴着卖一买),远低于1=成交靠卖家砸单,挂卖单极慢
            # (Steam 常态价差因 15% 卖家费约 0.87-0.9;分布 p10=0.85,取 0.85 滤掉最差一档)
            turnover = it.get("turnover_number") or 0
            bid_ask = (round(steam_bid / steam, 2) if steam_bid and steam_bid > 0 else None)
            if turnover < cfg.get("min_turnover", 10):  # 成交量=买家到货率上限,过低必有长期空窗
                continue
            if bid_ask is None or bid_ask < cfg.get("min_bid_ask", 0.85):
                continue  # 无人抬卖一的市场,挂最低价也卖不掉,阴跌吃利润
            # 发现层预筛:新口径最终用"预测一周后 Steam 退出价"算比值,
            # 预测价通常低于快照 Steam 卖一,所以这里放宽到 prefilter_ratio_max(默认 1.0),
            # 精筛交给最终预测口径(卖一 ≤ 0.85 / 求购 ≤ 0.75)
            prefilter_max = float(cfg.get("prefilter_ratio_max", 1.0))
            if eff <= prefilter_max:
                # 场地:谁便宜买谁(同价优先 UUYP,余额支付链路更顺)
                venue = "UUYP" if (ratio_buff is None or ratio_ask <= ratio_buff) else "BUFF"
                to_hand = round(steam_bid * NET, 2)
            else:
                continue
            out.append({"name": it.get("market_hash_name", ""),
                        "cn_name": it.get("name", ""),
                        "template_id": str(it.get("yyyp_id", "")),
                        "csqaq_id": it.get("id"),
                        "buff_id": it.get("buff_id"),
                        "yyyp_ask": yyyp, "buff_sell": buff,
                        "yyyp_buy": yyyp_buy, "buff_buy": buff_buy,
                        "steam_sell": steam,
                        "steam_bid": steam_bid, "snap_ratio_bid": ratio_bid,
                        "snap_ratio_yyyp": ratio_ask, "snap_ratio_buff": ratio_buff,
                        "venue": venue, "ratio": eff,
                        "turnover": turnover,
                        "bid_ask": bid_ask,
                        "to_hand": to_hand,
                        "spread": round(to_hand - yyyp, 2)})
        log(f"扫描 page {page}: 累计 {scanned} 件,候选 {len(out)}")
        if len(rows) < 50:
            break
        time.sleep(1.2)
    log(f"扫描完成: {scanned} 件中候选 {len(out)}")
    return out, scanned


def chart_pairs(cfg, good_id, period="180"):
    """csqaq Steam 卖价曲线 → [(datetime, price)] 升序(180天≈半年/90天≈一季度)"""
    r = csqaq_post(cfg, "/info/chart", {"good_id": good_id, "key": "sell_price",
                                        "platform": 3, "period": str(period),
                                        "style": "all_style"})
    d = r.get("data") or {}
    return sorted((datetime.fromtimestamp(t / 1000), float(v))
                  for t, v in zip(d.get("timestamp") or [], d.get("main_data") or []))


def trend_signal(pairs, cfg):
    """长周期趋势信号(用户策略:把周跌幅和尖峰回落纳入挂刀比例)

    weekly_decay: 周化跌幅%(正=跌)。按 7 日窗口取每周中位价,再用 Theil-Sen
      (所有点对斜率的中位数)估计斜率——抗单点尖峰,不会把一次暴涨误当趋势
    spike: 近 7 日中位价相对 8~90 日前基线中位涨幅 ≥ spike_pct → 尖峰回落风险
    spike_base: 回落基准价(尖峰前的价格中枢,退出估值按它算而不是尖峰值)
    """
    out = {"weekly_decay": None, "spike": False, "spike_base": None,
           "spike_rise": None, "med_long": None}
    if len(pairs) < 20:
        return out
    prices = [float(p) for _, p in pairs if p and p > 0]
    if len(prices) < 20:
        return out
    t0 = pairs[0][0]
    buckets = {}
    for dt, p in pairs:
        if not p or p <= 0:
            continue
        w = int((dt - t0).total_seconds() // (7 * 86400))
        buckets.setdefault(w, []).append(float(p))
    wmed = sorted((w, statistics.median(v)) for w, v in buckets.items())
    if len(wmed) >= 4:
        slopes = []
        for i in range(len(wmed)):
            for j in range(i + 1, len(wmed)):
                dw = wmed[j][0] - wmed[i][0]
                if dw >= 2 and wmed[i][1] > 0:
                    slopes.append((wmed[j][1] - wmed[i][1]) / dw / wmed[i][1])
        if slopes:
            decay = -statistics.median(slopes) * 100  # %/周,正=下跌
            out["weekly_decay"] = round(max(0.0, min(decay, cfg.get("decay_cap_pct", 5.0))), 2)
    last = pairs[-1][0]
    recent = [float(p) for dt, p in pairs if (last - dt).days <= 7 and p and p > 0]
    # 尖峰基线 = 紧邻前置平台(7~30 日前),不是长周期中枢——否则"长期下跌后反弹回旧价"会被误判
    near_pool = [float(p) for dt, p in pairs
                 if 8 <= (last - dt).days <= cfg.get("spike_base_days", 30) and p and p > 0]
    long_pool = [float(p) for dt, p in pairs
                 if 8 <= (last - dt).days <= 90 and p and p > 0]
    base_pool = near_pool if len(near_pool) >= 5 else long_pool
    if recent and base_pool:
        cur = statistics.median(recent)
        base = statistics.median(base_pool)
        rise = (cur / base - 1) if base > 0 else 0
        out["med_long"] = round(statistics.median(long_pool), 2) if long_pool else None
        out["spike_rise"] = round(rise * 100)
        if rise >= cfg.get("spike_pct", 0.15):
            out["spike"] = True
            # 回落基准:给 5% 容忍(真实重估会保留一点涨幅),但绝不用尖峰值
            out["spike_base"] = round(min(base * (1 + cfg.get("spike_tolerance", 0.05)), cur), 2)
    return out


def apply_signal(c, cfg):
    """折算最终决策口径 ratio_signal = 成本 ÷ 修正后退出到手

    修正后退出基准 = min(近7日成交均价或Steam卖一, 尖峰回落基准)
                    × (1 - 周跌幅 × 预期持有周数)
    即:预期持有期内的阴跌 + 尖峰回落都从分母扣掉,避免"比值虚高最后亏损"
    """
    sig = c.get("trend") or {}
    d = c.get("deal7")
    try:
        base = float(d) if d else float(c.get("steam_sell") or 0)
    except (TypeError, ValueError):
        base = 0.0
    spike = bool(sig.get("spike"))
    if spike and sig.get("spike_base"):
        base = min(base, float(sig["spike_base"]))
    decay = sig.get("weekly_decay")
    if decay:
        base *= max(0.5, 1 - decay / 100 * cfg.get("hold_weeks", 1))
    c["exit_expected"] = round(base, 2) if base else None
    try:
        c["ratio_signal"] = (round(c["fresh_ask"] / (base * NET), 3)
                             if base and c.get("fresh_ask") else None)
    except (TypeError, ZeroDivisionError, ValueError):
        c["ratio_signal"] = None
    c["spike"] = spike
    return c


def classify_curve(pairs, steam_now=None):
    """跳涨形态分类器(用户洞察:重估与尖峰的区别在跳涨后的稳定性)
    pairs: [(datetime, price)] 升序;steam_now: 当前实时价(比曲线末端新)
      → {cls, jump_pct, days, detail}
    """
    empty = {"cls": "数据不足", "jump_pct": None, "days": None, "detail": ""}
    if len(pairs) < 4:
        return empty
    prices = [p for _, p in pairs]
    # 跳涨检测:最大单步涨幅
    jump_idx, jump_ratio = None, 1.0
    for i in range(1, len(prices)):
        if prices[i - 1] > 0 and prices[i] / prices[i - 1] > jump_ratio:
            jump_ratio, jump_idx = prices[i] / prices[i - 1], i
    if jump_idx is None or jump_ratio < 1.3:
        return {"cls": "常态", "jump_pct": None, "days": None,
                "detail": f"无跳涨(最大单步 {round((jump_ratio-1)*100)}%)"}
    jump_pct = round((jump_ratio - 1) * 100)
    jump_dt = pairs[jump_idx][0]
    post = prices[jump_idx:]
    days = (datetime.now() - jump_dt).days
    latest = steam_now if (steam_now and steam_now > 0) else prices[-1]
    peak = max(post)
    decay = round((1 - latest / peak) * 100)
    if len(post) < 3:
        if decay < 10:
            return {"cls": f"重估·稳({days}天,延续)", "jump_pct": jump_pct,
                    "days": days, "detail": f"跳涨+{jump_pct}%,当前价稳在高位"}
        return {"cls": f"尖峰·回落中(-{decay}%)", "jump_pct": jump_pct,
                "days": days, "detail": f"已从峰值回落{decay}%"}
    cv = statistics.pstdev(post) / statistics.mean(post)
    if cv <= 0.10 and decay < 15:
        return {"cls": f"重估·稳({days}天)", "jump_pct": jump_pct, "days": days,
                "detail": f"跳涨+{jump_pct}%后 CV {cv:.2f} 稳定"}
    if decay >= 15:
        return {"cls": f"尖峰·回落中(-{decay}%)", "jump_pct": jump_pct,
                "days": days, "detail": f"峰值回落{decay}%"}
    return {"cls": "混合·观察", "jump_pct": jump_pct, "days": days,
            "detail": f"跳涨+{jump_pct}%,CV {cv:.2f}"}


def verify_fresh(uu, cand, cfg):
    """UUYP 实时验证:返回 (确认?, 当前卖一, fresh_ratio, 可买件数)
    fresh_ratio 为快照分母口径(供预筛/展示);最终决策在 Steam 预测退出价算出后,
    用 ask_levels 重算 ≤ 目标折扣价的深度件数。"""
    prefilter_max = float(cfg.get("prefilter_ratio_max", 1.0))
    tid = cand["template_id"]
    if not tid:
        return False, None, None, 0
    try:
        r = uu.call("POST", "/api/homepage/es/commodity/GetCsGoPagedList",
                    data={"listSortType": 1, "sortType": 1, "gameId": "730",
                          "pageIndex": 1, "pageSize": 20, "templateId": tid})
    except UUTokenExpired:
        raise
    except Exception as e:  # noqa
        print(f"  验证异常 {cand['name'][:36]}: {str(e)[:80]}")
        return False, None, None, 0
    if (r.get("Code") not in (0, "0", 200)) and (r.get("code") not in (0, "0", 200)):
        print(f"  验证被拒 {cand['name'][:36]}: {str(r)[:80]}")
        return False, None, None, 0
    lst = (r.get("Data") or {}).get("CommodityList") or []
    prices = []
    for c in lst:
        try:
            prices.append(float(str(c.get("Price")).replace("¥", "")))
        except (TypeError, ValueError):
            pass
    if not prices:
        return False, None, None, 0
    fresh_ask = round(min(prices), 2)
    cand["ask_levels"] = sorted(prices)
    steam = cand["steam_sell"]
    fresh_ratio = round(fresh_ask / (steam * NET), 3)
    ok = fresh_ratio <= prefilter_max
    # 深度:预筛线内档位数(最终件数在预测退出价算出后按目标折扣价重算)
    line = prefilter_max * steam * NET
    cap = cfg.get("buy_max_per_item", 3)
    qty = sum(1 for p in prices if p <= line + 0.005)
    qty = min(qty, cap) if cap else qty
    return ok, fresh_ask, fresh_ratio, qty


def steam_cookie(cfg, role=steam_session.ROLE_PRICE):
    """读取 Steam cookie 并按需续期(两行制),默认用备用观测账号(role=price):
    - price: data/steam_cookie_price.txt(价格观测专用;文件不存在时暂回落主账号)
    - trade: data/steam_cookie.txt(交易主账号,未来 Steam 交易自动化用)
    第 1 行 = steamLoginSecure(短效 ~24h 访问令牌)
    第 2 行 = steamRefresh_steam(~200 天刷新令牌)
    剩余不足 6h 时自动用第 2 行换新第 1 行(steam_session.ensure_session)。
    兼容旧行格式、完整 Cookie 头粘贴、config 里的 steam_cookie / steam_price_cookie 字符串。"""
    st = _STEAM_COOKIE[role]
    # 文件不存在时,允许从 config 的 steam_cookie(或 steam_price_cookie)字段兜底
    access, refresh = steam_session.load_cookies(role)
    if not access and not refresh:
        key = ("steam_price_cookie" if role == steam_session.ROLE_PRICE
               else "steam_cookie")
        raw = (cfg.get(key) or "").strip()
        explicit = bool(raw)
        if not raw and role == steam_session.ROLE_PRICE:
            raw = (cfg.get("steam_cookie") or "").strip()  # 旧单账号配置兼容
        if raw:
            lines = [l.strip() for l in raw.splitlines() if l.strip()]
            if lines:
                access = lines[0]
                refresh = lines[1] if len(lines) > 1 else ""
                if explicit:
                    path = steam_session.cookie_file(role)
                elif role == steam_session.ROLE_PRICE:
                    # 旧单账号配置:价格观测沿用主账号文件
                    path = steam_session.cookie_file(steam_session.ROLE_TRADE)
                else:
                    path = None
                steam_session.save_cookies(access, refresh, role=role, path=path)
    if not access and not refresh:
        return ""

    if (role == steam_session.ROLE_PRICE
            and steam_session.using_legacy_fallback(role)
            and not st.get("fallback_noted")):
        st["fallback_noted"] = True
        log("[steam] 未发现 data/steam_cookie_price.txt,价格观测暂用主账号;"
            "配置备用观测账号后自动切换")

    access = steam_session.ensure_session(cfg, role=role)
    access, refresh = steam_session.load_cookies(role)
    st["v"] = access
    st["refresh"] = refresh
    st["exp"] = steam_session.jwt_exp(access)
    expired = bool(access and st["exp"] < time.time())
    st["expired"] = expired and bool(steam_session.last_error(role))
    err = steam_session.last_error(role)
    if err and err != st.get("last_err"):
        log(f"[steam] 续期状态: {err}")
        st["last_err"] = err
    elif not err:
        st.pop("last_err", None)
    return access


def _steam_decode_exp(jwt_value):
    """解出 steamLoginSecure JWT 的 exp 时间戳,失败返回 0"""
    return steam_session.jwt_exp(jwt_value)


def _new_cookie_state():
    return {"v": None, "refresh": None, "exp": 0, "expired": False}


_STEAM_COOKIE = {r: _new_cookie_state() for r in steam_session.ROLES}
_STEAM_429 = {"until": 0.0}  # 全局 429 熔断:撞到限频后 5 分钟内不再逐件重试(防每轮耗时爆炸)
_STEAM_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

_BUFF_COOKIE = {"v": None}
_BUFF_FAIL = {"until": 0.0}  # BUFF 域名不可达时全局熔断 5 分钟,避免每轮 7×20s 超时拖死调度


def _buff_ok(d):
    """BUFF 接口成功:新返回 code="OK",兼容旧版 200/0"""
    return isinstance(d, dict) and str(d.get("code")) in ("200", "OK", "0")


def buff_down():
    """BUFF API 是否处于熔断期"""
    return time.time() < _BUFF_FAIL["until"]


def buff_trip(reason):
    """标记 BUFF 不可达(5 分钟内不再逐件重试)"""
    if not buff_down():
        log(f"[buff] 接口不可达,本轮剩余商品跳过(熔断 5 分钟): {reason[:50]}")
    _BUFF_FAIL["until"] = time.time() + 300


def _buff_cookie_header(raw):
    """把 buff_cookie 文本规整成可直接放入 headers['Cookie'] 的字符串。
    支持完整 Cookie 头(多 cookie,含 csrf_token/Device-Id/remember_me 等)
    与旧版裸 session 值。"""
    raw = (raw or "").strip()
    if not raw:
        return ""
    if "\n" in raw:
        raw = "; ".join(l.strip() for l in raw.splitlines() if l.strip())
    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()
    # 完整 Cookie 头(含多个 name=value)保留全部;否则视为旧版裸 session 值
    if raw.startswith("session=") or ";" in raw:
        parts = [p.strip().rstrip(";") for p in raw.split(";") if p.strip()]
        return "; ".join(parts)
    return "session=" + raw


def buff_session(cfg):
    """BUFF 登录态 → 完整 Cookie 头(可直接放入 headers["Cookie"])。
    data/buff_cookie.txt 推荐存 Chrome 导出的完整 Cookie 头(session / csrf_token /
    Device-Id / remember_me 等,交易接口可能校验);也兼容旧版裸 session 值。"""
    if _BUFF_COOKIE["v"]:
        return _BUFF_COOKIE["v"]
    p = os.path.join(HERE, "buff_cookie.txt")
    raw = ""
    if os.path.exists(p):
        with open(p, encoding="utf-8") as f:
            raw = f.read().strip()
    raw = raw or cfg.get("buff_cookie", "")
    header = _buff_cookie_header(raw)
    if not header:
        return ""
    _BUFF_COOKIE["v"] = header
    return header


def buff_sell_order(cfg, goods_id):
    """BUFF 实时挂单簿 → (最低价, 在售档位数) | None(无cookie/失败/登录失效)"""
    if not goods_id or buff_down():
        return None
    ck = buff_session(cfg)
    if not ck:
        return None
    try:
        r = requests.get(f"{BUFF_API}/market/goods/sell_order",
                         params={"game": "csgo", "page_num": 1, "page_size": 20,
                                 "goods_id": goods_id},
                         headers={"Cookie": ck, "User-Agent": _STEAM_UA},
                         timeout=20)
        if r.status_code != 200:
            log(f"[buff] sell_order HTTP {r.status_code}: goods {goods_id}")
            return None
        d = r.json()
        if not _buff_ok(d):
            log(f"[buff] 响应异常: {str(d.get('error') or d.get('msg'))[:60]}(session 可能失效,重新抓)")
            return None
        items = (d.get("data") or {}).get("items") or []
        prices = []
        for i in items:
            try:
                prices.append(float(i.get("sell_price") or i.get("price")))
            except (TypeError, ValueError):
                pass
        if not prices:
            return None
        return round(min(prices), 2), len(prices)
    except Exception as e:  # noqa
        buff_trip(f"sell_order: {str(e)[:60]}")
        return None


def _buff_ids_cache():
    p = os.path.join(HERE, "buff_goods_ids.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa
        return {}


def buff_goods_id(cfg, market_hash_name):
    """名称 → BUFF goods_id(磁盘缓存 data/buff_goods_ids.json,每名只搜一次)"""
    cache = _buff_ids_cache()
    if market_hash_name in cache:
        return cache[market_hash_name]
    if buff_down():
        return None
    ck = buff_session(cfg)
    if not ck:
        return None
    try:
        r = requests.get(f"{BUFF_API}/market/goods",
                         params={"game": "csgo", "page_num": 1, "page_size": 50,
                                 "keyword": market_hash_name},
                         headers={"Cookie": ck, "User-Agent": _STEAM_UA},
                         timeout=20)
        time.sleep(2)  # BUFF 风控较严,统一 2s 间隔
        if r.status_code != 200:
            log(f"[buff] 搜索 HTTP {r.status_code}: {market_hash_name[:30]}")
            return None
        d = r.json()
        if not _buff_ok(d):
            log(f"[buff] 搜索响应异常: {str(d.get('error') or d.get('msg'))[:60]}")
            return None
        for it in (d.get("data") or {}).get("items") or []:
            if it.get("market_hash_name") == market_hash_name and it.get("id"):
                cache[market_hash_name] = it["id"]
                try:
                    with open(os.path.join(HERE, "buff_goods_ids.json"), "w", encoding="utf-8") as f:
                        json.dump(cache, f, ensure_ascii=False)
                except Exception:  # noqa
                    pass
                return it["id"]
        log(f"[buff] 搜索无精确匹配: {market_hash_name[:36]}")
    except Exception as e:  # noqa
        buff_trip(f"搜索异常: {str(e)[:60]}")
    return None


def buff_buy_order_book(cfg, goods_id, page_size=50, max_pages=2):
    """BUFF 求购订单簿完整列表(含自己的订单 id/price/num/created_at),按平台顺序返回
    → list[dict] | None(无 cookie/失败);空列表表示当前无人求购。"""
    if not goods_id or buff_down():
        return None
    ck = buff_session(cfg)
    if not ck:
        return None
    out = []
    for page in range(1, int(max_pages) + 1):
        try:
            r = requests.get(f"{BUFF_API}/market/goods/buy_order",
                             params={"game": "csgo", "page_num": page,
                                     "page_size": min(50, int(page_size)),
                                     "goods_id": goods_id},
                             headers={"Cookie": ck, "User-Agent": _STEAM_UA},
                             timeout=20)
        except Exception as e:  # noqa
            buff_trip(f"buy_order_book: {str(e)[:60]}")
            return None
        if r.status_code != 200:
            log(f"[buff] buy_order HTTP {r.status_code}: goods {goods_id}")
            return None
        try:
            d = r.json()
        except Exception:  # noqa
            return None
        if not _buff_ok(d):
            log(f"[buff] 求购簿响应异常: {str(d.get('error') or d.get('msg'))[:60]}")
            return None
        data = d.get("data") or {}
        items = data.get("items") or []
        out.extend(x for x in items if isinstance(x, dict))
        total = data.get("total_count")
        if (not items or (total is not None and len(out) >= int(total))
                or len(items) < min(50, int(page_size))):
            break
        time.sleep(float((cfg or {}).get("buff_request_sleep", 1.5)))
    # 按价格降序;同价保持平台返回顺序(时间优先)
    def _px(o):
        try:
            return float(o.get("price"))
        except (TypeError, ValueError):
            return -1.0
    return sorted(out, key=lambda o: -_px(o))


def uuyp_order_book_best_bid(cfg, template_id):
    """UUYP 真实求购订单簿最高买一价 | None(失败)"""
    if not template_id:
        return None
    try:
        import uu_auth
        book = uu_auth.fetch_purchase_order_book(cfg, template_id,
                                                  page_size=50, max_pages=1)
    except Exception:  # noqa
        return None
    if book is None:
        return None
    prices = []
    for o in book:
        try:
            prices.append(float(o.get("purchasePrice")))
        except (TypeError, ValueError):
            pass
    return max(prices) if prices else 0.0


def live_order_book_best_bid(cfg, venue, template_id=None, buff_id=None):
    """挂单前复核:实时读平台求购订单簿最高买一 → (best_bid, book)"""
    venue = (venue or "UUYP").upper()
    if venue == "BUFF":
        book = buff_buy_order_book(cfg, buff_id, page_size=50, max_pages=1)
        if book is None:
            return None, None
        prices = []
        for o in book:
            try:
                prices.append(float(o.get("price")))
            except (TypeError, ValueError):
                pass
        return (max(prices) if prices else 0.0), book
    bid = uuyp_order_book_best_bid(cfg, template_id)
    return bid, None


def buff_buy_orders(cfg, goods_id):
    """BUFF 求购簿最高买一价 | None(无cookie/失败)"""
    if not goods_id or buff_down():
        return None
    ck = buff_session(cfg)
    if not ck:
        return None
    try:
        r = requests.get(f"{BUFF_API}/market/goods/buy_order",
                         params={"game": "csgo", "page_num": 1, "page_size": 5,
                                 "goods_id": goods_id},
                         headers={"Cookie": ck, "User-Agent": _STEAM_UA},
                         timeout=20)
        time.sleep(2)
        if r.status_code != 200:
            log(f"[buff] buy_order HTTP {r.status_code}: goods {goods_id}")
            return None
        d = r.json()
        if not _buff_ok(d):
            log(f"[buff] 求购簿响应异常: {str(d.get('error') or d.get('msg'))[:60]}")
            return None
        prices = []
        for i in (d.get("data") or {}).get("items") or []:
            try:
                prices.append(float(i.get("price")))
            except (TypeError, ValueError):
                pass
        return round(max(prices), 2) if prices else None
    except Exception as e:  # noqa
        buff_trip(f"buy_order: {str(e)[:60]}")
        return None


def _buff_cookie_value(cookie_header, name):
    for seg in (cookie_header or "").split(";"):
        seg = seg.strip()
        if seg.startswith(name + "="):
            return seg.split("=", 1)[1]
    return ""


def _buff_trade_steamid(cfg):
    sid = str(cfg.get("buff_steamid") or "").strip()
    if sid:
        return sid
    try:
        a, _ = steam_session.load_cookies(steam_session.ROLE_TRADE)
        return steam_session.steamid_of(a)
    except Exception:  # noqa
        return ""


def _buff_post_json(cfg, path, payload, referer=None):
    """BUFF 交易 POST(JSON + Cookie + X-CSRFToken)。返回解析后的 JSON dict。"""
    ck = buff_session(cfg)
    if not ck:
        return {"code": "NoSession", "error": "BUFF cookie 未配置"}
    headers = {
        "Cookie": ck, "User-Agent": _STEAM_UA,
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://buff.163.com",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": referer or "https://buff.163.com/market/csgo",
    }
    csrf = _buff_cookie_value(ck, "csrf_token")
    if csrf:
        headers["X-CSRFToken"] = csrf
    try:
        r = requests.post(f"{BUFF_API}{path}", json=payload, headers=headers, timeout=20)
        if r.status_code != 200:
            log(f"[buff] POST {path} HTTP {r.status_code}")
            return {"code": f"HTTP{r.status_code}"}
        d = r.json()
        if not isinstance(d, dict):
            return {"code": "BadResponse"}
        if not _buff_ok(d):
            log(f"[buff] POST {path} 失败: code={d.get('code')} "
                f"err={str(d.get('error') or d.get('msg'))[:60]}")
        return d
    except Exception as e:  # noqa
        buff_trip(f"POST {path}: {str(e)[:60]}")
        return {"code": "Error", "error": f"{type(e).__name__}: {str(e)[:80]}"}


def buff_buy_order_preview(cfg, goods_id, price, num=1, specific="", steamid=""):
    payload = {
        "game": "csgo", "goods_id": int(goods_id), "price": price,
        "num": int(num), "specific": specific or "",
        "steamid": steamid or _buff_trade_steamid(cfg),
    }
    return _buff_post_json(
        cfg, "/market/buy_order/create/preview", payload,
        referer=f"https://buff.163.com/goods/{goods_id}?from=market")


def buff_create_buy_order(cfg, goods_id, price, num=1, specific="",
                          password="", steamid=""):
    """发布 BUFF 求购单(服务端校验最低价/1元倍数;默认选 preview 选中支付方式)。
    成功 → {status:"ok", order_id, ...}; 失败 → {status:"error", stage, code, error}"""
    steamid = steamid or _buff_trade_steamid(cfg)
    prev = buff_buy_order_preview(cfg, goods_id, price, num, specific, steamid)
    if not _buff_ok(prev):
        return {"status": "error", "stage": "preview", "code": prev.get("code"),
                "error": str(prev.get("error") or prev.get("msg") or "preview 失败")[:120]}
    pms = (prev.get("data") or {}).get("pay_methods") or []
    sel = next((p for p in pms if p.get("selected")), pms[0] if pms else None)
    if not sel:
        return {"status": "error", "stage": "preview", "error": "无可用支付方式"}
    payload = {
        "game": "csgo", "goods_id": int(goods_id), "price": price, "num": int(num),
        "pay_method": sel.get("value"),
        "passback_params": sel.get("passback_params") or "",
        "allow_tradable_cooldown": 0, "specific": specific or "",
        "password": password or "", "hide_non_epay": False,
        "steamid": steamid,
    }
    d = _buff_post_json(cfg, "/market/buy_order/create", payload,
                        referer=f"https://buff.163.com/goods/{goods_id}?from=market")
    # create 响应里的 data 已是订单对象(与 preview 的 code 判定一致)
    if not _buff_ok(d):
        return {"status": "error", "stage": "create", "code": d.get("code"),
                "error": str(d.get("error") or d.get("msg") or "create 失败")[:120]}
    data = d.get("data") or {}
    return {"status": "ok", "order_id": data.get("id") or data.get("order_id"),
            "pay_method": sel.get("value"),
            "frozen_amount": data.get("frozen_amount"), "data": data}


def buff_cancel_buy_order(cfg, order_ids):
    if isinstance(order_ids, (str, int)):
        order_ids = [order_ids]
    ids = [str(x) for x in order_ids if x]
    if not ids:
        return {"status": "error", "error": "无订单号"}
    d = _buff_post_json(
        cfg, "/market/buy_order/cancel", {"game": "csgo", "buy_orders": ids},
        referer="https://buff.163.com/market/buy_order/history?game=csgo")
    if not _buff_ok(d):
        return {"status": "error", "code": d.get("code"),
                "error": str(d.get("error") or d.get("msg") or "cancel 失败")[:120]}
    return {"status": "ok", "data": d.get("data")}


def _steam_save_cookie(new_ck, role=steam_session.ROLE_PRICE):
    """新访问令牌落盘(保留第 2 行刷新令牌) + 更新进程内值,返回 True=发生了续期"""
    if not new_ck:
        return False
    steam_session.save_access(new_ck, role=role)
    st = _STEAM_COOKIE[role]
    st["v"] = new_ck
    st["exp"] = steam_session.jwt_exp(new_ck)
    st["expired"] = False
    log(f"[steam] steamLoginSecure 已自动续期"
        f"(新过期 {steam_session.exp_text(new_ck)})")
    return True


def steam_refresh_session(cfg=None, force=True, role=steam_session.ROLE_PRICE):
    """用第 2 行 refresh token 换新 access token(兼容旧调用)。
    实现在 steam_session.refresh:ajaxrefresh → settoken,支持 steam_proxy。
    返回 True=续期成功。"""
    new_access, err = steam_session.refresh(cfg, force=force, role=role)
    st = _STEAM_COOKIE[role]
    if new_access:
        st["v"] = new_access
        st["exp"] = steam_session.jwt_exp(new_access)
        st["expired"] = False
        log(f"[steam] steamLoginSecure 已自动续期"
            f"(新过期 {steam_session.exp_text(new_access)})")
        return True
    st["expired"] = True
    log(f"[steam] 自动续期失败: {err or '未知错误'}")
    return False


def _parse_steam_dt(ds):
    """Steam pricehistory 日期解析:兼容 'Dec 23 2026 01: +0' 与 ISO 格式"""
    s = str(ds or "").strip()
    if s.endswith(" +0"):
        s = s[:-3]
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%b %d %Y %H:", "%b %d %Y %H"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.replace(tzinfo=None)
        except ValueError:
            pass
    return None


def _parse_steam_num(v):
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v or "").replace(",", "")
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    return float(m.group(0)) if m else None


_FX_LOGGED = set()


def _steam_currency_factor(prefix, suffix, cfg=None):
    """Steam pricehistory 返回币种 → CNY 换算系数。
    pricehistory 响应自带 price_prefix / price_suffix(如 '$' / '¥'):
      - ¥/￥/CNY/RMB → 1.0
      - $/USD → cfg['steam_usd_cny'] 优先;否则读 data/steam_fx.json 24h 缓存,
        过期则调 open.er-api.com 取 USD/CNY 并落盘;失败返回 None(不瞎算)
    """
    sym = (str(prefix or "") + " " + str(suffix or "")).strip()
    if not sym:
        return 1.0, "unknown"
    up = sym.upper()
    if any(x in sym for x in ("¥", "￥")) or "CNY" in up or "RMB" in up or "元" in sym:
        return 1.0, "CNY"
    if "$" in sym or "USD" in up:
        cfg = cfg or {}
        try:
            fx = float(cfg.get("steam_usd_cny") or 0)
        except (TypeError, ValueError):
            fx = 0.0
        if fx > 0:
            return fx, "USD"
        path = os.path.join(DATA_DIR, "steam_fx.json")
        try:
            with open(path, encoding="utf-8") as f:
                cache = json.load(f)
            if time.time() - float(cache.get("ts", 0)) < 86400 and cache.get("usd_cny"):
                return float(cache["usd_cny"]), "USD"
        except Exception:  # noqa
            pass
        try:
            r = requests.get("https://open.er-api.com/v6/latest/USD", timeout=5)
            rate = float((r.json().get("rates") or {}).get("CNY") or 0)
            if rate > 0:
                try:
                    with open(path, "w", encoding="utf-8") as f:
                        json.dump({"ts": time.time(), "usd_cny": rate}, f)
                except Exception:  # noqa
                    pass
                return rate, "USD"
        except Exception:  # noqa
            pass
        return None, "USD"
    return 1.0, "unknown"


def _steam_pricehistory_entries(cookie, market_hash_name, cfg=None,
                                role=steam_session.ROLE_PRICE):
    """Steam pricehistory 原始成交序列 → [(datetime, price, volume)] 升序 | None(失败)
    429 → 退避 60s 重试两次;302 → 刷新令牌续期一次并重试。
    默认使用价格观测备用账号(role=price)。"""
    st = _STEAM_COOKIE[role]
    if cookie:  # 首次调用以显式传入为准
        st["v"] = cookie
    if not cookie:
        cookie = steam_session.ensure_session(cfg, role=role)
    if not cookie:
        return None
    # 全局熔断:一次限频后本轮剩余商品直接跳过,避免每件都退避 120s 把单轮拖过任务时限
    if time.time() < _STEAM_429["until"]:
        return None
    url = (f"https://steamcommunity.com/market/pricehistory/"
           f"?appid=730&market_hash_name={quote(market_hash_name)}")
    headers = {"Accept": "application/json, text/plain, */*"}
    for attempt in range(3):
        try:
            r = steam_session.http_get(url, cfg=cfg, cookie=cookie,
                                       headers=headers, follow=False, timeout=30,
                                       role=role)
            # 续期捕获:响应携带新令牌则更新进程内值并落盘
            new_ck = r.cookies.get("steamLoginSecure")
            if new_ck and new_ck != cookie:
                _steam_save_cookie(new_ck, role=role)
                cookie = new_ck
            if r.status_code == 429:
                # 首件撞限频:只退避一次(60s),仍限则全局熔断 5 分钟;后续商品本轮不再拉
                log(f"[steam] 429 限频,退避 60s 重试({attempt + 1}/2): {market_hash_name[:30]}")
                if attempt >= 1:
                    _STEAM_429["until"] = time.time() + 300
                    log("[steam] 429 持续,本轮剩余商品跳过成交价拉取(全局熔断 5 分钟)")
                    return None
                time.sleep(60)
                continue
            if r.status_code == 302:
                if attempt == 0 and steam_refresh_session(cfg, role=role):
                    cookie = st["v"]
                    continue  # 续期成功,重试本次请求
                st["expired"] = True
                log("[steam] cookie 已失效且刷新失败,成交价列停用(需重新抓双令牌)")
                return None
            if r.status_code != 200:
                log(f"[steam] pricehistory {r.status_code}: {market_hash_name[:30]}")
                return None
            data = r.json()
            if not data.get("success"):
                return None
            break
        except Exception as e:  # noqa
            log(f"[steam] 异常: {str(e)[:60]}")
            return None
    else:
        return None
    entries = []
    for entry in data.get("prices") or []:
        if not isinstance(entry, (list, tuple)) or len(entry) < 2:
            continue
        d = _parse_steam_dt(entry[0])
        p = _parse_steam_num(entry[1])
        v = _parse_steam_num(entry[2]) if len(entry) > 2 else 1.0
        if d is None or not p or p <= 0:
            continue
        entries.append((d, float(p), float(v or 0)))
    entries.sort(key=lambda x: x[0])
    # 币种统一为 CNY(观测账号若为 USD,pricehistory 返回 '$' 价格,必须换算)
    prefix, suffix = data.get("price_prefix"), data.get("price_suffix")
    factor, cur = _steam_currency_factor(prefix, suffix, cfg)
    if factor is None:
        log(f"[steam] pricehistory 币种 {cur}({prefix!r}/{suffix!r}) 无法换算 CNY,跳过(可配 steam_usd_cny)")
        return None
    if factor != 1.0 and entries:
        key = (cur, round(factor, 4))
        if key not in _FX_LOGGED:
            _FX_LOGGED.add(key)
            log(f"[steam] pricehistory 返回币种 {cur}({prefix or ''}{suffix or ''}),"
                f"按汇率 {factor:.4f} 换算为 CNY")
        entries = [(d, p * factor, v) for d, p, v in entries]
    return entries


def _deal7_from_entries(entries, now=None):
    """近 7 日成交量加权均价(旧口径,保留用于退出评估/兼容)"""
    if not entries:
        return None
    now = now or datetime.now()
    w_sum, w_cnt = 0.0, 0.0
    for d, p, v in entries:
        if (now - d).total_seconds() > 7 * 86400:
            continue
        w_sum += p * v
        w_cnt += v
    return round(w_sum / w_cnt, 2) if w_cnt > 0 else None


def _filter_price_outliers(entries, cfg):
    """剔除异常高价日(如用低价饰品转移余额造成的畸高成交):
    某日价格 > 邻近日(±window_days 天)价格中位数 × (1+pct) 判为异常并剔除。
    邻近日不足 min_neighbors 时用其余全部交易日兜底。返回 (保留列表, 剔除列表)。"""
    window_days = int(cfg.get("steam_outlier_window_days", 7))
    pct = float(cfg.get("steam_outlier_pct", 0.5))
    min_nb = int(cfg.get("steam_outlier_min_neighbors", 2))
    if len(entries) < 3 or pct <= 0:
        return list(entries), []
    kept, removed = [], []
    for i, (dt, p, v) in enumerate(entries):
        nb = [p2 for j, (dt2, p2, _) in enumerate(entries)
              if j != i and abs((dt2 - dt).days) <= window_days]
        if len(nb) < min_nb:
            # 稀疏数据(如周度/断档):用时间上最近的若干天做参照,避免用全局中位数误判趋势
            others = sorted((abs((dt2 - dt).days), p2) for j, (dt2, p2, _) in enumerate(entries)
                            if j != i)
            nb = [p2 for _, p2 in others[:max(min_nb, 3)]]
        if len(nb) >= min_nb:
            med = statistics.median(nb)
            if med > 0 and p > med * (1 + pct):
                removed.append((dt, p, v, med))
                continue
        kept.append((dt, p, v))
    return kept, removed


def _daily_vwap_map(entries):
    """[(datetime, price, volume)] → {date: 当日成交量加权均价}"""
    acc = {}
    for dt, p, v in entries or []:
        if v is None or v <= 0 or not p or p <= 0:
            continue
        d = dt.date()
        a = acc.setdefault(d, [0.0, 0.0])
        a[0] += float(p) * float(v)
        a[1] += float(v)
    return {d: sp / sv for d, (sp, sv) in acc.items() if sv > 0}


def detect_recent_spike_vwap(daily, now, cfg=None):
    """基于日 VWAP 序列检测近期尖峰及其回落基准(纯函数,便于单测):
      - 近 steam_spike_recent_days(默认14)天内,出现连续 >=steam_spike_min_days(默认2)
        个交易日的日 VWAP >= 前 steam_spike_base_days(默认30)日基线中位数 × (1+steam_spike_pct)
      - 且最新交易日已回落到阈值以下(确认尖峰已结束/正在回落;持续高位按重估对待)
      - spike_base = 基线中位数 × (1+steam_spike_exit_tolerance, 默认0.20),
        作为退出估值的上限(2026-12-24 回测:尖峰后 7 天价格中位仍高于尖峰前基线
        17~23%, 原 ×1.05 过度保守;主要防线是剔除尖峰日成交本身)
    返回 {spike, days(set[date]), baseline, peak, rise_pct, spike_base}
    """
    out = {"spike": False, "days": set(), "baseline": None,
           "peak": None, "rise_pct": None, "spike_base": None}
    cfg = cfg or {}
    if not daily:
        return out
    pct = float(cfg.get("steam_spike_pct", 0.15))
    recent_days = int(cfg.get("steam_spike_recent_days", 14))
    base_days = int(cfg.get("steam_spike_base_days", 30))
    min_days = int(cfg.get("steam_spike_min_days", 2))
    tol = float(cfg.get("steam_spike_exit_tolerance", 0.20))
    if pct <= 0 or recent_days <= 0 or base_days <= 0 or min_days <= 0:
        return out
    today = now.date()
    recent_start = today - timedelta(days=recent_days)
    base_start = recent_start - timedelta(days=base_days)
    base_vals = sorted(p for d, p in daily.items() if base_start <= d < recent_start)
    if len(base_vals) < 3:
        # 基线成交日太少:退到近 90 天内、尖峰窗口之前的所有成交日兜底
        base_vals = sorted(p for d, p in daily.items()
                           if today - timedelta(days=90) <= d < recent_start)
    if len(base_vals) < 3:
        return out
    baseline = statistics.median(base_vals)
    if baseline <= 0:
        return out
    threshold = baseline * (1.0 + pct)
    recent = sorted((d, p) for d, p in daily.items() if d >= recent_start)
    if not recent:
        return out
    # 尖峰必须已回落:最新成交日低于阈值(否则可能是持续重估,不强行归为尖峰)
    if recent[-1][1] >= threshold - 1e-9:
        return out
    clusters, cur = [], []
    for d, p in recent:
        if p >= threshold - 1e-9:
            if cur and (d - cur[-1]).days > 2:
                clusters.append(cur)
                cur = [d]
            else:
                cur.append(d)
        elif cur:
            clusters.append(cur)
            cur = []
    if cur:
        clusters.append(cur)
    days = set()
    for c in clusters:
        if len(c) >= min_days:
            days.update(c)
    if not days:
        return out
    peak = max(daily[d] for d in days)
    out.update({
        "spike": True,
        "days": days,
        "baseline": round(baseline, 2),
        "peak": round(peak, 2),
        "rise_pct": round((peak / baseline - 1.0) * 100.0, 1),
        "spike_base": round(baseline * (1.0 + tol), 2),
    })
    return out


def steam_metrics_from_entries(entries, cfg=None, now=None):
    """新 Steam 价格口径(纯函数,便于单测):
      - 先剔除异常高价日(余额转移等导致的畸高记录)
      - 当前 Steam 价 = 最近 steam_trades_window(默认100) 笔成交均价,
        但只回看最近 steam_price_max_lookback_days(默认14) 天;
        近期成交不足 steam_min_price_trades(默认20) 笔 → 判为数据不足(流动性太差)
      - 若成交量集中在较早日期,按平均成交时点 age 用周跌幅回推当前价(消除滞后高估)
      - 周跌幅 = 最近 steam_decay_weeks(默认10) 个完整周的周均价平均环比跌幅
        (正=下跌,负涨幅按 0;剔除上市最初 steam_launch_exclude_weeks 周;上限 steam_decay_cap_pct)
      - 预测一周后退出价 = 当前价 × (1 - 周跌幅)
      - 近期尖峰(现价计算窗口内的短时急涨且已回落)按日 VWAP 识别:
        尖峰日成交不参与当前 100 笔均价(往前补足正常成交日),
        并输出 spike_base(尖峰前基线×(1+容忍)) 供决策层压低退出价
      - 上市不满 steam_min_listed_weeks(默认10) 周 → eligible=False(new_listing)
    entries: [(datetime, price, volume)] 升序
    """
    cfg = cfg or {}
    now = now or datetime.now()
    trades_window = int(cfg.get("steam_trades_window", 100))
    decay_weeks = int(cfg.get("steam_decay_weeks", 10))
    min_listed_weeks = float(cfg.get("steam_min_listed_weeks", 10))
    launch_exclude = int(cfg.get("steam_launch_exclude_weeks", 2))
    decay_cap = float(cfg.get("steam_decay_cap_pct", 10.0)) / 100.0
    min_decay_weeks = int(cfg.get("steam_min_decay_weeks", 4))
    max_lookback_days = float(cfg.get("steam_price_max_lookback_days", 14))
    min_price_trades = int(cfg.get("steam_min_price_trades", 20))
    lag_adjust = bool(cfg.get("steam_price_lag_adjust", True))
    out = {
        "steam_price_now": None, "steam_price_raw": None,
        "trades_used": 0, "trades_window": trades_window,
        "steam_avg_trade_age_days": None,
        "steam_weekly_decay": None, "steam_weekly_decay_pct": None,
        "decay_weeks_used": 0, "steam_pred7": None,
        "listed_weeks": None, "first_sale_date": None,
        "eligible": False, "reason": "", "deal7": None,
        "weekly_returns": [], "steam_outliers_removed": 0,
        "spike": False, "spike_days": [], "spike_baseline": None,
        "spike_base": None, "spike_rise": None,
        "spike_excluded_trades": 0,
    }
    entries = [(d, float(p), float(v)) for d, p, v in (entries or [])
               if d is not None and p and float(p) > 0]
    entries.sort(key=lambda x: x[0])
    if not entries:
        out["reason"] = "steam_history_empty"
        return out
    out["deal7"] = _deal7_from_entries(entries, now)
    first_dt = entries[0][0]
    listed_days = max(0.0, (now - first_dt).total_seconds() / 86400.0)
    out["listed_weeks"] = round(listed_days / 7.0, 1)
    out["first_sale_date"] = first_dt.date().isoformat()

    # 0) 异常高价日过滤(余额转移等畸高记录)
    filtered, removed = _filter_price_outliers(entries, cfg)
    out["steam_outliers_removed"] = len(removed)
    if not filtered:
        filtered = entries

    # 0.5) 近期尖峰识别(如 12-13~12-18 的短时急涨):尖峰日成交不计入当前 100 笔均价,
    # 同时给出回落基准 spike_base,避免用尖峰推高的均价/预期收益做决策
    daily_map = _daily_vwap_map(filtered)
    sp = detect_recent_spike_vwap(daily_map, now, cfg)
    if sp["spike"]:
        out["spike"] = True
        out["spike_days"] = sorted(d.isoformat() for d in sp["days"])
        out["spike_baseline"] = sp["baseline"]
        out["spike_base"] = sp["spike_base"]
        out["spike_rise"] = sp["rise_pct"]
        if bool(cfg.get("steam_spike_exclude", True)):
            spike_days = sp["days"]
            kept = [e for e in filtered if e[0].date() not in spike_days]
            if kept:
                out["spike_excluded_trades"] = int(round(
                    sum(e[2] for e in filtered) - sum(e[2] for e in kept)))
                avg_entries = kept
            else:
                avg_entries = filtered
        else:
            avg_entries = filtered
    else:
        avg_entries = filtered
    if sp["spike"]:
        out["deal7"] = _deal7_from_entries(avg_entries, now)

    # 1) 周均价序列(只用已结束的自然周,避免当周不完整;剔除上市初期异常周)
    buckets = {}
    for dt, p, v in filtered:
        if v <= 0:
            continue
        d = dt.date()
        ws = d - timedelta(days=d.weekday())
        acc = buckets.setdefault(ws, [0.0, 0.0])
        acc[0] += p * v
        acc[1] += v
    current_ws = now.date() - timedelta(days=now.weekday())
    first_ws = first_dt.date() - timedelta(days=first_dt.date().weekday())
    weeks = sorted(
        (ws, sp / sv) for ws, (sp, sv) in buckets.items()
        if sv > 0 and ws < current_ws
        and (ws - first_ws).days // 7 >= launch_exclude
    )
    returns = []
    for i in range(1, len(weeks)):
        ws_prev, p_prev = weeks[i - 1]
        ws, p = weeks[i]
        if (ws - ws_prev).days == 7 and p_prev > 0:
            returns.append((ws, p / p_prev - 1.0))
    if len(returns) >= min_decay_weeks:
        used_ret = returns[-decay_weeks:]
        mean_ret = statistics.mean(r for _, r in used_ret)
        decay = max(0.0, min(-mean_ret, decay_cap))
        out["steam_weekly_decay"] = round(decay, 5)
        out["steam_weekly_decay_pct"] = round(decay * 100, 3)
        out["decay_weeks_used"] = len(used_ret)
        out["weekly_returns"] = [round(r, 5) for _, r in used_ret]

    # 2) 当前价:最近 N 笔成交均价(限定回看天数) + 按平均成交时点做跌幅校正
    remaining = trades_window
    w_sum = 0.0
    age_sum = 0.0
    used = 0
    cutoff = now - timedelta(days=max_lookback_days)
    for dt, p, v in reversed(avg_entries):
        if v <= 0 or dt < cutoff:
            continue
        take = min(v, remaining)
        if take <= 0:
            break
        age_days = max(0.0, (now - dt).total_seconds() / 86400.0)
        w_sum += p * take
        age_sum += age_days * take
        used += take
        remaining -= take
        if remaining <= 0:
            break
    out["trades_used"] = int(round(used))
    if used > 0:
        raw_now = w_sum / used
        avg_age = age_sum / used
        out["steam_price_raw"] = round(raw_now, 2)
        out["steam_avg_trade_age_days"] = round(avg_age, 2)
        if used >= min_price_trades:
            decay_v = out["steam_weekly_decay"]
            if lag_adjust and decay_v and avg_age > 0:
                # 均价滞后修正:把过去 avg_age 天的下跌折算回当前时点
                raw_now *= max(0.5, 1.0 - decay_v * (avg_age / 7.0))
            out["steam_price_now"] = round(raw_now, 2)

    if out["steam_price_now"] and out["steam_weekly_decay"] is not None:
        out["steam_pred7"] = round(out["steam_price_now"] * (1 - out["steam_weekly_decay"]), 2)

    # 3) 资格判定
    if out["listed_weeks"] < min_listed_weeks:
        out["reason"] = "new_listing"
    elif used < min_price_trades:
        out["reason"] = "insufficient_recent_trades"
    elif out["steam_price_now"] is None:
        out["reason"] = "no_trades"
    elif out["steam_weekly_decay"] is None or not out["steam_pred7"]:
        out["reason"] = "insufficient_decay_weeks"
    else:
        out["eligible"] = True
    return out


def steam_price_metrics(cookie, market_hash_name, cfg=None,
                        role=steam_session.ROLE_PRICE, now=None):
    """拉取 Steam pricehistory 并计算新口径指标 + 形态/尖峰信号(来自同一份官方历史);
    抓取失败返回 None。不再依赖 csqaq 的 Steam 曲线。"""
    entries = _steam_pricehistory_entries(cookie, market_hash_name, cfg=cfg,
                                          role=role)
    if entries is None:
        return None
    m = steam_metrics_from_entries(entries, cfg=cfg, now=now)
    try:
        pairs = [(d, p) for d, p, _ in entries if p and p > 0]
        if pairs:
            cutoff = pairs[-1][0] - timedelta(days=int((cfg or {}).get("decay_window_days", 180)))
            pairs180 = [(d, p) for d, p in pairs if d >= cutoff]
            tail30 = [(d, p) for d, p in pairs180 if (pairs[-1][0] - d).days <= 30]
            m["curve"] = classify_curve(tail30 or pairs180, steam_now=m.get("steam_price_now"))
            tr = trend_signal(pairs180, cfg or {}) or {}
            if m.get("spike"):
                tr["spike"] = True
                tr["spike_base"] = m.get("spike_base")
                tr["spike_rise"] = m.get("spike_rise")
                tr["med_long"] = m.get("spike_baseline")
                tr["spike_days"] = m.get("spike_days") or []
            m["trend"] = tr
    except Exception:  # noqa
        pass
    if "trend" not in m:
        m["trend"] = {"weekly_decay": None, "spike": bool(m.get("spike")),
                      "spike_base": m.get("spike_base"),
                      "spike_rise": m.get("spike_rise"),
                      "spike_days": m.get("spike_days") or []}
    return m


def steam_pricehistory(cookie, market_hash_name, cfg=None,
                       role=steam_session.ROLE_PRICE):
    """兼容旧调用:近7日成交量加权均价 deal7;无数据返回 None"""
    entries = _steam_pricehistory_entries(cookie, market_hash_name, cfg=cfg,
                                          role=role)
    if not entries:
        return None
    return _deal7_from_entries(entries)


def _to_float(v):
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace("¥", "").strip())
    except (TypeError, ValueError):
        return None


def yyyp_bid_now(cfg, good_id):
    """UUYP 求购买一(实时/近端):csqaq buy_price 曲线最新点,失败返回 None"""
    if not good_id:
        return None
    try:
        r = csqaq_post(cfg, "/info/chart", {
            "good_id": good_id, "key": "buy_price", "platform": 2,
            "period": "7", "style": "all_style"})
        d = r.get("data") or {}
        for v in reversed(d.get("main_data") or []):
            if v is not None:
                f = _to_float(v)
                if f and f > 0:
                    return round(f, 2)
    except Exception:  # noqa
        pass
    return None


def apply_steam_pricing(cfg, verified, cookie, log_fn=None):
    """为实时确认候选计算新 Steam 价格口径并补齐求购买一:
      1) Steam 最近 N 笔成交均价 + 最近 M 周平均跌幅 → 预测一周后退出价
      2) 用预测退出价算卖一/求购买一比值(见 invest_decision.enrich_candidate)
      3) 通过筛选线的候选再实时查求购买一(UUYP: csqaq buy_price; BUFF: 求购簿)
    原地修改 verified,返回它。未取到指标(本轮限量/失败)的候选不标记冷却,
    下一轮可重试。"""
    _log = log_fn or globals()["log"]
    max_n = int(cfg.get("steam_metrics_max_per_round",
                        cfg.get("deal7_max_per_round", 12)))
    order = sorted(verified, key=lambda x: (x.get("fresh_ratio")
                                            if x.get("fresh_ratio") is not None else 9.9))
    # 价格越界(最低/最高价)直接跳过 Steam 历史请求,节省请求配额
    min_p = float(cfg.get("min_price", 10))
    max_p = float(cfg.get("buy_max_item_price", 100))
    eligible_order = []
    for c in order:
        ask = c.get("fresh_ask")
        if ask is not None and (ask < min_p - 1e-9 or ask > max_p + 1e-9):
            c["steam_metrics_missing"] = "price_out_of_range"
            continue
        eligible_order.append(c)
    order = eligible_order
    fetched = 0
    for i, c in enumerate(order):
        if i >= max_n:
            c["steam_metrics_missing"] = "round_limit"
            continue
        if not cookie:
            c["steam_metrics_missing"] = "no_cookie"
            continue
        if time.time() < _STEAM_429["until"]:
            c["steam_metrics_missing"] = "fetch_failed"
            continue
        m = steam_price_metrics(cookie if i == 0 else None, c["name"], cfg=cfg)
        if m is None:
            c["steam_metrics_missing"] = "fetch_failed"
            if time.time() < _STEAM_429["until"]:
                continue
            time.sleep(float(cfg.get("steam_history_sleep", 5)))
            continue
        time.sleep(float(cfg.get("steam_history_sleep", 5)))
        fetched += 1
        c["steam_metrics"] = m
        c["steam_price_now"] = m.get("steam_price_now")
        c["steam_weekly_decay"] = m.get("steam_weekly_decay")
        c["steam_pred7"] = m.get("steam_pred7")
        c["listed_weeks"] = m.get("listed_weeks")
        c["steam_trades_used"] = m.get("trades_used")
        c["steam_decay_weeks_used"] = m.get("decay_weeks_used")
        c["steam_metrics_reason"] = m.get("reason")
        c["steam_price_raw"] = m.get("steam_price_raw")
        c["steam_avg_trade_age_days"] = m.get("steam_avg_trade_age_days")
        c["steam_outliers_removed"] = m.get("steam_outliers_removed")
        c["steam_spike"] = bool(m.get("spike"))
        c["steam_spike_days"] = m.get("spike_days") or []
        c["steam_spike_base"] = m.get("spike_base")
        c["steam_spike_excluded_trades"] = m.get("spike_excluded_trades")
        c["deal7"] = m.get("deal7")
        if m.get("trend") is not None:
            c["trend"] = m["trend"]
        c["spike"] = bool(m.get("spike") or (c.get("trend") or {}).get("spike"))
        if c["spike"] and not (c.get("trend") or {}).get("spike_base") and m.get("spike_base"):
            c.setdefault("trend", {})["spike_base"] = m.get("spike_base")
        if m.get("curve") is not None:
            c["curve"] = m["curve"]
        if m.get("reason"):
            c["steam_ineligible_reason"] = m.get("reason")
    if fetched:
        win = cfg.get("steam_trades_window", 100)
        wks = cfg.get("steam_decay_weeks", 10)
        _log(f"Steam 价格观测: {fetched}/{len(order)} 件(近{win}笔成交/近{wks}周跌幅)")
    elif not cookie:
        _log("Steam 价格观测: 未配置 cookie,无法计算预测退出价")
    elif any(c.get("steam_metrics_missing") == "fetch_failed" for c in order):
        _log("Steam 价格观测: 本轮未取到历史数据(限频/失败)")

    try:
        import invest_decision as idec
    except Exception:  # noqa
        idec = None
    min_weeks = float(cfg.get("steam_min_listed_weeks", 10))
    # 先按 Steam 预测退出价算一遍比值(此时买一还是快照),后面的 goodId 补查/实时买一
    # 查询依赖 ratio_ask 判断是否在筛选带内(此前漏了这一步导致 smis 候选永远查不到 goodId)
    if idec:
        for c in verified:
            idec.enrich_candidate(c, cfg)
    # smis 来源候选没有 csqaq goodId;仅对 UUYP 筛选带内(需实时买一)的候选按名查一次 goodId
    need_good = []
    for c in verified:
        ra0 = c.get("ratio_ask")
        lw0 = c.get("listed_weeks")
        if ra0 is None:
            continue
        if lw0 is not None and lw0 < min_weeks:
            continue
        if (c.get("venue") or "UUYP").upper() == "BUFF" or c.get("csqaq_id"):
            continue
        if c.get("template_id"):
            continue  # 有 UUYP template_id 的直接用真实求购订单簿查买一,无需 csqaq goodId
        if idec:
            t0 = idec.target_ratio_for_price(c.get("fresh_ask"), cfg)
            am0 = idec.ask_screen_max(c.get("fresh_ask"), cfg)
        else:
            t0 = float(cfg.get("buy_target_ratio", 0.75))
            am0 = t0 + float(cfg.get("buy_ask_tolerance", 0.10))
        if t0 < ra0 <= am0:
            need_good.append(c.get("name"))
    if need_good:
        try:
            id_map = csqaq_good_ids(cfg, need_good)
            for c in verified:
                if not c.get("csqaq_id") and c.get("name") in id_map:
                    c["csqaq_id"] = id_map[c["name"]]
        except Exception as e:  # noqa
            _log(f"[csqaq] goodId 补查失败(用 smis 快照买一兜底): {str(e)[:60]}")
    for c in verified:
        if idec:
            idec.enrich_candidate(c, cfg)
        ra = c.get("ratio_ask")
        lw = c.get("listed_weeks")
        if idec:
            target = idec.target_ratio_for_price(c.get("fresh_ask"), cfg)
            ask_max = idec.ask_screen_max(c.get("fresh_ask"), cfg)
        else:
            target = float(cfg.get("buy_target_ratio", 0.75))
            ask_max = target + float(cfg.get("buy_ask_tolerance", 0.10))
        if ra is None or ra > ask_max:
            continue
        if lw is not None and lw < min_weeks:
            continue
        venue = (c.get("venue") or "UUYP").upper()
        snap_bid = _to_float(c.get("buff_buy") if venue == "BUFF" else c.get("yyyp_buy"))
        if ra <= target + 1e-9:
            # 卖一已 ≤0.75 → 直接买卖一,无需实时查求购;仅留快照买一作观测
            c["bid_price"] = snap_bid
            c["bid_source"] = "snapshot" if snap_bid is not None else None
            if idec:
                idec.enrich_candidate(c, cfg)
            continue
        # 0.75~0.85 筛选带内:实时查求购买一,判断挂 0.75 能否成为买一
        bid, src = None, None
        if venue == "BUFF":
            bid = buff_buy_orders(cfg, c.get("buff_id"))
            if bid is not None:
                src = "realtime"
            else:
                bid = snap_bid
                src = "snapshot" if bid is not None else None
        else:
            bid = uuyp_order_book_best_bid(cfg, c.get("template_id"))
            if bid is None and c.get("csqaq_id"):
                bid = yyyp_bid_now(cfg, c.get("csqaq_id"))
                time.sleep(1.2)
            if bid is not None:
                src = "realtime"
            else:
                bid = snap_bid
                src = "snapshot" if bid is not None else None
        c["bid_price"] = bid
        c["bid_source"] = src
        if idec:
            idec.enrich_candidate(c, cfg)
    return verified


def run_once(cfg, uu, pages=8, max_verify=20, cooldown_hours=24):
    """供 10 分钟调度调用的轻量扫描:冷却去重后只验新面孔,返回实时确认标的列表
    (与 main() 共用扫描/验证/分类逻辑,冷却状态文件共用)"""
    cfg.setdefault("ratio_max", 0.70)
    cfg.setdefault("min_price", 10)
    cfg.setdefault("min_turnover", 10)
    raw_rows = []
    cands, scanned = scan_candidates(cfg, pages, collect=raw_rows.extend)
    # 价格观测层:复用本轮扫描原始行落库(按 obs_interval_min 节流,零额外请求)
    try:
        import price_obs
        n_obs = price_obs.record_scan_rows(cfg, raw_rows)
        if n_obs:
            log(f"价格观测: 快照落库 {n_obs} 条")
    except Exception as e:  # noqa
        log(f"价格观测异常: {str(e)[:80]}")
    if not cands:
        if cfg.get("decision_enable", True):
            try:
                import invest_decision
                invest_decision.update_forward_outcomes(cfg)
            except Exception as e:  # noqa
                log(f"前瞻结果更新异常: {str(e)[:80]}")
        return []
    cands.sort(key=lambda x: x["ratio"])

    state_p = os.path.join(HERE, "auto_buy_state.json")
    state = {}
    if os.path.exists(state_p):
        with open(state_p, encoding="utf-8") as f:
            state = json.load(f)
    now_ts = time.time()

    prefilter_max = float(cfg.get("prefilter_ratio_max", 1.0))
    verified = []
    for c in cands[:max_verify]:
        tid = c["template_id"]
        last = state.get("t_" + tid)
        if last and now_ts - last.get("ts", 0) < cooldown_hours * 3600:
            continue
        if c.get("venue") == "BUFF":
            rt = buff_sell_order(cfg, c.get("buff_id"))  # BUFF 实时挂单簿(需 buff_cookie.txt)
            if rt:
                c["fresh_ask"] = rt[0]
                c["qty"] = min(rt[1], cfg.get("buy_max_per_item", 3) or rt[1])
                c["fresh_ratio"] = round(c["fresh_ask"] / (c["steam_sell"] * NET), 3)
                c["ask_levels"] = [c["fresh_ask"]]
                c["snap"] = False
                ok = c["fresh_ratio"] <= prefilter_max
            else:
                # cookie 缺失/接口失败 → csqaq 快照兜底(标 ≈)
                c["fresh_ask"], c["fresh_ratio"] = c["buff_sell"], c["snap_ratio_buff"]
                c["snap"], c["qty"], ok = True, 1, True
                c["ask_levels"] = [c["fresh_ask"]]
            if ok:
                verified.append(c)
            time.sleep(2)
            continue
        ok, fresh_ask, fresh_ratio, qty = verify_fresh(uu, c, cfg)
        c["fresh_ask"], c["fresh_ratio"], c["qty"] = fresh_ask, fresh_ratio, qty
        c.setdefault("snap", False)
        if ok:
            verified.append(c)
        time.sleep(2.5)

    # 形态/尖峰默认值;apply_steam_pricing 会用同一份 Steam 官方历史补全(不再调 csqaq 曲线)
    for c in verified:
        c["curve"] = {"cls": "数据不足", "jump_pct": None, "days": None, "detail": ""}
        c["trend"] = {"weekly_decay": None, "spike": False, "spike_base": None}

    cookie = steam_cookie(cfg)  # 价格观测备用账号;steam_cookie 内按需续期
    # 新 Steam 价格口径:近 N 笔成交均价 + 近 M 周平均跌幅 → 预测一周后退出价;
    # 并补齐筛选线内候选的求购买一、用预测退出价计算最终比值/目标求购价
    apply_steam_pricing(cfg, verified, cookie, log_fn=log)
    # 冷却状态:仅对成功取到 Steam 历史指标的候选标记(限量/失败的下轮重试)
    for c in verified:
        if c.get("steam_metrics") is not None:
            state["t_" + c["template_id"]] = {
                "ts": now_ts, "ratio": c.get("ratio_ask") or c.get("fresh_ratio")}
    with open(state_p, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    for c in verified:
        c.setdefault("deal7", None)
    # 价格观测信号 + 投资决策(规则引擎/护栏/决策日志;所有候选含放行与未放行都留痕)
    try:
        import price_obs
        price_obs.record_signals(cfg, verified)
    except Exception as e:  # noqa
        log(f"价格观测(信号)异常: {str(e)[:80]}")
    if cfg.get("decision_enable", True):
        try:
            import invest_decision
            invest_decision.process_candidates(cfg, verified, log_fn=log)
        except Exception as e:  # noqa
            log(f"投资决策异常: {str(e)[:80]}")
    # 决策层硬拦截(新品/筛选线/买一过高/冷却/熔断/预算/仓位上限等)不推送,但已在上方决策日志留痕
    if cfg.get("decision_enable", True) and cfg.get("decision_filter_enable", True):
        rejected = [c for c in verified
                    if (c.get("decision") or {}).get("action") == "REJECT"]
        if rejected:
            for c in rejected:
                log(f"决策拦截 {c.get('name', '')[:36]}: "
                    f"{(c.get('decision') or {}).get('text', '')[:100]}")
            verified = [c for c in verified
                        if (c.get("decision") or {}).get("action") != "REJECT"]
    # cookie 失效且刷新也失败 → 微信推送提醒(每轮失效期只提醒一次,续期成功自动解除)
    price_role = steam_session.ROLE_PRICE
    if cookie and _STEAM_COOKIE[price_role].get("expired") \
            and not state.get("steam_cookie_expired"):
        state["steam_cookie_expired"] = True
        try:
            from watcher_inv import notify
            price_name = os.path.basename(steam_session.cookie_file(price_role))
            notify(cfg, "Steam 会话无法自动续期",
                   f"成交价7列已停用: "
                   f"{steam_session.last_error(price_role) or '未知错误'}\n"
                   f"请重新抓取两个 cookie 覆盖保存到 data/{price_name}:\n"
                   "第1行=steamLoginSecure(steamcommunity域)\n"
                   "第2行=steamRefresh_steam(login.steampowered.com域)\n"
                   "或运行 python tools/probes/steam_cookie_from_chrome.py --role price\n"
                   "   / python tools/probes/steam_qr_login.py --role price\n"
                   "(价格观测用备用账号;交易主账号保存在 data/steam_cookie.txt)")
        except Exception:  # noqa
            pass
    if not _STEAM_COOKIE[price_role].get("expired"):
        state.pop("steam_cookie_expired", None)
    if cfg.get("decision_enable", True):
        try:
            import invest_decision
            invest_decision.update_forward_outcomes(cfg)
        except Exception as e:  # noqa
            log(f"前瞻结果更新异常: {str(e)[:80]}")
    return verified


def build_buy_order_plan(candidates, cfg=None):
    """把决策后的 BUY/BID 候选转成 UUYP 求购单执行计划:
      BUY(卖一已达目标折扣) → 贴卖一挂求购单(价格=实时卖一)
      BID(筛选带内)        → 挂目标折扣限价求购单(成为买一)
    两者都走 publish_purchase_order(求购单),不需要「立即购买」接口。"""
    plan = []
    for c in candidates or []:
        d = c.get("decision") or {}
        act = d.get("action")
        if act not in ("BUY", "BID"):
            continue
        if act == "BID":
            price = d.get("order_price") or c.get("bid_target_price")
            route = "挂求购"
        else:
            price = d.get("fresh_ask") or c.get("fresh_ask")
            route = "贴卖一挂求购"
        try:
            price = float(price)
        except (TypeError, ValueError):
            continue
        # 求购单与卖一价格颗粒度不同(实测买一为 0.1 倍数):向下取到合法步长。
        # 贴卖一(BUY)要求严格低于卖一(避免平台"求购价高于/等于在售"二次确认),
        # 卖一本身合法(如15.0)就再减一个步长→14.9;非步长(如13.64)→13.6。
        venue = (c.get("venue") or "UUYP").upper()
        step_key = "buff_buy_price_step" if venue == "BUFF" else "uuyp_buy_price_step"
        step = float((cfg or {}).get(step_key, (cfg or {}).get("uuyp_buy_price_step", 0.1)) or 0)
        if act == "BUY":
            ask = price
            if step > 0:
                price = math.floor(price / step + 1e-9) * step
                if price >= ask - 1e-9:
                    price = price - step
            else:
                price = price - 0.01
        else:
            if step > 0:
                price = math.floor(price / step + 1e-9) * step
        price = round(price, 2)
        if price <= 0:
            continue
        min_price = float((cfg or {}).get("min_price", 10))
        if price < min_price - 1e-9:
            continue
        qty = max(1, int(d.get("qty") or 1))
        buff_id = c.get("buff_id")
        if venue == "BUFF" and not buff_id:
            continue
        plan.append({
            "name": c.get("name") or "",
            "cn_name": c.get("cn_name") or c.get("name") or "",
            "template_id": c.get("template_id"),
            "buff_id": buff_id,
            "action": act, "route": route,
            "price": price, "qty": qty,
            "venue": venue,
        })
    return plan


def auto_place_buy_orders(cfg, uu, candidates, log_fn=None, notify_fn=None):
    """调度自动挂单:把本轮 BUY/BID 决策转成 UUYP 求购单并提交(不再人工确认)。
    - 已有同品种求购中订单 → 跳过(避免重复挂单)
    - 受 max_open_orders / max_frozen 冻结上限约束
    - notify_only 只约束卖侧资产操作;买侧由 buy_auto_place_enable 控制(默认开)
    返回 {attempted, placed, skipped, failed, plan}"""
    _log = log_fn or log
    plan = build_buy_order_plan(candidates, cfg)
    summary = {"attempted": 0, "placed": 0, "skipped": 0, "failed": 0, "plan": []}
    if not plan:
        return summary
    if not cfg.get("buy_auto_place_enable", True):
        _log("求购自动挂单已关闭(buy_auto_place_enable=false)")
        return summary
    active_tids, active_names, frozen = set(), set(), 0.0
    active_buff_ids, active_buff_names = set(), set()
    try:
        import order_monitor as om
        existing = om.list_active_orders(uu, log_fn=_log)
        for o in existing:
            if o.get("template_id"):
                active_tids.add(str(o["template_id"]))
            if o.get("name"):
                active_names.add(o["name"])
            frozen += float(o.get("price") or 0) * int(o.get("qty") or 0)
    except Exception as e:  # noqa
        _log(f"[auto_buy] 读取现有 UUYP 求购单失败(按无挂单处理): {str(e)[:60]}")
    if cfg.get("buy_auto_place_buff_enable", True):
        try:
            import order_monitor as om
            b_existing = om.list_active_buff_orders(cfg, log_fn=_log)
            for o in b_existing:
                if o.get("buff_id"):
                    active_buff_ids.add(str(o["buff_id"]))
                if o.get("cn_name"):
                    active_buff_names.add(o["cn_name"])
                frozen += float(o.get("price") or 0) * int(o.get("qty") or 0)
        except Exception as e:  # noqa
            _log(f"[auto_buy] 读取现有 BUFF 求购单失败(按无挂单处理): {str(e)[:60]}")
    max_open = int(cfg.get("max_open_orders", 50))
    max_frozen = float(cfg.get("max_frozen", 1500))
    open_n = (len(active_tids) + len(active_names)
              + len(active_buff_ids) + len(active_buff_names))
    results = []
    for p in plan:
        tid = str(p.get("template_id") or "")
        venue = (p.get("venue") or "UUYP").upper()
        buff_id = str(p.get("buff_id") or "")
        if venue == "BUFF":
            if (buff_id and buff_id in active_buff_ids) or p["name"] in active_buff_names:
                summary["skipped"] += 1
                _log(f"[auto_buy] 跳过(已有同品种 BUFF 求购单): {p['name'][:36]}")
                continue
        elif tid and tid in active_tids or p["name"] in active_names:
            summary["skipped"] += 1
            _log(f"[auto_buy] 跳过(已有同品种求购单): {p['name'][:36]}")
            continue
        if open_n >= max_open:
            summary["skipped"] += 1
            _log(f"[auto_buy] 跳过(挂单数达上限 {max_open}): {p['name'][:36]}")
            continue
        cost = p["price"] * p["qty"]
        if max_frozen > 0 and frozen + cost > max_frozen:
            summary["skipped"] += 1
            _log(f"[auto_buy] 跳过(冻结余额上限 ¥{max_frozen:g},已冻 ¥{frozen:.2f}): {p['name'][:36]}")
            continue
        if cfg.get("buy_auto_place_live_check", True):
            best_bid, _book = live_order_book_best_bid(
                cfg, venue, template_id=p.get("template_id"), buff_id=p.get("buff_id"))
            if best_bid is not None and best_bid >= p["price"] - 1e-9:
                summary["skipped"] += 1
                _log(f"[auto_buy] 跳过(挂单前复核:当前买一 ¥{best_bid:.2f} ≥ "
                     f"目标价 ¥{p['price']:.2f},挂单无法成为买一): {p['name'][:36]}")
                continue
            if best_bid is None:
                _log(f"[auto_buy] 挂单前复核:未取到 {venue} 求购订单簿,沿用扫描结果: {p['name'][:30]}")
        summary["attempted"] += 1
        try:
            if venue == "BUFF":
                r = buff_create_buy_order(cfg, int(buff_id), p["price"], p["qty"])
                ok = isinstance(r, dict) and r.get("status") == "ok"
            else:
                r = uu.publish_purchase_order(
                    int(p["template_id"]), p["name"], p["cn_name"],
                    p["price"], p["qty"])
                ok = isinstance(r, dict) and (
                    r.get("Code") in (0, "0", 200) or r.get("code") in (0, "0", 200))
        except Exception as e:  # noqa
            r, ok = {"error": str(e)[:100]}, False
        if ok:
            summary["placed"] += 1
            frozen += cost
            open_n += 1
            if venue == "BUFF":
                active_buff_ids.add(buff_id)
                active_buff_names.add(p["name"])
            else:
                active_tids.add(tid)
                active_names.add(p["name"])
            _log(f"[auto_buy] 已挂求购[{venue}] {p['route']} {p['name'][:36]} "
                 f"@{p['price']} ×{p['qty']}: OK")
            results.append(f"✅ [{venue}] {p['route']} {p['name']} @¥{p['price']} ×{p['qty']}")
        else:
            summary["failed"] += 1
            _log(f"[auto_buy] 挂求购失败[{venue}] {p['name'][:36]} @{p['price']} ×{p['qty']}: "
                 f"{str(r)[:100]}")
            results.append(f"❌ [{venue}] {p['route']} {p['name']} @¥{p['price']} ×{p['qty']}: "
                           f"{str(r)[:80]}")
        summary["plan"].append(p)
        time.sleep(2)
    if notify_fn and results:
        try:
            notify_fn(cfg, "求购单已自动挂出",
                      "\n".join(results) +
                      f"\n成功 {summary['placed']} / 失败 {summary['failed']} / "
                      f"跳过 {summary['skipped']}")
        except Exception:  # noqa
            pass
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["scan"], nargs="?", default="scan")
    ap.add_argument("--pages", type=int, default=8)
    ap.add_argument("--mode", choices=["report", "qiugou"], default="report")
    ap.add_argument("--yes", action="store_true", help="跳过确认")
    ap.add_argument("--max-verify", type=int, default=20)
    ap.add_argument("--cooldown-hours", type=int, default=24)
    args = ap.parse_args()

    cfg = load_cfg()
    cfg.setdefault("ratio_max", 0.70)
    cfg.setdefault("min_price", 10)
    cfg.setdefault("min_turnover", 10)

    sync_uu_token_from_chrome(cfg)
    if not check_uu_token(cfg):
        log("UUYP 令牌已失效/过期，收购扫描中止（请在 Chrome 重新登录 youpin898.com）")
        return
    try:
        uu = UUClient(cfg["uu_token"], cfg.get("uu_device_token", ""))
    except UUTokenExpired as e:
        alert_uu_token_invalid(cfg, str(e))
        log(f"UUYP 令牌失效: {str(e)[:100]}")
        return
    cookie = steam_cookie(cfg)
    log(f"== 收购扫描开始 (pages={args.pages}, mode={args.mode}) =="
        + (" [Steam价格观测: 开启]" if cookie else " [Steam价格观测: 未配置cookie,跳过]"))

    raw_rows = []
    cands, scanned = scan_candidates(cfg, args.pages, collect=raw_rows.extend)
    try:
        import price_obs
        n_obs = price_obs.record_scan_rows(cfg, raw_rows)
        if n_obs:
            log(f"价格观测: 快照落库 {n_obs} 条")
    except Exception as e:  # noqa
        log(f"价格观测异常: {str(e)[:80]}")
    if not cands:
        log("本轮无候选")
        return
    cands.sort(key=lambda x: x["ratio"])

    # 冷却去重
    state_p = os.path.join(HERE, "auto_buy_state.json")
    state = {}
    if os.path.exists(state_p):
        with open(state_p, encoding="utf-8") as f:
            state = json.load(f)
    now_ts = time.time()

    prefilter_max = float(cfg.get("prefilter_ratio_max", 1.0))
    verified, skipped_cool = [], []
    for c in cands[:args.max_verify]:
        tid = c["template_id"]
        last = state.get("t_" + tid)
        if last and now_ts - last.get("ts", 0) < args.cooldown_hours * 3600:
            skipped_cool.append(c["name"])
            continue
        if c.get("venue") == "BUFF":
            rt = buff_sell_order(cfg, c.get("buff_id"))  # BUFF 实时挂单簿
            if rt:
                c["fresh_ask"] = rt[0]
                c["qty"] = min(rt[1], cfg.get("buy_max_per_item", 3) or rt[1])
                c["fresh_ratio"] = round(c["fresh_ask"] / (c["steam_sell"] * NET), 3)
                c["ask_levels"] = [c["fresh_ask"]]
                c["snap"] = False
                ok = c["fresh_ratio"] <= prefilter_max
            else:
                c["fresh_ask"], c["fresh_ratio"] = c["buff_sell"], c["snap_ratio_buff"]
                c["snap"], c["qty"], ok = True, 1, True
                c["ask_levels"] = [c["fresh_ask"]]
            if ok:
                verified.append(c)
            time.sleep(2)
            continue
        ok, fresh_ask, fresh_ratio, qty = verify_fresh(uu, c, cfg)
        c["fresh_ask"], c["fresh_ratio"], c["qty"] = fresh_ask, fresh_ratio, qty
        c.setdefault("snap", False)
        c["verified"] = ok
        if ok:
            verified.append(c)
        time.sleep(2.5)

    log(f"验证完成: 候选 {len(cands)} → 实时确认 {len(verified)}"
        + (f"(冷却跳过 {len(skipped_cool)})" if skipped_cool else ""))

    # 形态/尖峰默认值;apply_steam_pricing 会用同一份 Steam 官方历史补全
    for c in verified:
        c["curve"] = {"cls": "数据不足", "jump_pct": None, "days": None, "detail": ""}
        c["trend"] = {"weekly_decay": None, "spike": False, "spike_base": None}

    apply_steam_pricing(cfg, verified, cookie, log_fn=log)
    for c in verified:
        if c.get("steam_metrics") is not None:
            state["t_" + c["template_id"]] = {
                "ts": now_ts, "ratio": c.get("ratio_ask") or c.get("fresh_ratio")}
        c.setdefault("deal7", None)
    # 冷却状态落盘
    with open(state_p, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)

    try:
        import price_obs
        price_obs.record_signals(cfg, verified)
    except Exception as e:  # noqa
        log(f"价格观测(信号)异常: {str(e)[:80]}")
    if cfg.get("decision_enable", True):
        try:
            import invest_decision
            invest_decision.process_candidates(cfg, verified, log_fn=log)
            invest_decision.update_forward_outcomes(cfg, log_fn=log)
        except Exception as e:  # noqa
            log(f"投资决策异常: {str(e)[:80]}")

    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    os.makedirs(REPORT_DIR, exist_ok=True)
    csv_path = os.path.join(REPORT_DIR, f"buy_scan_{stamp}.csv")

    # 控制台报告(等宽对齐)
    headers = ["动作", "比值(卖)", "比值(买)", "周跌", "Steam现价", "预测退出", "求购买一",
               "卖一", "场地", "预期毛利", "形态", "品种"]
    aligns = ["l", "r", "r", "r", "r", "r", "r", "r", "l", "r", "l", "l"]
    action_txt = {"BUY": "直接买", "BID": "挂求购", "WATCH": "观察", "REJECT": "拦截"}
    cells = []
    for c in verified:
        ask = c["fresh_ask"]
        dec_d = c.get("decision") or {}
        act = action_txt.get(dec_d.get("action"), "-")
        rs = c.get("ratio_ask")
        rtxt = (f"{rs:.3f}" + ("尖" if c.get("spike") else "")) if rs is not None else "-"
        rb = c.get("ratio_bid")
        dec = c.get("steam_weekly_decay")
        now_p = c.get("steam_price_now")
        exp = c.get("exit_expected")
        bid = c.get("bid_price")
        bid_txt = (f"{bid:.2f}" + ("≈" if c.get("bid_source") == "snapshot" else "")
                   if bid is not None else "-")
        venue = c.get("venue", "UUYP")
        venue_txt = venue + ("≈" if c.get("snap") else "")
        dqty = dec_d.get("qty") or c.get("qty") or 1
        if dqty > 1:
            venue_txt += f"×{dqty}"
        gp = (round(float(exp) * NET - ask, 2) * dqty) if exp else None
        cls = c["curve"]["cls"] + ("·尖峰" if c.get("spike") else "")
        cells.append([act,
                      rtxt,
                      (f"{rb:.3f}" if rb is not None else "-"),
                      (f"{dec * 100:.2f}%" if dec is not None else "-"),
                      (f"{now_p:.2f}" if now_p else "-"),
                      (f"{exp:.2f}" if exp else "-"),
                      bid_txt,
                      str(ask), venue_txt,
                      ((f"+{gp:.2f}" if gp >= 0 else f"{gp:.2f}") if gp is not None else "-"),
                      trunc(cls, 16), trunc(c["name"], 34)])
    print(f"\n== 确认收购标的({len(verified)} 件) ==")
    for ln in fmt_table(headers, cells, aligns):
        print(ln)
    print("口径:Steam现价=最近N笔成交均价;周跌=最近M周周均价平均跌幅(剔除上市初期/新品排除);"
          "预测退出=Steam现价×(1−周跌);比值=价格÷(预测退出×0.8696) | "
          "卖一比值≤0.75 直接买 | 0.75~0.85 且买一比值≤0.75 挂0.75求购(成为买一) | "
          "求购买一≈=快照兜底")
    all_rows = cands[:args.max_verify]
    if all_rows:
        fieldnames, seen_f = [], set()
        for row in all_rows:
            for k in row.keys():
                if k not in seen_f:
                    seen_f.add(k)
                    fieldnames.append(k)
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fieldnames, restval="")
            w.writeheader()
            w.writerows(all_rows)
    print(f"\n[csv] {csv_path}")

    # 求购单执行模式:BUY → 贴卖一挂求购单;BID → 挂目标折扣限价求购单(两者均走 UUYP 求购单)
    if args.mode == "qiugou" and verified:
        plan = build_buy_order_plan(verified, cfg)
        if not plan:
            log("无 BUY/BID 决策候选")
            return
        if not args.yes:
            print("待挂求购单:")
            for p in plan:
                print(f"  [{p['action']}/{p['route']}] {p['name']} @{p['price']} ×{p['qty']}")
            ans = input("对以上 BUY/BID 标的挂求购单? 输入 yes 执行: ").strip().lower()
            if ans != "yes":
                print("已取消")
                return
        budget = cfg.get("buy_budget_per_item", 0)
        ok_count = 0
        for p in plan:
            target, qty = p["price"], p["qty"]
            if budget and float(target) * qty > budget:
                print(f"  跳过(超单品预算): {p['name'][:36]}")
                continue
            if cfg.get("buy_auto_place_live_check", True):
                bb, _bk = live_order_book_best_bid(
                    cfg, p.get("venue"), template_id=p.get("template_id"),
                    buff_id=p.get("buff_id"))
                if bb is not None and bb >= float(target) - 1e-9:
                    log(f"挂单前复核跳过 {p['name'][:36]}: 当前买一 ¥{bb:.2f} ≥ 目标价 ¥{target:.2f}")
                    continue
            if (p.get("venue") or "UUYP").upper() == "BUFF":
                r = buff_create_buy_order(cfg, int(p["buff_id"]), target, qty)
                okc = isinstance(r, dict) and r.get("status") == "ok"
            else:
                r = uu.publish_purchase_order(
                    int(p["template_id"]), p["name"], p["cn_name"],
                    target, qty)
                okc = r.get("Code") in (0, "0", 200) or r.get("code") in (0, "0", 200)
            log(f"{p['route']}[{p.get('venue') or 'UUYP'}] {p['name'][:36]} @{target} ×{qty}: "
                f"{'OK' if okc else str(r)[:80]}")
            ok_count += okc
            time.sleep(2)
        log(f"求购单提交完成: {ok_count}/{len(plan)}")


if __name__ == "__main__":
    try:
        main()
    except UUTokenExpired as e:
        log(f"UUYP 令牌失效，收购扫描中止: {str(e)[:100]}")
        sys.exit(1)
