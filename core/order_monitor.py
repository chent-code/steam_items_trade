#!/usr/bin/env python3
"""求购单复查:每 10 分钟调度检查当前 UUYP 求购单是否仍满足挂刀比例要求。

规则(与购买决策同源):
  - 用最新 Steam 预测一周后退出价 steam_pred7 重算:
        现值比值 = 求购限价 ÷ (steam_pred7 × 0.8696)
    要求 ≤ 该单价档目标比值(≤50元 0.75;50~100元每多10元 -0.01;100元 0.70)
  - 不满足(通常因为 Steam 价格下跌) → 非观察模式自动撤单(可配只提醒);
    观察模式/关闭自动撤单 → 推送建议撤单及新目标价
  - 新股/数据不足/抓取失败不贸然撤单:数据不足跳过,新品上市不足直接撤单
  - 单价超出 [min_price, buy_max_item_price] → 撤单
  - 推送/撤单按订单去重(冷却 order_monitor_notify_hours),不重复刷屏

说明:UUYP 求购单列表接口返回字段名按发布接口推测做多别名兼容,首次有挂单时可
运行 `python core/order_monitor.py dump` 核对字段与价格单位(默认元)。
"""
import argparse
import html as _htmllib
import json
import math
import os
import re
import time
from datetime import datetime

import requests

import invest_decision as idec
import price_obs as po
from paths import DATA_DIR, CONFIG_FILE

NET_DEFAULT = 0.8696


