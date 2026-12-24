#!/usr/bin/env python3
"""近期尖峰结构回测:抓取 Steam 官方 pricehistory,识别历史相似尖峰(急涨后回落),
统计尖峰结束后的 3/7/14/30 天走势,验证"尖峰事件驱动、短暂冲高后回落"的假设,
并检验 spike_base(尖峰前基线 × 1.05)作为保守退出估值的效果。

用法:
  python tools/research/backtest_spike_structure.py fetch [--sleep 5]
  python tools/research/backtest_spike_structure.py analyze [--md docs/research/...md]
缓存: data/spike_backtest_histories.json(增量落盘,可中断续爬)
"""
import argparse
import json
import os
import statistics
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, "core"))

CACHE = os.path.join(ROOT, "data", "spike_backtest_histories.json")

EVENT_STICKERS = [
    "Sticker | FURIA (Gold) | Paris 2023",
    "Sticker | FURIA (Holo) | Paris 2023",
    "Sticker | FURIA (Holo) | Antwerp 2022",
    "Sticker | FURIA (Holo) | Budapest 2025",
    "Sticker | FURIA (Holo) | Copenhagen 2024",
    "Sticker | FURIA (Holo) | Stockholm 2021",
    "Sticker | FaZe Clan (Holo) | Antwerp 2022",
    "Sticker | FaZe Clan (Holo) | Katowice 2019",
    "Sticker | FaZe Clan (Holo) | Stockholm 2021",
    "Sticker | Team Spirit (Holo) | Antwerp 2022",
    "Sticker | Team Spirit (Holo) | Stockholm 2021",
    "Sticker | Natus Vincere (Holo) | Austin 2025",
    "Sticker | Natus Vincere (Holo) | Copenhagen 2024",
    "Sticker | Natus Vincere (Holo) | Paris 2023",
    "Sticker | Cloud9 (Gold) | Shanghai 2024",
    "Sticker | Cloud9 (Holo) | Antwerp 2022",
    "Sticker | Cloud9 | Cologne 2014",
    "Sticker | G2 Esports (Holo) | Shanghai 2024",
    "Sticker | G2 Esports (Holo) | Stockholm 2021",
    "Sticker | Vitality (Gold) | Budapest 2025",
    "Sticker | Vitality (Holo) | Stockholm 2021",
    "Sticker | MOUZ (Holo) | Shanghai 2024",
    "Sticker | Falcons (Gold) | Austin 2025",
    "Sticker | Falcons (Holo) | Austin 2025",
    "Sticker | Eternal Fire (Gold) | Copenhagen 2024",
    "Sticker | apEX (Gold, Champion) | Paris 2023",
    "Sticker | Snax (Gold) | Shanghai 2024",
    "Sticker | FUT (Holo) | Cologne 2026",
    "Sticker | Lynn Vision (Holo) | Austin 2025",
    "Sticker | Lynn Vision (Holo) | Copenhagen 2024",
    "Sticker | B8 (Holo) | Budapest 2025",
    "Sticker | HellRaisers | Berlin 2019",
    "Sticker | Flash Gaming | Boston 2018",
]
CONTROL_STICKERS = [
    "Sticker | Blue Gem (Glitter)",
    "Sticker | First Blood",
    "Sticker | Incineration (Holo)",
    "Sticker | Ouchie (Foil)",
    "Sticker | Snowfall (Glitter)",
    "Sticker | Chrome Dome (Holo)",
    "Sticker | Kawaii CT (Holo)",
    "Sticker | Taste Buddy (Holo)",
]
OTHER_ITEMS = [
    "Music Kit | Midnight Riders, All I Want for Christmas",
    "Paris 2023 Ancient Souvenir Package",
    "Austin 2025 Anubis Souvenir Highlight Package",
    "AK-47 | Crossfade (Field-Tested)",
]
UNIVERSE = EVENT_STICKERS + CONTROL_STICKERS + OTHER_ITEMS


def _is_event_sticker(name):
    return name in EVENT_STICKERS


def _category(name):
    if _is_event_sticker(name):
        return "event_sticker"
    if name.startswith("Sticker |"):
        return "cosmetic_sticker"
    return "other"


def load_cache():
    if os.path.exists(CACHE):
        with open(CACHE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_cache(cache):
    tmp = CACHE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)
    os.replace(tmp, CACHE)


