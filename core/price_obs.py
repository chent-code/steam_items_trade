#!/usr/bin/env python3
"""价格观测层:把行情落库成可查询的时间序列(SQLite data/price_obs.db)。

职责:
  - 记录 csqaq 挂刀榜全池快照(复用买侧扫描已拉取的原始行,默认零额外请求)
  - 记录买侧候选信号(实时卖一 / 成交价7 / 周跌幅 / 尖峰 / 修正比值)
  - 记录持仓价格快照(调度每轮 build_rows 的结果,按间隔节流)
  - 提供历史查询与统计(CLI + 函数),供投资决策与前瞻日志使用

调度节流:
  obs_interval_min 默认 60 分钟(同一进程/多次运行都按库内最新快照时间判断),
  10 分钟调度会频繁调用,只有到间隔才真正落库;obs_enable=false 可整体关闭。
  独立快照 `python core/price_obs.py snapshot` 忽略节流,适合手动补采。

用法:
  python core/price_obs.py snapshot [--pages 8]     # 独立抓一轮全池快照
  python core/price_obs.py show <market_hash_name> [--days 30] [--json]
  python core/price_obs.py stats
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime

import requests

from paths import DATA_DIR

CSQAQ = "https://api.csqaq.com/api/v1"
NET_DEFAULT = 0.8696
OBS_DEFAULT_DB = "price_obs.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

CREATE TABLE IF NOT EXISTS market_snaps (
  ts_epoch     INTEGER NOT NULL,
  ts           TEXT NOT NULL,
  name         TEXT NOT NULL,
  cn_name      TEXT,
  csqaq_id     TEXT,
  template_id  TEXT,
  buff_id      TEXT,
  yyyp_ask     REAL,
  yyyp_ask_num INTEGER,
  yyyp_bid     REAL,
  yyyp_bid_num INTEGER,
  buff_ask     REAL,
  buff_ask_num INTEGER,
  buff_bid     REAL,
  buff_bid_num INTEGER,
  steam_ask    REAL,
  steam_ask_num INTEGER,
  steam_bid    REAL,
  steam_bid_num INTEGER,
  turnover     REAL,
  ratio_yyyp   REAL,
  ratio_buff   REAL,
  ratio_bid_yyyp REAL,
  ratio_bid_buff REAL,
  max_price    REAL,
  PRIMARY KEY (ts_epoch, name)
);
CREATE INDEX IF NOT EXISTS idx_ms_name_ts ON market_snaps(name, ts_epoch);
CREATE INDEX IF NOT EXISTS idx_ms_ts ON market_snaps(ts_epoch);

CREATE TABLE IF NOT EXISTS observations (
  ts_epoch INTEGER NOT NULL,
  ts       TEXT NOT NULL,
  name     TEXT NOT NULL,
  kind     TEXT NOT NULL,
  value    REAL,
  meta     TEXT,
  PRIMARY KEY (ts_epoch, name, kind)
);
CREATE INDEX IF NOT EXISTS idx_obs_name_kind ON observations(name, kind, ts_epoch);

CREATE TABLE IF NOT EXISTS holdings_snaps (
  ts_epoch   INTEGER NOT NULL,
  ts         TEXT NOT NULL,
  name       TEXT NOT NULL,
  cn_name    TEXT,
  qty        INTEGER,
  yyyp       REAL,
  steam      REAL,
  ratio      REAL,
  yyyp_bid   REAL,
  steam_ref  REAL,
  PRIMARY KEY (ts_epoch, name)
);
CREATE INDEX IF NOT EXISTS idx_hold_name_ts ON holdings_snaps(name, ts_epoch);

CREATE TABLE IF NOT EXISTS decisions (
  id             INTEGER PRIMARY KEY AUTOINCREMENT,
  ts             TEXT NOT NULL,
  ts_epoch       INTEGER NOT NULL,
  name           TEXT NOT NULL,
  cn_name        TEXT,
  action         TEXT NOT NULL,
  reason_codes   TEXT,
  reasons_json   TEXT,
  ratio          REAL,
  ratio_fresh    REAL,
  ratio_signal   REAL,
  fresh_ask      REAL,
  qty            INTEGER,
  max_qty        INTEGER,
  venue          TEXT,
  exit_expected  REAL,
  expected_profit REAL,
  steam_sell     REAL,
  deal7          REAL,
  weekly_decay   REAL,
  spike          INTEGER,
  turnover       REAL,
  bid_ask        REAL,
  route          TEXT,
  order_price    REAL,
  bid_price      REAL,
  bid_source     TEXT,
  ratio_ask      REAL,
  ratio_bid      REAL,
  bid_target_price REAL,
  steam_price_now REAL,
  steam_weekly_decay REAL,
  steam_pred7    REAL,
  listed_weeks   REAL,
  raw_json       TEXT
);
CREATE INDEX IF NOT EXISTS idx_dec_name_ts ON decisions(name, ts_epoch);
CREATE INDEX IF NOT EXISTS idx_dec_ts ON decisions(ts_epoch);

CREATE TABLE IF NOT EXISTS trades (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  ts       TEXT NOT NULL,
  ts_epoch INTEGER NOT NULL,
  name     TEXT NOT NULL,
  side     TEXT NOT NULL,
  price    REAL,
  qty      INTEGER,
  venue    TEXT,
  fee      REAL DEFAULT 0,
  note     TEXT
);
CREATE INDEX IF NOT EXISTS idx_trades_name ON trades(name, ts_epoch);

CREATE TABLE IF NOT EXISTS forward_outcomes (
  decision_id    INTEGER PRIMARY KEY,
  name           TEXT,
  signal_ts_epoch INTEGER,
  entry_ask      REAL,
  entry_ratio    REAL,
  exit_ts_epoch  INTEGER,
  exit_ask       REAL,
  ask_ret        REAL,
  steam_exit_ret REAL,
  bid_ret        REAL,
  ratio_t0       REAL,
  ratio_t7       REAL,
  ratio_change   REAL,
  benchmark_ret  REAL,
  excess_ret     REAL,
  status         TEXT NOT NULL,
  computed_ts    TEXT
);
"""