def _num(v):
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace("¥", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _first(raw, keys, default=None):
    for k in keys:
        if k in raw and raw[k] not in (None, ""):
            return raw[k]
    return default


def _extract_raw_list(rsp):
    """兼容 UUYP 搜索求购单接口的多种返回结构"""
    if isinstance(rsp, list):
        return rsp
    if not isinstance(rsp, dict):
        return []
    for key in ("data", "Data"):
        d = rsp.get(key)
        if isinstance(d, list):
            return d
        if isinstance(d, dict):
            for k in ("orderList", "list", "records", "purchaseOrderResponseList",
                      "items", "rows", "data"):
                v = d.get(k)
                if isinstance(v, list):
                    return v
    for k in ("orderList", "list", "records", "purchaseOrderResponseList"):
        v = rsp.get(k)
        if isinstance(v, list):
            return v
    return []


def parse_order(raw):
    """求购单原始 JSON → 标准字段;字段名做多别名兼容"""
    if not isinstance(raw, dict):
        return None
    order_no = str(_first(raw, ("orderNo", "order_no", "orderId", "orderNumber",
                                "purchaseOrderNo", "id"), "") or "")
    price = _num(_first(raw, ("purchasePrice", "purchase_price", "price",
                              "unitPrice", "orderPrice")))
    qty = _num(_first(raw, ("purchaseNum", "purchase_num", "num", "quantity",
                            "surplusNum", "remainNum", "count"), 1))
    name = str(_first(raw, ("templateHashName", "marketHashName", "hashName",
                            "commodityHashName", "market_hash_name"), "") or "")
    cn_name = str(_first(raw, ("commodityName", "templateName", "name",
                               "commodity_name"), "") or "")
    template_id = _first(raw, ("templateId", "template_id", "commodityId"), "")
    return {
        "order_no": order_no,
        "name": name,
        "cn_name": cn_name,
        "template_id": str(template_id) if template_id is not None else "",
        "price": price,
        "qty": int(qty) if qty else 1,
        "status": _first(raw, ("statusName", "status", "orderStatus"), ""),
        "raw": raw,
    }


def list_active_orders(uu, page_size=40, max_pages=5, log_fn=None):
    """分页拉取当前求购中(status=20)的 UUYP 求购单"""
    out, seen = [], set()
    for page in range(1, int(max_pages) + 1):
        rsp = uu.search_purchase_order_list(page_index=page,
                                            page_size=page_size, status=20)
        rows = _extract_raw_list(rsp)
        if not rows:
            break
        for raw in rows:
            o = parse_order(raw)
            if not o or not o["order_no"]:
                if log_fn:
                    log_fn(f"[order_mon] 求购单缺少 orderNo,跳过: keys={list(raw)[:8] if isinstance(raw, dict) else type(raw).__name__}")
                continue
            if o["order_no"] in seen:
                continue
            seen.add(o["order_no"])
            out.append(o)
        if len(rows) < page_size:
            break
        time.sleep(1.0)
    return out


def _parse_buff_wait_supply_html(text):
    """解析 BUFF「正在求购」页面 HTML → 标准求购单列表(纯函数,便于单测)。
    页面为服务端渲染,每行含 cancel-buy-order 链接(data-orderid/price/num/real-num/remain-num)
    与商品名 textOne。"""
    rows = []
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>", text or "", re.S | re.I):
        if "cancel-buy-order" not in tr:
            continue
        tag = re.search(r"<a\b[^>]*cancel-buy-order[^>]*>", tr, re.S | re.I)
        if not tag:
            continue
        attrs = dict(re.findall(r'data-([\w-]+)="([^"]*)"', tag.group(0)))
        oid = (attrs.get("orderid") or "").strip()
        if not oid:
            continue
        gid = attrs.get("goods-id") or ""
        if not gid:
            m = re.search(r'/goods/(\d+)', tr)
            gid = m.group(1) if m else ""
        cn = ""
        m = re.search(r'class="textOne"[^>]*>(.*?)</span>', tr, re.S | re.I)
        if m:
            cn = _htmllib.unescape(re.sub(r"<[^>]+>", "", m.group(1))).strip()
        price = _num(attrs.get("price"))
        qty = int(_num(attrs.get("num")) or 1)
        filled = int(_num(attrs.get("real-num")) or 0)
        remain = _num(attrs.get("remain-num"))
        rows.append({
            "order_no": oid,
            "name": "",
            "cn_name": cn,
            "template_id": "",
            "buff_id": str(gid),
            "price": price,
            "qty": qty,
            "filled": filled,
            "remaining": int(remain) if remain is not None else max(0, qty - filled),
            "status": "active",
            "venue": "BUFF",
            "raw": attrs,
        })
    return rows


def list_active_buff_orders(cfg, max_pages=2, log_fn=None):
    """拉取当前 BUFF「正在求购」订单(HTML 页面解析;无 cookie/失败返回 [])"""
    cfg = cfg or {}
    if not cfg.get("order_monitor_buff_enable", True):
        return []
    try:
        import auto_buy_test as abt
        ck = abt.buff_session(cfg)
    except Exception as e:  # noqa
        if log_fn:
            log_fn(f"[order_mon] BUFF 会话不可用: {str(e)[:60]}")
        return []
    if not ck:
        return []
    out, seen = [], set()
    for page in range(1, int(max_pages) + 1):
        try:
            r = requests.get(
                "https://buff.163.com/market/buy_order/wait_supply",
                params={"game": "csgo", "page_num": page},
                headers={"Cookie": ck, "User-Agent": abt._STEAM_UA,
                         "Accept": "text/html,application/xhtml+xml",
                         "Referer": "https://buff.163.com/market/buy_order/wait_supply?game=csgo"},
                timeout=20)
        except Exception as e:  # noqa
            if log_fn:
                log_fn(f"[order_mon] BUFF 求购列表请求失败: {str(e)[:60]}")
            break
        if r.status_code != 200:
            if log_fn:
                log_fn(f"[order_mon] BUFF 求购列表 HTTP {r.status_code}")
            break
        rows = _parse_buff_wait_supply_html(r.text)
        new = [o for o in rows if o["order_no"] not in seen]
        for o in new:
            seen.add(o["order_no"])
            out.append(o)
        if not new or len(rows) < 20:
            break
        time.sleep(1.0)
    return out


def resolve_order_name(con, order):
    """求购单缺 market_hash_name 时,用 template_id / 中文名在观测/决策库反查"""
    name = (order.get("name") or "").strip()
    if name:
        return name
    tid = order.get("template_id") or ""
    buff_id = order.get("buff_id") or ""
    cn = (order.get("cn_name") or "").strip()
    try:
        if tid:
            r = con.execute(
                "select name from market_snaps where template_id=? and name<>''"
                " order by ts_epoch desc limit 1", (str(tid),)).fetchone()
            if r:
                return r[0]
        if buff_id:
            r = con.execute(
                "select name from market_snaps where buff_id=? and name<>''"
                " order by ts_epoch desc limit 1", (str(buff_id),)).fetchone()
            if r:
                return r[0]
        if cn:
            r = con.execute(
                "select name from market_snaps where cn_name=? and name<>''"
                " order by ts_epoch desc limit 1", (cn,)).fetchone()
            if r:
                return r[0]
            r = con.execute(
                "select name from decisions where (cn_name=? or name=?) and name<>''"
                " order by ts_epoch desc limit 1", (cn, cn)).fetchone()
            if r:
                return r[0]
    except Exception:  # noqa
        pass
    return ""


def resolve_ref_price(con, name, order_price, now_ts=None, max_age_days=7,
                      venue="UUYP"):
    """确定分档目标比值用的参考单价(元):
    优先观测库最近一次对应平台卖一;否则另一平台/BID 决策当时卖一;再否则用求购价"""
    try:
        r = con.execute(
            "select yyyp_ask, buff_ask, ts_epoch from market_snaps where name=?"
            " order by ts_epoch desc limit 1", (name,)).fetchone()
        if r:
            if str(venue or "UUYP").upper() == "BUFF":
                ask = _num(r["buff_ask"]) or _num(r["yyyp_ask"])
            else:
                ask = _num(r["yyyp_ask"]) or _num(r["buff_ask"])
            age = (now_ts or time.time()) - r["ts_epoch"]
            if ask and ask > 0 and age <= max_age_days * 86400:
                return ask
        rows = con.execute(
            "select fresh_ask, order_price, ts_epoch from decisions"
            " where name=? and action='BID' order by ts_epoch desc limit 5",
            (name,)).fetchall()
        for d in rows:
            op = _num(d["order_price"])
            if op and order_price and abs(op - order_price) <= max(0.02, order_price * 0.02):
                fa = _num(d["fresh_ask"])
                if fa and fa > 0:
                    return fa
        if rows:
            fa = _num(rows[0]["fresh_ask"])
            if fa and fa > 0:
                return fa
    except Exception:  # noqa
        pass
    return order_price


def fetch_order_book_for_order(cfg, order, template_id=""):
    """读取订单所在平台的真实求购订单簿;失败返回 None"""
    venue = (order.get("venue") or "UUYP").upper()
    if venue == "BUFF":
        try:
            import auto_buy_test as abt
            return abt.buff_buy_order_book(cfg, order.get("buff_id"),
                                           page_size=50, max_pages=2)
        except Exception:  # noqa
            return None
    tid = template_id or order.get("template_id")
    if not tid:
        return None
    try:
        import uu_auth
        return uu_auth.fetch_purchase_order_book(cfg, tid, page_size=50, max_pages=2)
    except Exception:  # noqa
        return None


def book_rank(venue, order_no, book):
    """在平台求购订单簿中定位我方订单 → (rank, best_bid)。
    按价格降序、同价保持平台返回顺序(时间优先);第一页已满 50 且找不到 → 名次记 51。"""
    if book is None:
        return None, None
    venue = (venue or "UUYP").upper()
    rows = []
    for idx, o in enumerate(book):
        if not isinstance(o, dict):
            continue
        if venue == "BUFF":
            p = _num(o.get("price"))
            oid = str(o.get("id") or "")
        else:
            p = _num(o.get("purchasePrice"))
            oid = str(o.get("purchaseNo") or "")
        rows.append((p, idx, oid))
    prices = [p for p, _, _ in rows if p is not None]
    best_bid = max(prices) if prices else None
    rows.sort(key=lambda x: (-(x[0] if x[0] is not None else -1.0), x[1]))
    for i, (_p, _idx, oid) in enumerate(rows):
        if oid == str(order_no):
            return i + 1, best_bid
    if len(book) >= 50:
        return len(book) + 1, best_bid
    return None, best_bid


def evaluate_order(order, metrics, cfg, ref_price=None, current_ask=None,
                   rank=None, best_bid=None):
    """纯函数:给定求购单、最新 Steam 指标、参考单价、实时平台卖一与队列名次 → keep / cancel / skip"""
    cfg = cfg or {}
    price = _num(order.get("price"))
    net = float(cfg.get("net_multiplier", NET_DEFAULT))
    min_price = float(idec._cfg(cfg, "min_price"))
    max_price = float(idec._cfg(cfg, "buy_max_item_price"))

    def res(action, reason, detail, **kw):
        out = {"action": action, "reason": reason, "detail": detail,
               "order_price": price, "ref_price": ref_price or price,
               "target_ratio": None, "ratio": None, "steam_pred7": None,
               "new_target_price": None, "rank": rank, "best_bid": best_bid}
        out.update(kw)
        return out

    if not price or price <= 0:
        return res("skip", "invalid_price", "求购单缺有效价格")
    if price > max_price * 10:
        return res("skip", "price_scale_suspicious",
                   f"求购价 {price} 远超单品上限 ¥{max_price:g},疑似价格单位异常,跳过")
    if metrics is None:
        return res("skip", "steam_metrics_unavailable",
                   "Steam 历史数据本轮未取到(限频/失败),不撤单")
    if not metrics.get("eligible"):
        mreas = metrics.get("reason") or "ineligible"
        if mreas == "new_listing":
            return res("cancel", "new_listing",
                       f"上市仅 {metrics.get('listed_weeks')} 周 < 10 周,新品排除")
        return res("skip", f"metrics_{mreas}",
                   f"Steam 数据不足({mreas}),不贸然撤单")
    pred = _num(metrics.get("steam_pred7"))
    if not pred or pred <= 0:
        return res("skip", "steam_pred7_missing", "缺少 Steam 预测退出价,不撤单")
    # 近期尖峰回落:退出估值取预测价与回落基准的较小者(与购买决策同源)
    spike = bool(metrics.get("spike") or (metrics.get("trend") or {}).get("spike"))
    spike_base = _num(metrics.get("spike_base")
                      or (metrics.get("trend") or {}).get("spike_base"))
    if spike and spike_base and 0 < spike_base < pred:
        pred = spike_base
    if price < min_price - 1e-9 or price > max_price + 1e-9:
        return res("cancel", "price_out_of_range",
                   f"求购价 ¥{price:.2f} 超出 [{min_price:g},{max_price:g}] 元区间")
    ask_now = _num(current_ask)
    if ask_now and ask_now > 0 and price > ask_now + 0.004:
        return res("cancel", "ask_below_bid",
                   f"平台卖一 ¥{ask_now:.2f} 已跌破求购价 ¥{price:.2f},"
                   f"避免按高于市场价成交(建议改价 ≤¥{ask_now:.2f} 或撤单重挂)",
                   new_target_price=round(ask_now, 2))
    ref = _num(ref_price) or price
    target = idec.target_ratio_for_price(ref, cfg)
    ratio = price / (pred * net)
    new_target = math.floor(target * pred * net * 100) / 100
    base = {"target_ratio": round(target, 4), "ratio": round(ratio, 4),
            "steam_pred7": pred, "new_target_price": new_target,
            "steam_price_now": metrics.get("steam_price_now"),
            "steam_weekly_decay": metrics.get("steam_weekly_decay"),
            "steam_spike": spike, "steam_spike_base": spike_base,
            "rank": rank, "best_bid": best_bid}
    # 被别人超价:只要还在前 order_monitor_max_rank(默认3)名就不撤单,避免频繁上下架;
    # 跌出前 3 才撤单(重新排队/改价由下一轮扫描重新评估)
    max_rank = int((cfg or {}).get("order_monitor_max_rank", 3) or 0)
    if rank is not None and max_rank > 0 and rank > max_rank:
        return res(
            "cancel", "rank_too_low",
            f"我方求购队列第 {rank} 名,已跌出前 {max_rank} 名"
            f"(当前买一 ¥{(best_bid or 0):.2f} / 我方 ¥{price:.2f});"
            f"撤单避免长期排队",
            **base)
    if ratio > target + 1e-9:
        return res(
            "cancel", "ratio_too_high",
            f"Steam 预测退出 ¥{pred:.2f},求购价 ¥{price:.2f} 比值 {ratio:.3f} > "
            f"要求 {target:.3f}(参考单价 ¥{ref:.2f});按新价应挂 ≤¥{new_target:.2f}",
            **base)
    return res(
        "keep", "ok",
        f"求购价 ¥{price:.2f} / 预测退出 ¥{pred:.2f} = 比值 {ratio:.3f} ≤ {target:.3f}"
        + (f"; 队列第 {rank} 名" if rank is not None else ""),
        **base)


def resolve_order_template_id(con, order, name=""):
    """求购单若缺 templateId,用观测库按名称反查 UUYP template_id(用于查实时卖一)"""
    tid = order.get("template_id")
    if tid:
        return str(tid)
    try:
        if name:
            r = con.execute(
                "select template_id from market_snaps where name=? and template_id<>''"
                " order by ts_epoch desc limit 1", (name,)).fetchone()
            if r:
                return str(r[0])
        cn = (order.get("cn_name") or "").strip()
        if cn:
            r = con.execute(
                "select template_id from market_snaps where cn_name=? and template_id<>''"
                " order by ts_epoch desc limit 1", (cn,)).fetchone()
            if r:
                return str(r[0])
    except Exception:  # noqa
        pass
    return ""


def fetch_uuyp_ask(uu, template_id):
    """用 UUYP 实时挂单簿取当前卖一(最低在售价);失败返回 None"""
    if not template_id or not hasattr(uu, "call"):
        return None
    try:
        r = uu.call("POST", "/api/homepage/es/commodity/GetCsGoPagedList",
                    data={"listSortType": 1, "sortType": 1, "gameId": "730",
                          "pageIndex": 1, "pageSize": 20,
                          "templateId": str(template_id)})
        lst = (r.get("Data") or r.get("data") or {}).get("CommodityList") or []
        prices = []
        for c in lst:
            try:
                prices.append(float(str(c.get("Price")).replace("¥", "")))
            except (TypeError, ValueError):
                pass
        return round(min(prices), 2) if prices else None
    except Exception:  # noqa
        return None


def _resp_ok(r):
    if not isinstance(r, dict):
        return False
    code = r.get("code", r.get("Code"))
    return str(code) in ("0", "200", "OK")


def _state_path(cfg):
    p = (cfg or {}).get("order_monitor_state_file")
    if p:
        return p if os.path.isabs(p) else os.path.join(DATA_DIR, p)
    return os.path.join(DATA_DIR, "order_monitor_state.json")


def _load_mon_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa
        return {}


def _save_mon_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def monitor_purchase_orders(cfg, uu, conn=None, now_ts=None, log_fn=None,
                            notify_fn=None, dry_run=False):
    """每轮调度调用:拉取当前 UUYP 求购单 → 用最新 Steam 预测价复查 → 撤单/提醒"""
    if not (cfg or {}).get("order_monitor_enabled", True):
        return {"checked": 0}
    now_ts = int(now_ts if now_ts is not None else time.time())
    log = log_fn or (lambda s: print(s))
    own = conn is None
    con = conn or po.connect(cfg=cfg)
    try:
        orders = list_active_orders(
            uu, page_size=int(cfg.get("order_monitor_page_size", 40)),
            max_pages=int(cfg.get("order_monitor_max_pages", 5)), log_fn=log)
    except Exception:
        if own:
            con.close()
        raise
    buff_orders = []
    if cfg.get("order_monitor_buff_enable", True):
        try:
            buff_orders = list_active_buff_orders(cfg, log_fn=log)
            for o in buff_orders:
                if not o.get("name"):
                    nm = resolve_order_name(con, o)
                    if nm:
                        o["name"] = nm
        except Exception as e:  # noqa
            log(f"[order_mon] 读取 BUFF 求购单失败(跳过): {str(e)[:80]}")
    orders = list(orders) + list(buff_orders)
    state_path = _state_path(cfg)
    state = _load_mon_state(state_path)
    summary = {"checked": 0, "keep": 0, "cancel": 0, "suggest": 0,
               "cancelled": 0, "skip": 0, "failed": 0, "disappeared": 0}
    # 上一轮仍在求购中、但本轮消失的订单 → 大概率成交/被撤/过期(需通知用户)
    prev_active = {k[4:]: v for k, v in state.items()
                   if k.startswith("act_") and isinstance(v, dict)}
    active_ids_now = {o["order_no"] for o in orders}
    vanished = {oid: v for oid, v in prev_active.items()
                if oid not in active_ids_now}
    if not orders:
        if state:
            _save_mon_state(state_path, {})
        if own:
            con.close()
        if vanished:
            # 没有活跃订单时仍需推送消失/成交通知(在 cookie 检查之前)
            if notify_fn is None:
                from watcher_inv import notify as notify_fn
            for oid, info in vanished.items():
                disp = info.get("cn_name") or info.get("name") or "?"
                ven = info.get("venue") or "UUYP"
                try:
                    notify_fn(cfg, "求购单状态变化/可能已成交",
                              f"{disp}\n平台 {ven}\n订单号 {oid}\n原求购价 ¥{info.get('price')} ×{info.get('qty')}\n"
                              "该订单已不在「求购中」列表(可能已成交、被撤或过期)。\n"
                              f"请查看 {ven} 订单与 Steam 报价/确认需求；如需自动收货请确认 Steam 报价已接受。")
                except Exception:  # noqa
                    pass
                summary["disappeared"] += 1
        return summary

    if notify_fn is None:
        from watcher_inv import notify as notify_fn  # lazy: watcher_inv 调用本模块时不循环

    try:
        import auto_buy_test as abt
    except Exception as e:  # noqa
        log(f"[order_mon] 无法加载 Steam 指标模块: {str(e)[:80]}")
        if own:
            con.close()
        return summary

    # 先处理「消失订单」通知(与 Steam cookie 无关),并刷新活跃快照
    cancelled_this_round = set()
    if vanished:
        for oid, info in vanished.items():
            disp = info.get("cn_name") or info.get("name") or "?"
            ven = info.get("venue") or "UUYP"
            try:
                notify_fn(cfg, "求购单状态变化/可能已成交",
                          f"{disp}\n平台 {ven}\n订单号 {oid}\n原求购价 ¥{info.get('price')} ×{info.get('qty')}\n"
                          "该订单已不在「求购中」列表(可能已成交、被撤或过期)。\n"
                          f"请查看 {ven} 订单与 Steam 报价/确认需求；如需自动收货请确认 Steam 报价已接受。")
            except Exception:  # noqa
                pass
            summary["disappeared"] += 1
            state.pop("act_" + oid, None)
    for o in orders:
        prev = state.get("act_" + o["order_no"]) or {}
        filled = int(o.get("filled") or 0)
        prev_filled = int(prev.get("filled") or 0)
        if filled > prev_filled and o.get("venue") == "BUFF":
            disp = o.get("cn_name") or o.get("name") or o["order_no"]
            try:
                notify_fn(cfg, "求购单部分成交",
                          f"{disp}\n平台 BUFF\n订单号 {o['order_no']}\n"
                          f"已成交 {filled}/{o.get('qty')} 件 @¥{o.get('price')}\n"
                          "请到 BUFF 查看订单与 Steam 收货/确认；未成交部分仍在求购中。")
            except Exception:  # noqa
                pass
        state["act_" + o["order_no"]] = {
            "name": o.get("name"), "cn_name": o.get("cn_name"),
            "price": o.get("price"), "qty": o.get("qty"),
            "venue": o.get("venue") or "UUYP", "filled": filled,
            "last_seen": now_ts}

    cookie = abt.steam_cookie(cfg)
    if not cookie:
        log("[order_mon] 无 Steam cookie,跳过求购复查(不撤单)")
        _save_mon_state(state_path, {
            k: v for k, v in state.items()
            if (k.startswith("act_") and k[4:] in active_ids_now) or k in active_ids_now})
        if own:
            con.close()
        return summary

    max_orders = int(cfg.get("order_monitor_max_per_round", 10))
    auto_cancel = bool(cfg.get("order_monitor_auto_cancel", True))
    # 买侧求购单自动撤单由 order_monitor_auto_cancel 控制;notify_only 只约束卖侧资产操作
    notify_only = bool(cfg.get("order_monitor_follow_notify_only", False)) and bool(cfg.get("notify_only", False))
    notify_hours = float(cfg.get("order_monitor_notify_hours", 6))
    sleep_sec = float(cfg.get("order_monitor_sleep", cfg.get("steam_history_sleep", 5)))
    first_fetch = True
    for o in orders[:max_orders]:
        order_no = o["order_no"]
        if time.time() < abt._STEAM_429["until"] and not first_fetch:
            log(f"[order_mon] Steam 限频熔断中,跳过剩余求购单复查")
            summary["skip"] += 1
            continue
        name = resolve_order_name(con, o)
        if not name:
            log(f"[order_mon] 订单 {order_no} 无法确定 market_hash_name,跳过")
            summary["skip"] += 1
            continue
        m = abt.steam_price_metrics(cookie if first_fetch else None, name, cfg=cfg)
        first_fetch = False
        if time.time() >= abt._STEAM_429["until"]:
            time.sleep(sleep_sec)
        venue = (o.get("venue") or "UUYP").upper()
        ref_price = resolve_ref_price(con, name, o.get("price"), now_ts=now_ts,
                                      venue=venue)
        tid = resolve_order_template_id(con, o, name)
        if venue == "BUFF":
            cur_ask = None
            try:
                ask_pair = abt.buff_sell_order(cfg, o.get("buff_id"))
                if ask_pair:
                    cur_ask = ask_pair[0]
            except Exception:  # noqa
                pass
            time.sleep(float(cfg.get("buff_request_sleep", 1.5)))
        else:
            cur_ask = fetch_uuyp_ask(uu, tid) if tid else None
        rank, best_bid = None, None
        if cfg.get("order_monitor_rank_check", True):
            book = fetch_order_book_for_order(cfg, o, template_id=tid)
            rank, best_bid = book_rank(venue, order_no, book)
            if book is None:
                log(f"[order_mon] 未取到 {venue} 求购订单簿,本轮跳过名次判断: {o.get('cn_name') or name or order_no}")
        d = evaluate_order(o, m, cfg, ref_price=ref_price, current_ask=cur_ask,
                           rank=rank, best_bid=best_bid)
        summary["checked"] += 1
        disp = o.get("cn_name") or name
        if d["action"] == "keep":
            summary["keep"] += 1
            continue
        if d["action"] == "skip":
            summary["skip"] += 1
            log(f"[order_mon] 跳过 {disp} 订单{order_no}: {d['detail']}")
            continue

        # action == cancel
        summary["cancel"] += 1
        title = None
        text = (f"{disp}\n平台 {venue}\n订单号 {order_no}\n求购价 ¥{o.get('price')} ×{o.get('qty')}\n"
                f"{d['detail']}")
        if dry_run or notify_only or not auto_cancel:
            prev = state.get(order_no) or {}
            cooled = now_ts - prev.get("ts", 0) < notify_hours * 3600
            if not cooled:
                try:
                    notify_fn(cfg, "求购复查:建议撤单", text +
                              ("\n(观察模式,未执行)" if (notify_only or dry_run) else
                               "\n(已关闭自动撤单)"))
                except Exception as e:  # noqa
                    log(f"[order_mon] 推送失败: {str(e)[:60]}")
                state[order_no] = {"ts": now_ts, "action": "suggest",
                                   "reason": d["reason"]}
                summary["suggest"] += 1
                log(f"[order_mon] 建议撤单 {disp} 订单{order_no}: {d['reason']} "
                    f"{d['detail']}")
            continue

        try:
            if venue == "BUFF":
                rsp = abt.buff_cancel_buy_order(cfg, [order_no])
                ok = isinstance(rsp, dict) and rsp.get("status") == "ok"
            else:
                rsp = uu.delete_purchase_order([order_no])
                ok = _resp_ok(rsp)
        except Exception as e:  # noqa
            rsp, ok = {"error": str(e)[:100]}, False
        if ok:
            summary["cancelled"] += 1
            state.pop(order_no, None)
            state.pop("act_" + order_no, None)
            log(f"[order_mon] 已自动撤单 {disp} 订单{order_no}: {d['detail']}")
            try:
                nt = d.get("new_target_price")
                tail = f"\n→ 已自动撤单(新目标价 ≤¥{nt:.2f})" if nt is not None else "\n→ 已自动撤单"
                notify_fn(cfg, "求购单已自动撤单", text + tail)
            except Exception:  # noqa
                pass
        else:
            summary["failed"] += 1
            prev = state.get(order_no) or {}
            cooled = now_ts - prev.get("ts", 0) < notify_hours * 3600
            log(f"[order_mon] 自动撤单失败 {disp} 订单{order_no}: {str(rsp)[:100]}")
            state[order_no] = {"ts": now_ts, "action": "cancel_failed",
                               "reason": d["reason"]}
            if not cooled:
                try:
                    notify_fn(cfg, "求购单自动撤单失败",
                              text + f"\n自动撤单失败: {str(rsp)[:120]}\n请人工处理")
                except Exception:  # noqa
                    pass

    active_ids = {o["order_no"] for o in orders}
    new_state = {}
    for k, v in state.items():
        if k.startswith("act_"):
            if k[4:] in active_ids:
                new_state[k] = v
        elif k in active_ids:
            new_state[k] = v
    _save_mon_state(state_path, new_state)
    if own:
        con.close()
    return summary


def _load_cfg_file():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def main():
    ap = argparse.ArgumentParser(description="求购单复查:每轮检查是否仍满足挂刀比例")
    ap.add_argument("cmd", nargs="?", choices=["check", "dump"], default="check")
    ap.add_argument("--dry-run", action="store_true", help="只检查与提醒,不撤单")
    args = ap.parse_args()
    cfg = _load_cfg_file()
    from uu_auth import UUClient, UUTokenExpired
    from watcher_inv import (sync_uu_token_from_chrome, check_uu_token,
                             alert_uu_token_invalid, notify, log)
    sync_uu_token_from_chrome(cfg)
    if not check_uu_token(cfg):
        print("UUYP 令牌已失效，请在 Chrome 重新登录 youpin898.com")
        return
    try:
        uu = UUClient(cfg["uu_token"], cfg.get("uu_device_token", ""))
    except UUTokenExpired as e:
        alert_uu_token_invalid(cfg, str(e))
        print(f"UUYP 令牌失效: {str(e)[:100]}")
        return
    if args.cmd == "dump":
        orders = list_active_orders(uu, log_fn=print)
        print(f"当前求购中 {len(orders)} 单")
        for o in orders:
            raw = o.pop("raw", {})
            print(json.dumps(o, ensure_ascii=False))
            print("  raw keys:", sorted(raw.keys()) if isinstance(raw, dict) else type(raw))
        return
    res = monitor_purchase_orders(
        cfg, uu, log_fn=lambda s: log(cfg, s), notify_fn=notify,
        dry_run=args.dry_run or bool(cfg.get("notify_only", False)))
    print(res)


if __name__ == "__main__":
    main()