def cmd_fetch(args):
    sys.path.insert(0, os.path.join(ROOT, "core"))
    import auto_buy_test as abt
    import steam_session
    cfg = json.load(open(os.path.join(ROOT, "data", "config.json"), encoding="utf-8"))
    cache = load_cache()
    todo = [n for n in UNIVERSE if n not in cache or not cache[n]]
    if args.limit:
        todo = todo[:args.limit]
    print(f"universe {len(UNIVERSE)}, cached {len(cache)}, todo {len(todo)}")
    for i, name in enumerate(todo):
        try:
            entries = abt._steam_pricehistory_entries(
                None, name, cfg=cfg, role=steam_session.ROLE_PRICE)
        except Exception as e:  # noqa
            print(f"[{i+1}/{len(todo)}] {name}: ERROR {str(e)[:100]}")
            continue
        if not entries:
            print(f"[{i+1}/{len(todo)}] {name}: FAILED")
        else:
            cache[name] = [[d.strftime("%Y-%m-%d %H:%M:%S"), round(p, 4), v]
                           for d, p, v in entries]
            save_cache(cache)
            print(f"[{i+1}/{len(todo)}] {name}: {len(entries)} entries "
                  f"{entries[0][0].date()}~{entries[-1][0].date()}")
        if i < len(todo) - 1:
            time.sleep(args.sleep)
    print("fetch done; cache size", len(cache))


def _daily(entries):
    acc = {}
    for dt, p, v in entries:
        if v is None or v <= 0 or not p or p <= 0:
            continue
        d = dt.date()
        a = acc.setdefault(d, [0.0, 0.0])
        a[0] += float(p) * float(v)
        a[1] += float(v)
    return [(d, acc[d][0] / acc[d][1], acc[d][1]) for d in sorted(acc)]


def detect_episodes(daily, spike_pct=0.15, base_days=30, min_days=2):
    """在完整历史上扫描与线上同构的尖峰:
    - 某交易日日 VWAP >= 前 base_days 天(至少5个成交日)日 VWAP 中位数 × (1+pct)
    - 连续(成交日间隔 <=3 天)的尖峰日合并成簇,簇内尖峰日 >= min_days
    - 簇结束后首个低于阈值的成交日为确认日 det(对应线上检测到"已回落")
    返回 episode dict 列表
    """
    episodes = []
    dates = [x[0] for x in daily]
    vwaps = [x[1] for x in daily]
    vols = [x[2] for x in daily]
    n = len(daily)
    flags = [False] * n
    bases = [None] * n
    for i in range(n):
        d = dates[i]
        prior = [vwaps[j] for j in range(i)
                 if 0 < (d - dates[j]).days <= base_days]
        if len(prior) < 5:
            continue
        base = statistics.median(prior)
        if base <= 0:
            continue
        bases[i] = base
        if vwaps[i] >= base * (1.0 + spike_pct) - 1e-9:
            flags[i] = True
    clusters = []
    cur = []
    for i in range(n):
        if flags[i]:
            if cur and (dates[i] - dates[cur[-1]]).days > 3:
                clusters.append(cur)
                cur = [i]
            else:
                cur.append(i)
        elif cur:
            clusters.append(cur)
            cur = []
    if cur:
        clusters.append(cur)
    last_end = None
    for cl in clusters:
        if len(cl) < min_days:
            continue
        start_i, end_i = cl[0], cl[-1]
        if last_end is not None and (dates[start_i] - dates[last_end]).days < 14:
            continue  # 同一波行情的后续余震,避免重复统计
        # 确认日:簇结束后首个未标记(已回落)的成交日,且 30 天内
        det_i = None
        for j in range(end_i + 1, min(n, end_i + 15)):
            if (dates[j] - dates[end_i]).days > 14:
                break
            if not flags[j]:
                det_i = j
                break
        if det_i is None:
            continue
        prior = [vwaps[j] for j in range(start_i)
                 if 0 < (dates[start_i] - dates[j]).days <= base_days]
        if len(prior) < 5:
            continue
        base = statistics.median(prior)
        if base <= 0:
            continue
        # 基线期日均成交量(用于判断是否放量)
        base_vols = [vols[j] for j in range(start_i)
                     if 0 < (dates[start_i] - dates[j]).days <= base_days]
        base_daily_vol = statistics.mean(base_vols) if base_vols else 0.0
        spike_vol = sum(vols[j] for j in cl)
        spike_days = len(cl)
        peak_i = max(cl, key=lambda j: vwaps[j])
        peak = vwaps[peak_i]
        if peak < base * (1.0 + spike_pct):
            continue
        ep = {
            "start": dates[start_i], "end": dates[end_i],
            "det": dates[det_i], "det_i": det_i,
            "baseline": base, "peak": peak, "peak_date": dates[peak_i],
            "rise": peak / base - 1.0,
            "det_price": vwaps[det_i],
            "revert_at_det": 1.0 - (vwaps[det_i] - base) / (peak - base)
            if peak > base else 1.0,
            "spike_days": spike_days,
            "spike_vol": spike_vol,
            "vol_surge": (spike_vol / spike_days) / base_daily_vol
            if base_daily_vol > 0 else None,
            "n": n, "dates": dates, "vwaps": vwaps, "vols": vols,
        }
        # 前向 3/7/14/30 天(从确认日收盘算,取目标日±2天内最近成交日)
        for h in (3, 7, 14, 30):
            target = dates[det_i] + timedelta(days=h)
            best = None
            for j in range(det_i + 1, min(n, det_i + 80)):
                diff = abs((dates[j] - target).days)
                if diff <= 2 and (best is None or diff < best[0]):
                    best = (diff, j)
            if best:
                j = best[1]
                ep[f"fwd{h}"] = vwaps[j]
                ep[f"fwd{h}_date"] = dates[j]
            else:
                ep[f"fwd{h}"] = None
        # 线上检测日会看到的"最近100笔成交均价"(含尖峰成交,回看14天)
        cutoff = dates[det_i] - timedelta(days=14)
        rem, wsum, used = 100.0, 0.0, 0.0
        for j in range(det_i, -1, -1):
            if dates[j] < cutoff:
                break
            take = min(vols[j], rem)
            wsum += vwaps[j] * take
            used += take
            rem -= take
            if rem <= 0:
                break
        ep["naive100"] = wsum / used if used > 0 else None
        episodes.append(ep)
        last_end = end_i
    return episodes