# ---------------------------------------------------------------------------
# 基础连接 / 时间 / 数值
# ---------------------------------------------------------------------------

def db_path(cfg=None):
    """观测库路径:cfg['obs_db'](相对路径按 data/ 解析),默认 data/price_obs.db"""
    p = (cfg or {}).get("obs_db")
    if p:
        return p if os.path.isabs(p) else os.path.join(DATA_DIR, p)
    return os.path.join(DATA_DIR, OBS_DEFAULT_DB)


_DECISION_NEW_COLS = [
    ("route", "TEXT"), ("order_price", "REAL"), ("bid_price", "REAL"),
    ("bid_source", "TEXT"), ("ratio_ask", "REAL"), ("ratio_bid", "REAL"),
    ("bid_target_price", "REAL"), ("steam_price_now", "REAL"),
    ("steam_weekly_decay", "REAL"), ("steam_pred7", "REAL"),
    ("listed_weeks", "REAL"),
]


def _migrate(con):
    """旧库平滑加列(decisions 后续扩展字段)"""
    have = {r[1] for r in con.execute("pragma table_info(decisions)").fetchall()}
    for name, typ in _DECISION_NEW_COLS:
        if name not in have:
            con.execute(f"alter table decisions add column {name} {typ}")
    con.commit()


def connect(path=None, cfg=None):
    """打开观测库并建表(幂等);path 优先,其次 cfg['obs_db']"""
    p = path or db_path(cfg)
    os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
    con = sqlite3.connect(p)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def _iso(ts_epoch):
    return datetime.fromtimestamp(ts_epoch).isoformat(timespec="seconds")


def _num(v):
    if v is None or v == "":
        return None
    try:
        return float(str(v).replace("\xa5", "").strip())
    except (TypeError, ValueError):
        return None


def _int(v):
    x = _num(v)
    return int(x) if x is not None else None


def _get_meta(con, key):
    row = con.execute("select value from meta where key=?", (key,)).fetchone()
    if not row:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def _set_meta(con, key, value):
    con.execute("insert or replace into meta(key, value) values(?, ?)",
                (key, str(value)))


