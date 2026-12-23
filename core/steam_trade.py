"""Steam 交易报价(Phase A 半自动):自动接/发报价 + 手机确认微信提醒。

- 只使用交易主账号 Web 会话(steam_session role=trade),不需要 identity_secret / 密码
- 接/发报价后若 Steam 要求手机确认,返回 status=needs_confirm 并通过 WxPusher 提醒人工确认
- 无网络依赖时可按普通函数单测(所有 HTTP 走 steam_session.http_get/http_post)
"""
import json
import re
from urllib.parse import parse_qs, urlparse

import steam_session

COMMUNITY = "https://steamcommunity.com"
ROLE = steam_session.ROLE_TRADE
UA = steam_session.UA


class SteamTradeError(RuntimeError):
    pass


def account_id_to_steamid64(account_id):
    """Steam 交易链接里的 partner(32位 accountid) → steamid64"""
    account_id = str(account_id).strip()
    if len(account_id) == 17 and account_id.isdigit():
        return account_id
    if not account_id.isdigit():
        raise SteamTradeError(f"无效的 Steam partner: {account_id!r}")
    return str(int(account_id) + 76561197960265728)


def parse_trade_url(url):
    """解析买家交易链接 → (steamid64, token)"""
    q = parse_qs(urlparse((url or "").strip()).query)
    partner = (q.get("partner") or [""])[0].strip()
    token = (q.get("token") or [""])[0].strip()
    if not partner:
        raise SteamTradeError("交易链接缺少 partner 参数")
    return account_id_to_steamid64(partner), token


def _session_ready(cfg):
    access = steam_session.ensure_session(cfg, role=ROLE)
    if not access:
        raise SteamTradeError("Steam 交易主账号未配置有效会话(data/steam_cookie.txt)")
    sid = steam_session.sessionid(ROLE)
    if not sid:
        raise SteamTradeError("缺少 Steam sessionid(data/steam_sessionid.txt)")
    return access, sid


def _push(cfg, title, content, notify_fn=None):
    if notify_fn:
        return notify_fn(cfg, title, content)
    try:
        from watcher_inv import notify as _notify
        return _notify(cfg, title, content)
    except Exception:  # noqa
        return False


def _notify_confirm(cfg, action, offer_id, context="", notify_fn=None):
    title = f"Steam 报价待手机确认（{action}）"
    lines = [f"动作: {action}",
             f"报价ID: {offer_id}"]
    if context:
        lines.append(context)
    lines.append("请打开 Steam 手机 App → 确认 → 找到该报价并确认。")
    lines.append(f"链接: {COMMUNITY}/tradeoffer/{offer_id}/")
    return _push(cfg, title, "\n".join(lines), notify_fn=notify_fn)


def _post_json(url, fields, cfg, access, referer=None, timeout=30):
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": COMMUNITY,
        "Referer": referer or (COMMUNITY + "/"),
    }
    r = steam_session.http_post(url, cfg=cfg, cookie=access, fields=fields,
                                headers=headers, timeout=timeout, role=ROLE)
    # 响应若刷新了登录令牌,落盘保存
    try:
        new_ck = r.cookies.get("steamLoginSecure")
    except Exception:  # noqa
        new_ck = None
    if new_ck and new_ck != access:
        steam_session.save_access(new_ck, role=ROLE)
    try:
        d = r.json()
    except Exception:  # noqa
        raise SteamTradeError(f"Steam 返回非 JSON(HTTP {getattr(r, 'status_code', '?')})")
    if not isinstance(d, dict):
        raise SteamTradeError("Steam 返回异常(非 JSON 对象)")
    return d, getattr(r, "status_code", 0)


def get_trade_offer_partner(offer_id, cfg):
    """从报价页面解析对方 SteamID64;顺带识别新设备保护/失效"""
    offer_id = str(offer_id).strip()
    if not offer_id.isdigit():
        raise SteamTradeError(f"无效的报价ID: {offer_id!r}")
    access, _sid = _session_ready(cfg)
    url = f"{COMMUNITY}/tradeoffer/{offer_id}/"
    r = steam_session.http_get(
        url, cfg=cfg, cookie=access, follow=True, timeout=30, role=ROLE,
        headers={"User-Agent": UA, "Accept": "text/html,application/xhtml+xml"})
    text = getattr(r, "text", "") or ""
    if getattr(r, "status_code", 0) != 200:
        raise SteamTradeError(f"获取报价页面失败 HTTP {getattr(r, 'status_code', '?')}")
    if "You have logged in from a new device" in text:
        raise SteamTradeError("Steam 账号处于新设备 7 天交易保护期")
    m = re.search(r"g_ulTradePartnerSteamID\s*=\s*['\"](\d+)['\"]", text)
    if not m:
        raise SteamTradeError("未解析到交易对方 SteamID(报价可能已失效或会话异常)")
    return m.group(1)