def _pct(x, nd=1):
    return f"{x * 100:.{nd}f}%"


def summarize(episodes):
    n = len(episodes)
    out = {"n": n}
    for h in (3, 7, 14, 30):
        vals = [e for e in episodes if e.get(f"fwd{h}")]
        if not vals:
            continue
        fb = [(e[f"fwd{h}"] / e["baseline"] - 1.0) for e in vals]
        fp = [(e[f"fwd{h}"] / e["peak"] - 1.0) for e in vals]
        fr = [(e[f"fwd{h}"] / e["det_price"] - 1.0) for e in vals]
        unrev = [e for e in vals if e[f"fwd{h}"] > e["peak"] * 1.02]
        out[h] = {
            "n": len(vals),
            "fwd_vs_base_med": statistics.median(fb),
            "fwd_vs_base_mean": statistics.mean(fb),
            "fwd_vs_peak_med": statistics.median(fp),
            "fwd_vs_det_med": statistics.median(fr),
            "fwd_vs_det_mean": statistics.mean(fr),
            "below_base105": sum(1 for e in vals
                                 if e[f"fwd{h}"] <= e["baseline"] * 1.05) / len(vals),
            "below_base": sum(1 for e in vals
                              if e[f"fwd{h}"] <= e["baseline"] * 1.001) / len(vals),
            "above_peak": sum(1 for e in vals
                              if e[f"fwd{h}"] > e["peak"] * 1.02) / len(vals),
        }
    return out