def _net(cfg):
    return float((cfg or {}).get("net_multiplier", NET_DEFAULT))


# ---------------------------------------------------------------------------
# 写入:全池快照 / 信号 / 持仓
# ---------------------------------------------------------------------------

def _row_ratios(it, net):
    yyyp = _num(it.get("yyyp_sell_price"))
    buff = _num(it.get("buff_sell_price"))
    steam_ask = _num(it.get("steam_sell_price"))
    steam_bid = _num(it.get("steam_buy_price"))

    def r(ask, ref):
        if ask and ref and ref > 0:
            return round(ask / (ref * net), 4)
        return None

    return {
        "ratio_yyyp": r(yyyp, steam_ask),
        "ratio_buff": r(buff, steam_ask),
        "ratio_bid_yyyp": r(yyyp, steam_bid),
        "ratio_bid_buff": r(buff, steam_bid),
    }


def record_exchange_rows(cfg, rows, ts_epoch=None, con=None):
    """把 csqaq exchange_detail 原始行写入 market_snaps(不做节流),返回写入条数"""
    if not rows:
        return 0
    ts_epoch = int(ts_epoch if ts_epoch is not None else time.time())
    ts = _iso(ts_epoch)
    net = _net(cfg)
    own = con is None
    con = con or connect(cfg=cfg)
    vals = []
    for it in rows:
        name = (it.get("market_hash_name") or "").strip()
        if not name:
            continue
        ratios = _row_ratios(it, net)
        vals.append((
            ts_epoch, ts, name,
            it.get("name") or "",
            str(it.get("id") or ""),
            str(it.get("yyyp_id") or ""),
            str(it.get("buff_id") or ""),
            _num(it.get("yyyp_sell_price")), _int(it.get("yyyp_sell_num")),
            _num(it.get("yyyp_buy_price")), _int(it.get("yyyp_buy_num")),
            _num(it.get("buff_sell_price")), _int(it.get("buff_sell_num")),
            _num(it.get("buff_buy_price")), _int(it.get("buff_buy_num")),
            _num(it.get("steam_sell_price")), _int(it.get("steam_sell_num")),
            _num(it.get("steam_buy_price")), _int(it.get("steam_buy_num")),
            _num(it.get("turnover_number")),
            ratios["ratio_yyyp"], ratios["ratio_buff"],
            ratios["ratio_bid_yyyp"], ratios["ratio_bid_buff"],
            _num(it.get("max_price")),
        ))
    if vals:
        con.executemany(
            "insert or replace into market_snaps("
            "ts_epoch, ts, name, cn_name, csqaq_id, template_id, buff_id,"
            "yyyp_ask, yyyp_ask_num, yyyp_bid, yyyp_bid_num,"
            "buff_ask, buff_ask_num, buff_bid, buff_bid_num,"
            "steam_ask, steam_ask_num, steam_bid, steam_bid_num,"
            "turnover, ratio_yyyp, ratio_buff, ratio_bid_yyyp, ratio_bid_buff,"
            "max_price) values (" + ",".join("?" * 25) + ")", vals)
        con.commit()
    if own:
        con.close()
    return len(vals)


def record_scan_rows(cfg, rows, now_ts=None, con=None, force=False):
    """买侧扫描回调:按 obs_interval_min 节流后落库,返回写入条数(0=未到间隔/空)"""
    if not cfg.get("obs_enable", True):
        return 0
    if not rows:
        return 0
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or connect(cfg=cfg)
    last = _get_meta(con, "last_scan_ts")
    interval = int(cfg.get("obs_interval_min", 60)) * 60
    if not force and last is not None and now_ts - last < interval:
        if own:
            con.close()
        return 0
    n = record_exchange_rows(cfg, rows, ts_epoch=now_ts, con=con)
    if n:
        _set_meta(con, "last_scan_ts", now_ts)
        con.commit()
    if own:
        con.close()
    return n