def accept_trade_offer(offer_id, cfg, context="", notify_fn=None):
    """接受收到的交易报价。返回 dict:
    status = accepted / needs_confirm / needs_email_confirm / error"""
    offer_id = str(offer_id).strip()
    if not offer_id.isdigit():
        raise SteamTradeError(f"无效的报价ID: {offer_id!r}")
    access, sid = _session_ready(cfg)
    partner = get_trade_offer_partner(offer_id, cfg)
    page_url = f"{COMMUNITY}/tradeoffer/{offer_id}/"
    fields = {
        "sessionid": sid,
        "tradeofferid": offer_id,
        "serverid": "1",
        "partner": partner,
        "captcha": "",
    }
    d, _status = _post_json(
        f"{COMMUNITY}/tradeoffer/{offer_id}/accept", fields, cfg, access,
        referer=page_url)
    err = d.get("strError") or d.get("message")
    if err:
        return {"status": "error", "offer_id": offer_id, "error": str(err),
                "context": context, "raw": d}
    if d.get("needs_mobile_confirmation"):
        sent = _notify_confirm(cfg, "接受报价", offer_id, context, notify_fn=notify_fn)
        return {"status": "needs_confirm", "offer_id": offer_id,
                "context": context, "notified": bool(sent), "raw": d}
    if d.get("needs_email_confirmation"):
        sent = _push(cfg, "Steam 报价待邮箱确认",
                     f"已接受报价 {offer_id}\n{context or ''}\n请去邮箱完成确认。",
                     notify_fn=notify_fn)
        return {"status": "needs_email_confirm", "offer_id": offer_id,
                "context": context, "notified": bool(sent), "raw": d}
    return {"status": "accepted", "offer_id": offer_id, "context": context,
            "tradeid": d.get("tradeid"), "raw": d}


def send_trade_offer(partner_steamid, token, asset_ids, cfg, message="",
                     context="", notify_fn=None):
    """向对方发送饰品交易报价(对方无需先报价,凭交易链接 token)。
    asset_ids: 我方要送出的 Steam assetid 列表(730/2)。返回 status:
    sent / needs_confirm / needs_email_confirm / error"""
    partner = account_id_to_steamid64(partner_steamid)
    asset_ids = [str(a).strip() for a in (asset_ids or []) if str(a).strip()]
    if not asset_ids:
        raise SteamTradeError("send_trade_offer 需要至少一个 assetid")
    access, sid = _session_ready(cfg)
    assets = [{"appid": "730", "contextid": "2", "amount": "1", "assetid": a}
              for a in asset_ids]
    offer = {
        "newversion": True,
        "version": 4,
        "me": {"assets": assets, "currency": [], "ready": False},
        "them": {"assets": [], "currency": [], "ready": False},
    }
    fields = {
        "sessionid": sid,
        "serverid": "1",
        "partner": partner,
        "tradeoffermessage": message or "",
        "json_tradeoffer": json.dumps(offer, separators=(",", ":")),
        "captcha": "",
        "trade_offer_create_params": json.dumps(
            {"trade_offer_access_token": token or ""}, separators=(",", ":")),
    }
    partner_accountid = str(int(partner) - 76561197960265728)
    referer = f"{COMMUNITY}/tradeoffer/new/?partner={partner_accountid}"
    d, _status = _post_json(f"{COMMUNITY}/tradeoffer/new/send", fields,
                            cfg, access, referer=referer)
    err = d.get("strError") or d.get("message")
    if err:
        return {"status": "error", "error": str(err), "context": context, "raw": d}
    offer_id = str(d.get("tradeofferid") or d.get("tradeid") or "")
    if d.get("needs_mobile_confirmation"):
        sent = _notify_confirm(cfg, "发送报价", offer_id or "（未返回ID）",
                               context, notify_fn=notify_fn)
        return {"status": "needs_confirm", "offer_id": offer_id,
                "context": context, "notified": bool(sent), "raw": d}
    if d.get("needs_email_confirmation"):
        sent = _push(cfg, "Steam 报价待邮箱确认",
                     f"已发送报价 {offer_id}\n{context or ''}\n请去邮箱完成确认。",
                     notify_fn=notify_fn)
        return {"status": "needs_email_confirm", "offer_id": offer_id,
                "context": context, "notified": bool(sent), "raw": d}
    if not offer_id:
        return {"status": "error", "error": "响应缺少 tradeofferid",
                "context": context, "raw": d}
    return {"status": "sent", "offer_id": offer_id, "context": context, "raw": d}