def cmd_analyze(args):
    cache = load_cache()
    all_eps = []
    by_cat = defaultdict(list)
    per_item = {}
    for name in UNIVERSE:
        rows = cache.get(name)
        if not rows:
            continue
        entries = []
        for ds, p, v in rows:
            try:
                entries.append((datetime.strptime(ds, "%Y-%m-%d %H:%M:%S"), p, v))
            except Exception:
                continue
        daily = _daily(entries)
        eps = detect_episodes(daily)
        for e in eps:
            e["name"] = name
            e["category"] = _category(name)
        per_item[name] = eps
        all_eps.extend(eps)
        by_cat[_category(name)].extend(eps)
    print(f"items fetched: {len([k for k in UNIVERSE if cache.get(k)])}/{len(UNIVERSE)}")
    print(f"episodes: {len(all_eps)}")
    lines = []
    def p(s=""):
        print(s)
        lines.append(s)
    p("\n## 总体")
    for cat in ("event_sticker", "cosmetic_sticker", "other"):
        s = summarize(by_cat[cat])
        p(f"\n[{cat}] episodes={s['n']}")
        for h in (3, 7, 14, 30):
            v = s.get(h)
            if not v:
                continue
            p(f"  +{h}d n={v['n']}: 相对基线中位 {_pct(v['fwd_vs_base_med'])} "
              f"(均值 {_pct(v['fwd_vs_base_mean'])}), 相对峰值中位 {_pct(v['fwd_vs_peak_med'])}, "
              f"相对检测日中位 {_pct(v['fwd_vs_det_med'])}; ≤基线×1.05 {_pct(v['below_base105'])}; "
              f"回到/低于基线 {_pct(v['below_base'])}; 创新高 {_pct(v['above_peak'])}")
    s = summarize(all_eps)
    p(f"\n[ALL] episodes={s['n']}")
    for h in (3, 7, 14, 30):
        v = s.get(h)
        if not v:
            continue
        p(f"  +{h}d n={v['n']}: 相对基线中位 {_pct(v['fwd_vs_base_med'])} "
          f"(均值 {_pct(v['fwd_vs_base_mean'])}), 相对峰值中位 {_pct(v['fwd_vs_peak_med'])}, "
          f"相对检测日中位 {_pct(v['fwd_vs_det_med'])}; ≤基线×1.05 {_pct(v['below_base105'])}; "
          f"回到/低于基线 {_pct(v['below_base'])}; 创新高 {_pct(v['above_peak'])}")
    # spike_base 检验:+7d 实际价格 vs spike_base,以及 vs naive100
    vals7 = [e for e in all_eps if e.get("fwd7")]
    if vals7:
        ratio_sb = [e["fwd7"] / (e["baseline"] * 1.05) for e in vals7]
        ratio_naive = [e["fwd7"] / e["naive100"] for e in vals7 if e.get("naive100")]
        p("\n## 退出估值检验(+7d 实际价 / 估值)")
        p(f"spike_base=基线×1.05: 中位 {statistics.median(ratio_sb):.3f}, "
          f"实际≤spike_base 占比 {_pct(sum(1 for x in ratio_sb if x <= 1.0)/len(ratio_sb))}, "
          f"实际≥峰值 占比 {_pct(sum(1 for x in ratio_sb if x > 1.0)/len(ratio_sb))}")
        if ratio_naive:
            p(f"naive100(含尖峰近100笔均价): 中位 {statistics.median(ratio_naive):.3f}, "
              f"实际≤naive100 占比 {_pct(sum(1 for x in ratio_naive if x <= 1.0)/len(ratio_naive))}; "
              f"高估倍数(naive100/spike_base)中位 "
              f"{statistics.median([e['naive100']/(e['baseline']*1.05) for e in vals7]):.3f}")
    # 按涨幅分组
    p("\n## 按尖峰涨幅分组(+7d 实际/基线)")
    bins = [(0.15, 0.30), (0.30, 0.60), (0.60, 9.9)]
    for lo, hi in bins:
        sub = [e for e in vals7 if lo <= e["rise"] < hi]
        if not sub:
            continue
        fb = [e["fwd7"] / e["baseline"] - 1 for e in sub]
        fp = [e["fwd7"] / e["peak"] - 1 for e in sub]
        br = sum(1 for e in sub if e["fwd7"] <= e["baseline"] * 1.05) / len(sub)
        p(f"  涨幅 {int(lo*100)}~{int(hi*100) if hi < 9 else '∞'}% n={len(sub)}: "
          f"相对基线中位 {_pct(statistics.median(fb))}, 相对峰值中位 {_pct(statistics.median(fp))}, "
          f"≤基线×1.05 {_pct(br)}")
    # 按是否放量分组
    p("\n## 按尖峰是否放量分组(+7d)")
    for label, pred in (("放量>=1.5x", lambda e: (e.get("vol_surge") or 0) >= 1.5),
                        ("未放量<1.5x", lambda e: (e.get("vol_surge") or 0) < 1.5)):
        sub = [e for e in vals7 if pred(e)]
        if not sub:
            continue
        fb = [e["fwd7"] / e["baseline"] - 1 for e in sub]
        fp = [e["fwd7"] / e["peak"] - 1 for e in sub]
        br = sum(1 for e in sub if e["fwd7"] <= e["baseline"] * 1.05) / len(sub)
        p(f"  {label} n={len(sub)}: 相对基线中位 {_pct(statistics.median(fb))}, "
          f"相对峰值中位 {_pct(statistics.median(fp))}, ≤基线×1.05 {_pct(br)}")
    # FURIA Gold 明细
    p("\n## FURIA (Gold) | Paris 2023 历史尖峰")
    for e in sorted(per_item.get(EVENT_STICKERS[0], []), key=lambda x: x["start"]):
        def r(k):
            return _pct(e[k] / e["baseline"] - 1) if e.get(k) else "-"
        p(f"  {e['start']}~{e['end']} 峰值{e['peak_date']} 涨幅{_pct(e['rise'])} "
          f"基线¥{e['baseline']:.2f} 峰值¥{e['peak']:.2f} 放量{(e.get('vol_surge') or 0):.1f}x "
          f"确认日{e['det']} ¥{e['det_price']:.2f} → +7d {r('fwd7')} +14d {r('fwd14')} +30d {r('fwd30')}")
    if args.md:
        with open(args.md, "w", encoding="utf-8") as f:
            f.write("# Steam 近期尖峰结构回测（2026-12-24）\n\n")
            f.write("```\n" + "\n".join(lines) + "\n```\n")
        print("written", args.md)


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--sleep", type=float, default=5.0)
    f.add_argument("--limit", type=int, default=0)
    f.set_defaults(func=cmd_fetch)
    a = sub.add_parser("analyze")
    a.add_argument("--md", default="")
    a.set_defaults(func=cmd_analyze)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