def record_signals(cfg, candidates, now_ts=None, con=None):
    """记录买侧候选的关键观测信号(实时卖一/成交价7/趋势/修正比值等)"""
    if not cfg.get("obs_enable", True) or not candidates:
        return 0
    now_ts = int(now_ts if now_ts is not None else time.time())
    ts = _iso(now_ts)
    own = con is None
    con = con or connect(cfg=cfg)
    vals = []
    for c in candidates:
        name = (c.get("name") or "").strip()
        if not name:
            continue
        venue = c.get("venue") or "UUYP"
        trend = c.get("trend") or {}
        kinds = {
            "fresh_ask": (c.get("fresh_ask"), venue + ("~snap" if c.get("snap") else "")),
            "fresh_ratio": (c.get("fresh_ratio"), venue),
            "ratio_signal": (c.get("ratio_signal"), ""),
            "ratio_ask": (c.get("ratio_ask"), ""),
            "ratio_bid": (c.get("ratio_bid"), ""),
            "exit_expected": (c.get("exit_expected"), ""),
            "deal7": (c.get("deal7"), ""),
            "weekly_decay": (trend.get("weekly_decay"), ""),
            "steam_price_now": (c.get("steam_price_now"), ""),
            "steam_pred7": (c.get("steam_pred7"), ""),
            "steam_weekly_decay": (c.get("steam_weekly_decay"), ""),
            "steam_trades_used": (c.get("steam_trades_used"), ""),
            "steam_decay_weeks_used": (c.get("steam_decay_weeks_used"), ""),
            "steam_price_raw": (c.get("steam_price_raw"), ""),
            "steam_avg_trade_age_days": (c.get("steam_avg_trade_age_days"), ""),
            "steam_outliers_removed": (c.get("steam_outliers_removed"), ""),
            "listed_weeks": (c.get("listed_weeks"), ""),
            "bid_price": (c.get("bid_price"), c.get("bid_source") or ""),
            "bid_target_price": (c.get("bid_target_price"), ""),
            "spike_rise": (trend.get("spike_rise"), ""),
            "spike_base": (trend.get("spike_base"), ""),
            "turnover": (c.get("turnover"), ""),
            "bid_ask": (c.get("bid_ask"), ""),
            "qty": (c.get("qty"), ""),
        }
        for kind, (val, meta) in kinds.items():
            v = _num(val)
            if v is None:
                continue
            vals.append((now_ts, ts, name, kind, v, meta or ""))
    if vals:
        con.executemany(
            "insert or replace into observations(ts_epoch, ts, name, kind, value, meta)"
            " values (?,?,?,?,?,?)", vals)
        con.commit()
    if own:
        con.close()
    return len(vals)


def record_holdings(cfg, rows, now_ts=None, con=None, force=False):
    """记录持仓价格快照(来自 watcher build_rows),按间隔节流,返回写入条数"""
    if not cfg.get("obs_enable", True) or not rows:
        return 0
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or connect(cfg=cfg)
    last = _get_meta(con, "last_holdings_ts")
    interval = int(cfg.get("obs_holdings_interval_min",
                           cfg.get("obs_interval_min", 60))) * 60
    if not force and last is not None and now_ts - last < interval:
        if own:
            con.close()
        return 0
    ts = _iso(now_ts)
    by_name = {}
    for row in rows:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        rec = by_name.setdefault(name, {
            "cn_name": row.get("cn") or "", "qty": 0,
            "yyyp": None, "steam": None, "ratio": None,
            "yyyp_bid": None, "steam_ref": None,
        })
        rec["qty"] += 1
        if not rec["cn_name"] and row.get("cn"):
            rec["cn_name"] = row.get("cn")
        for k in ("yyyp", "steam", "ratio", "yyyp_bid", "steam_ref"):
            v = _num(row.get(k))
            if v is None:
                continue
            cur = rec[k]
            if cur is None:
                rec[k] = v
            elif k in ("yyyp", "steam", "steam_ref"):
                rec[k] = min(cur, v)
            elif k == "yyyp_bid":
                rec[k] = max(cur, v)
    vals = [(now_ts, ts, name, r["cn_name"], r["qty"], r["yyyp"], r["steam"],
             r["ratio"], r["yyyp_bid"], r["steam_ref"]) for name, r in by_name.items()]
    if vals:
        con.executemany(
            "insert or replace into holdings_snaps("
            "ts_epoch, ts, name, cn_name, qty, yyyp, steam, ratio, yyyp_bid, steam_ref)"
            " values (?,?,?,?,?,?,?,?,?,?)", vals)
        _set_meta(con, "last_holdings_ts", now_ts)
        con.commit()
    if own:
        con.close()
    return len(vals)


