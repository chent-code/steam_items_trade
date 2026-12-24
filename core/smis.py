#!/usr/bin/env python3
"""smis.club 行情客户端（发现层数据源）。

smis.club 前端 Vite/React，后端 /api 闭源；行情查询接口使用前端生成的请求头：
  Auth  = Base64(AES-128-CBC(str(毫秒时间戳), key=iv="CMDDTYDF&WY196KJ", PKCS7))
  Auth2 = 固定 UUID 3d4b7647-283e-5f5b-8c1c-65ff8b166e97

接口:
  POST /api/commodity/exchange  挂刀行情列表（platforms/价格/成交量/比例过滤，pageSize<=50，按比例升序）
  GET  /api/commodity/{id}      饰品详情

抓取失败时尝试读取 data/smis_cache.json（默认 120 分钟内有效），避免第三方波动阻断扫描。
"""
import base64
import json
import os
import time

import requests

from paths import DATA_DIR

BASE = "https://smis.club"
KEY = b"CMDDTYDF&WY196KJ"
AUTH2 = "3d4b7647-283e-5f5b-8c1c-65ff8b166e97"
DEFAULT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def auth_header(now_ms=None):
    """生成前端同款 Auth 头(时间戳毫秒级 AES-CBC 加密后 Base64)"""
    try:
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except ImportError as e:  # pragma: no cover
        raise RuntimeError("缺少 cryptography 依赖: pip install cryptography") from e
    ts = str(int(now_ms if now_ms is not None else time.time() * 1000)).encode()
    padder = padding.PKCS7(128).padder()
    data = padder.update(ts) + padder.finalize()
    enc = Cipher(algorithms.AES(KEY), modes.CBC(KEY)).encryptor()
    ct = enc.update(data) + enc.finalize()
    return base64.b64encode(ct).decode()


def _headers(referer="https://smis.club/exchange"):
    return {
        "Auth": auth_header(),
        "Auth2": AUTH2,
        "Referer": referer,
        "Origin": BASE,
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_UA,
    }


def build_exchange_body(cfg, page=1, page_size=50):
    """按我们的购买策略构造 /api/commodity/exchange 请求体:
    CS2 + UUYP/BUFF + 平台价 [min_price, buy_max_item_price] + 成交量/比例粗筛。
    smis 返回的 extremeRatio / *ToSteamBySellRatio = 平台价 ÷ (Steam卖一 × 0.8696)，
    按比例升序；model=0 对应「换 Steam 余额 + Steam 挂底价」方向(平台买→Steam卖)。"""
    cfg = cfg or {}
    min_price = cfg.get("min_price", 10)
    max_price = cfg.get("buy_max_item_price", 100)
    min_turn = cfg.get("min_turnover", 10)
    max_rate = cfg.get("smis_max_ratio", cfg.get("prefilter_ratio_max", 1.0))
    return {
        "model": 0,
        "platforms": ["buff", "uuyp"],
        "appid": None,
        "buffLimit": 9999999, "buffTax": 0.015,
        "c5Limit": 100, "c5Tax": 0.01,
        "ecoLimit": 9999999, "ecoTax": 0,
        "igxeLimit": 9999999, "igxeTax": 0.006,
        "uuypLimit": 9999999, "uuypTax": 0.01,
        "minPrice": str(min_price),
        "maxPrice": float(max_price),
        "minRate": 0,
        "maxRate": str(max_rate),
        "minTransactionQuantity": str(min_turn),
        "minWeekGrowthRate": -1,
        "maxWeekGrowthRate": 1,
        "pageNum": int(page),
        "pageSize": int(page_size),
    }


def _cache_path(cfg=None):
    p = (cfg or {}).get("smis_cache_file")
    if p:
        return p if os.path.isabs(p) else os.path.join(DATA_DIR, p)
    return os.path.join(DATA_DIR, "smis_cache.json")


def _load_cache(cfg, max_age_sec):
    p = _cache_path(cfg)
    try:
        with open(p, encoding="utf-8") as f:
            obj = json.load(f)
        if time.time() - float(obj.get("ts", 0)) <= max_age_sec:
            items = obj.get("items")
            return items if isinstance(items, list) else None
    except Exception:  # noqa
        pass
    return None


def _save_cache(cfg, items):
    p = _cache_path(cfg)
    try:
        os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(), "items": items}, f, ensure_ascii=False)
        os.replace(tmp, p)
    except Exception:  # noqa
        pass


def exchange_page(cfg, page=1, page_size=50, timeout=None, retries=2):
    """请求一页 smis exchange 列表；失败返回 None"""
    body = build_exchange_body(cfg, page=page, page_size=page_size)
    timeout = float(timeout or (cfg or {}).get("smis_timeout", 15))
    for i in range(max(1, retries)):
        try:
            r = requests.post(BASE + "/api/commodity/exchange", json=body,
                              headers=_headers(), timeout=timeout)
            if r.status_code != 200:
                time.sleep(0.8 * (i + 1))
                continue
            j = r.json()
            if str(j.get("code")) != "200":
                last_msg = j.get("message")
                time.sleep(0.8 * (i + 1))
                continue
            d = j.get("data")
            return d if isinstance(d, list) else []
        except Exception:  # noqa
            time.sleep(0.8 * (i + 1))
    return None


def fetch_exchange(cfg, pages=8, page_size=50, log_fn=None):
    """分页拉取 smis 挂刀行情(已按准确 Steam 卖一算出的比例升序)。
    全部失败时回退到本地缓存(默认 120 分钟内)；返回 (items, source)。"""
    log = log_fn or (lambda s: None)
    pages = max(1, int(pages))
    page_size = min(50, max(1, int(page_size)))
    out, seen = [], set()
    got_page = False
    for page in range(1, pages + 1):
        rows = exchange_page(cfg, page=page, page_size=page_size)
        if rows is None:
            log(f"[smis] 第 {page} 页请求失败")
            break
        got_page = True
        if not rows:
            break
        for it in rows:
            if not isinstance(it, dict):
                continue
            key = it.get("hashName") or it.get("id")
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
        if len(rows) < page_size:
            break
        time.sleep(0.15)
    if got_page and out:
        _save_cache(cfg, out)
        return out, "smis"
    if got_page and not out:
        return [], "smis"
    # 完全失败 → 读缓存兜底
    max_age = float((cfg or {}).get("smis_cache_minutes", 120)) * 60
    cached = _load_cache(cfg, max_age)
    if cached:
        log(f"[smis] 接口不可用,回退本地缓存({len(cached)} 条)")
        return cached, "smis-cache"
    return [], "error"