# ---------------------------------------------------------------------------
# 独立抓取(csqaq exchange_detail 全池)
# ---------------------------------------------------------------------------

_BIND_TS = {"t": 0.0}


def _csqaq_bind(cfg):
    """绑定当前出口 IP 到 csqaq token(30s 节流,失败不致命)"""
    if time.time() - _BIND_TS["t"] < 30:
        return
    try:
        r = requests.post(CSQAQ + "/sys/bind_local_ip", json={},
                          headers={"ApiToken": cfg["csqaq_token"]}, timeout=20).json()
        print(f"[csqaq] IP绑定: {r.get('data') or r.get('msg')}")
        _BIND_TS["t"] = time.time()
    except Exception as e:  # noqa
        print(f"[csqaq] IP绑定跳过: {e}")
    time.sleep(2)


def _csqaq_post(cfg, path, payload):
    hdr = {"ApiToken": cfg["csqaq_token"], "Content-Type": "application/json"}
    last = None
    for i in range(3):
        try:
            r = requests.post(CSQAQ + path, json=payload, headers=hdr, timeout=30)
            if r.status_code == 429:
                time.sleep(10 * (i + 1))
                continue
            return r.json()
        except Exception as e:  # noqa
            last = e
            time.sleep(3)
    return {"code": None, "msg": str(last)}


def fetch_exchange_rows(cfg, pages=None, log_fn=None):
    """拉取 csqaq 挂刀榜原始行(按折扣深度排序,全池分页)"""
    log = log_fn or (lambda s: print(s))
    if not cfg.get("csqaq_token"):
        log("[price_obs] 缺少 csqaq_token,跳过快照")
        return []
    _csqaq_bind(cfg)
    pages = int(pages or cfg.get("obs_pages", 8))
    out = []
    for page in range(1, pages + 1):
        r = _csqaq_post(cfg, "/info/exchange_detail", {
            "page_index": page, "res": 0, "platforms": "BUFF-YYYP",
            "sort_by": 1,
            "min_price": cfg.get("min_price", 10),
            "max_price": cfg.get("max_price", 5000),
            "turnover": cfg.get("min_turnover", 10)})
        if r.get("code") != 200:
            log(f"[price_obs] 快照 page {page} 失败: {r.get('msg')}")
            break
        rows = r.get("data") or []
        if not rows:
            break
        out.extend(rows)
        if len(rows) < 50:
            break
        time.sleep(1.2)
    return out


def maybe_auto(cfg, now_ts=None, log_fn=None, con=None):
    """调度内兜底:到间隔但本轮还没有快照时,独立拉一轮全池快照。
    买侧扫描已通过 record_scan_rows 落库时,这里因节流自动跳过(零重复请求)。"""
    if not cfg.get("obs_enable", True):
        return 0
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or connect(cfg=cfg)
    last = _get_meta(con, "last_scan_ts")
    interval = int(cfg.get("obs_interval_min", 60)) * 60
    if last is not None and now_ts - last < interval:
        if own:
            con.close()
        return 0
    if own:
        con.close()  # fetch 慢,网络期间不占连接
    rows = fetch_exchange_rows(cfg, log_fn=log_fn)
    if not rows:
        return 0
    n = record_scan_rows(cfg, rows, now_ts=now_ts, con=con, force=True)
    if own:
        con.close()
    if n and log_fn:
        log_fn(f"[price_obs] 快照落库 {n} 条 @ {_iso(now_ts)}")
    return n


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

def item_history(cfg, name, days=30, con=None, now_ts=None):
    """某品种的挂刀快照历史(按 market_hash_name 或中文名匹配)"""
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or connect(cfg=cfg)
    start = now_ts - int(days) * 86400
    rows = con.execute(
        "select * from market_snaps where (name=? or cn_name=?) and ts_epoch>=?"
        " order by ts_epoch", (name, name, start)).fetchall()
    out = [dict(r) for r in rows]
    if own:
        con.close()
    return out


def observations_for(cfg, name, days=30, kinds=None, con=None, now_ts=None):
    """某品种的信号观测记录"""
    now_ts = int(now_ts if now_ts is not None else time.time())
    own = con is None
    con = con or connect(cfg=cfg)
    start = now_ts - int(days) * 86400
    sql = ("select ts_epoch, ts, kind, value, meta from observations"
           " where name=? and ts_epoch>=?")
    args = [name, start]
    if kinds:
        sql += " and kind in (" + ",".join("?" * len(kinds)) + ")"
        args.extend(list(kinds))
    sql += " order by ts_epoch, kind"
    rows = con.execute(sql, args).fetchall()
    out = [dict(r) for r in rows]
    if own:
        con.close()
    return out


def stats(cfg=None, con=None):
    own = con is None
    con = con or connect(cfg=cfg)
    def one(sql):
        row = con.execute(sql).fetchone()
        return row[0] if row else None
    res = {
        "market_snaps": one("select count(*) from market_snaps"),
        "market_items": one("select count(distinct name) from market_snaps"),
        "first_snap_ts": one("select min(ts) from market_snaps"),
        "last_snap_ts": one("select max(ts) from market_snaps"),
        "observations": one("select count(*) from observations"),
        "holdings_snaps": one("select count(*) from holdings_snaps"),
        "decisions": one("select count(*) from decisions"),
        "trades": one("select count(*) from trades"),
        "outcomes": one("select count(*) from forward_outcomes where status='done'"),
    }
    if own:
        con.close()
    return res


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _load_cfg_file():
    from paths import CONFIG_FILE
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


def main():
    ap = argparse.ArgumentParser(description="价格观测:落库/查询挂刀行情时间序列")
    sub = ap.add_subparsers(dest="cmd")

    p_snap = sub.add_parser("snapshot", help="独立抓一轮 csqaq 全池快照并落库")
    p_snap.add_argument("--pages", type=int, default=None)

    p_show = sub.add_parser("show", help="查看某品种历史快照")
    p_show.add_argument("name")
    p_show.add_argument("--days", type=int, default=30)
    p_show.add_argument("--json", action="store_true")

    sub.add_parser("stats", help="观测库概况")

    args = ap.parse_args()
    cfg = _load_cfg_file()

    if args.cmd == "snapshot":
        rows = fetch_exchange_rows(cfg, pages=args.pages)
        n = record_exchange_rows(cfg, rows, ts_epoch=time.time())
        con = connect(cfg=cfg)
        if n:
            _set_meta(con, "last_scan_ts", int(time.time()))
            con.commit()
        con.close()
        print(f"[price_obs] 抓取 {len(rows)} 行,写入 {n} 条")
        return
    if args.cmd == "show":
        hist = item_history(cfg, args.name, days=args.days)
        obs = observations_for(cfg, args.name, days=args.days)
        if args.json:
            print(json.dumps({"market": hist, "observations": obs},
                             ensure_ascii=False, indent=2))
            return
        if not hist and not obs:
            print(f"无记录: {args.name}(近 {args.days} 天)")
            return
        print(f"== 挂刀快照 {args.name}(近 {args.days} 天,{len(hist)} 条)==")
        for r in hist:
            print(f"{r['ts'][:19]}  卖一 UUYP {r['yyyp_ask']} BUFF {r['buff_ask']} "
                  f"Steam {r['steam_ask']} | 买一 UUYP {r['yyyp_bid']} "
                  f"BUFF {r['buff_bid']} Steam {r['steam_bid']} | 成交 {r['turnover']} "
                  f"| 比值卖 {r['ratio_yyyp']} 买 {r['ratio_bid_yyyp']}")
        if obs:
            print(f"== 信号观测({len(obs)} 条,仅候选/买入扫描时记录)==")
            for r in obs:
                print(f"{r['ts'][:19]}  {r['kind']:<14} {r['value']}  {r.get('meta') or ''}")
        return
    if args.cmd == "stats":
        for k, v in stats(cfg).items():
            print(f"{k:<16} {v}")
        return
    ap.print_help()


if __name__ == "__main__":
    main()
