#!/usr/bin/env python3
"""UUYP 认证与最小客户端 —— 逐字段复刻 Steamauto 当前可用实现。

关键点(相对 PyPI 精简版的修复):
  1. 所有请求(含登录)携带完整客户端指纹头(App-Version 5.28.3 / uk / DeviceToken / Device-Info 等)
  2. SendSignInSmsCode 请求体含 Area:86 与 Code:""
  3. deviceToken 全程一致(DeviceToken=DeviceId=Sessionid)
"""
import base64
import json
import random
import time
import uuid
from datetime import datetime

import os
import requests

BASE = "https://api.youpin898.com"


class UUTokenExpired(RuntimeError):
    """UUYP 登录令牌过期/被服务端判失效(code 84101)。"""


def token_payload(token):
    """解析 UUYP 网页/App JWT 的 payload(不验签);失败返回 {}。"""
    try:
        parts = (token or "").strip().split(".")
        if len(parts) != 3:
            return {}
        p = parts[1] + "=" * (-len(parts[1]) % 4)
        d = json.loads(base64.urlsafe_b64decode(p))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa
        return {}


def token_exp(token):
    try:
        return int(token_payload(token).get("exp") or 0)
    except (TypeError, ValueError):
        return 0


def token_exp_text(token):
    exp = token_exp(token)
    return datetime.fromtimestamp(exp).strftime("%Y-%m-%d %H:%M:%S") if exp else "未知"


def token_expired(token, margin=0):
    exp = token_exp(token)
    return bool(exp and exp <= time.time() + margin)


def read_chrome_uu_token(profile=None):
    """从本机 Chrome cookie 库读取 UUYP 网页登录写入的 uu_token;失败返回 ''。"""
    try:
        from chrome_cookies import read_chrome_cookies
        cookies = read_chrome_cookies(profile=profile, names=("uu_token",),
                                      host_like="youpin898")
    except Exception:  # noqa
        return ""
    if not cookies:
        return ""
    c = max(cookies, key=lambda x: x.get("expires_utc") or 0)
    return (c.get("value") or "").strip()


def validate_token(token, device_token=""):
    """只读调用 getUserInfo 校验 token → (ok, err)"""
    token = (token or "").strip()
    if not token:
        return False, "token 为空"
    if token_expired(token):
        return False, "token 已过期"
    headers = generate_headers(device_token or rand(32), token)
    try:
        r = requests.get(BASE + "/api/user/Account/getUserInfo",
                         headers=headers, timeout=20)
        j = r.json()
        if not isinstance(j, dict):
            return False, "响应非 JSON 对象"
        code = j.get("Code", j.get("code"))
        if str(code) == "84101":
            return False, "登录信息已失效(84101)"
        d = j.get("Data") or j.get("data") or {}
        if code in (0, "0", 200, "200") and (d.get("UserId") or d.get("userId")):
            return True, ""
        return False, f"code={code} msg={str(j.get('Msg') or j.get('msg'))[:60]}"
    except Exception as e:  # noqa
        return False, f"{type(e).__name__}: {str(e)[:60]}"


def sync_token_from_chrome(cfg, profile=None, log=None):
    """Chrome cookie 里有与配置不同的有效 uu_token 时更新 cfg(不落盘)。
    返回 True=cfg 已被更新。"""
    profile = profile or cfg.get("uu_chrome_profile") or None
    token = read_chrome_uu_token(profile)
    if not token or token == cfg.get("uu_token"):
        return False
    exp = token_exp(token)
    if exp and exp <= time.time():
        return False
    ok, err = validate_token(token, cfg.get("uu_device_token", ""))
    if not ok:
        if log:
            log(f"[uu] Chrome 中的 UUYP 令牌校验失败: {err}")
        return False
    cfg["uu_token"] = token
    if log:
        log(f"[uu] 已从 Chrome 自动导入新 UUYP token(过期 {token_exp_text(token)})")
    return True


def rand(n, upper=False):
    pool = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    s = "".join(random.choice(pool) for _ in range(n))
    return s.upper() if upper else s


def generate_headers(device_token, token=""):
    """与 Steamauto uuyoupinapi 当前版本逐字段一致"""
    return {
        "uk": rand(65),
        "authorization": "Bearer " + token,
        "content-type": "application/json; charset=utf-8",
        "user-agent": "okhttp/3.14.9",
        "App-Version": "5.28.3",
        "AppType": "4",
        "deviceType": "1",
        "package-type": "uuyp",
        "DeviceToken": device_token,
        "DeviceId": device_token,
        "platform": "android",
        "accept-encoding": "gzip",
        "Gameid": "730",
        "Device-Info": json.dumps({
            "deviceId": device_token,
            "deviceType": device_token,
            "hasSteamApp": 1,
            "requestTag": rand(32, upper=True),
            "systemName ": "Android",
            "systemVersion": "15",
        }, ensure_ascii=False),
    }


class UUClient:
    """已登录会话:库存 / 购入订单"""

    def __init__(self, token, device_token):
        self.token = token
        self.token_exp = token_exp(token)
        self.dt = device_token
        self.s = requests.Session()
        self.s.headers.update(generate_headers(device_token, token))
        info = self.call("GET", "/api/user/Account/getUserInfo")
        d = info.get("Data") or info.get("data") or {}
        self.nickname = d.get("NickName", "?")
        self.user_id = d.get("UserId")
        if not self.user_id:
            raise RuntimeError(f"token 校验失败: {info}")

    def call(self, method, path, data=None):
        # 本地先按 JWT exp 提前停手(留 30s 余量),避免过期后继续发请求
        if self.token_exp and time.time() >= self.token_exp - 30:
            raise UUTokenExpired(
                f"UUYP 令牌已于 {token_exp_text(self.token)} 过期，请网页重新登录")
        url = BASE + path
        for attempt in range(3):
            r = self.s.request(method, url, json=data, timeout=30)
            if r.status_code == 429:
                wait = 15 * (attempt + 1)
                print(f"[uu] 429 限频,等待 {wait}s 后重试({attempt + 1}/2): {path}")
                time.sleep(wait)
                continue
            r.raise_for_status()
            j = r.json()
            if isinstance(j, dict) and str(j.get("Code", j.get("code"))) == "84101":
                raise UUTokenExpired(
                    f"UUYP 令牌已失效(84101): {j.get('Msg') or j.get('msg') or ''}")
            return j
        raise RuntimeError(f"429 持续,重试 2 次仍未成功: {path}")

    def inventory(self, refresh=False):
        data = {"pageIndex": 1, "pageSize": 100, "AppType": 4, "IsMerge": 0,
                "Sessionid": self.dt}
        if refresh:
            data["IsRefresh"] = True
            data["RefreshType"] = 2
        rsp = self.call("POST", "/api/commodity/Inventory/GetUserInventoryDataListV3", data)
        body = rsp.get("Data") or rsp.get("data") or {}
        return body.get("ItemsInfos") or []

    def wait_deliver_list(self, debug_dir=None):
        """待发货订单,双通道取并集(按 orderNo 去重),互为兜底:
        A: 专用端点 waitDeliverList(结构最准)
        B: 全量 sell/list 按 orderStatusName 文本客户端过滤
           (外层 orderStatus=140 过滤不可靠:实测 pending 时也可能返回空)
        → (pending, cancels)
        pending: [{order_no, name, price, offer_type, offer_id, status, buyer_uid}]
        cancels: {buyerUserId: 已取消单数}(供惯犯标记)"""
        out, seen = {}, set()
        cancels = {}
        # 通道 A: 专用端点(pageSize 上限 20,超限返回空!)
        try:
            r = self.call("POST", "/api/youpin/bff/trade/sell/page/v1/waitDeliver/waitDeliverList",
                          data={"gameId": 730, "pageIndex": 1, "pageSize": 20, "Sessionid": self.dt})
            d = r.get("Data") or r.get("data") or {}
            for it in (d.get("waitDeliverList") or []):
                ov, cv = it.get("orderInfoVO") or {}, it.get("commodityInfoVO") or {}
                no = str(ov.get("orderNo") or "")
                if no:
                    seen.add(no)
                    out[no] = {"order_no": no,
                               "name": cv.get("commodityName") or cv.get("commodityHashName") or "?",
                               "price": ov.get("amount") or ov.get("price"),
                               "offer_type": ov.get("offerType"),
                               "offer_id": ov.get("tradeOfferId") or ov.get("steamTradeOfferId"),
                               "status": "待发货",
                               "buyer_uid": None}
        except UUTokenExpired:
            raise
        except Exception as e:  # noqa
            print(f"[uu] 待发货通道A失败: {str(e)[:60]}")
        # 通道 B: 全量订单客户端过滤(pageSize 上限 20,超限返回空!)
        try:
            r = self.call("POST", "/api/youpin/bff/trade/sale/v1/sell/list",
                          data={"keys": "", "orderStatus": "", "pageIndex": 1,
                                "pageSize": 20, "Sessionid": self.dt})
            d = r.get("Data") or r.get("data") or {}
            for o in (d.get("orderList") or []):
                st_txt = o.get("orderStatusName") or ""
                # 取消买家统计(惯犯标记用,须在 pending 过滤之前)
                if o.get("orderStatusName") == "已取消" and o.get("buyerUserId"):
                    uid = str(o["buyerUserId"])
                    cancels[uid] = cancels.get(uid, 0) + 1
                if o.get("orderStatus") != 140 and "待发货" not in st_txt:
                    continue
                no = str(o.get("orderNo") or "")
                if no and no not in seen:
                    seen.add(no)
                    pd = o.get("productDetail") or {}
                    out[no] = {"order_no": no,
                               "name": pd.get("commodityName") or "?",
                               "price": o.get("amount") or o.get("price") or o.get("orderAmount"),
                               "offer_type": o.get("offerType"),
                               "offer_id": o.get("tradeOfferId"),
                               "status": st_txt or "待发货",
                               "buyer_uid": str(o.get("buyerUserId") or "")}
        except UUTokenExpired:
            raise
        except Exception as e:  # noqa
            print(f"[uu] 待发货通道B失败: {str(e)[:60]}")
        if debug_dir:
            os.makedirs(debug_dir, exist_ok=True)
            with open(os.path.join(debug_dir, "wait_deliver_raw.json"), "w", encoding="utf-8") as f:
                json.dump({"pending": list(out.values()), "cancels": cancels},
                          f, ensure_ascii=False, indent=1)
        return list(out.values()), cancels

    def get_sell_list(self, game_id=730, debug_dir=None):
        """当前在售列表 → [{commodity_id, steam_asset_id, price, name}](字段防御性提取)"""
        r = self.call("POST", "/api/youpin/bff/new/commodity/v1/commodity/list/sell",
                      data={"gameId": game_id, "pageIndex": 1, "pageSize": 100,
                            "Sessionid": self.dt})
        if debug_dir:
            os.makedirs(debug_dir, exist_ok=True)
            with open(os.path.join(debug_dir, "sell_list_raw.json"), "w", encoding="utf-8") as f:
                json.dump(r, f, ensure_ascii=False, indent=1)
        data = r.get("Data") or r.get("data") or {}
        items = (data.get("commodityInfoList") or data.get("Items")
                 or data.get("items") or data.get("ItemList") or [])
        out = []
        for it in items:
            cid = it.get("Id") or it.get("id") or it.get("CommodityId")
            sid = str(it.get("SteamAssetId") or it.get("steamAssetId") or "")
            raw_price = it.get("Price") or it.get("price") or it.get("sellAmount")
            try:
                price = float(str(raw_price).replace("¥", "")) if raw_price else None
            except (TypeError, ValueError):
                price = None
            name = (it.get("CommodityName") or it.get("CommodityHashName")
                    or it.get("name") or "")
            if cid:
                out.append({"commodity_id": cid, "steam_asset_id": sid,
                            "price": price, "name": name})
        return out

    def change_price(self, assets):
        """批量改价。assets: {UUYP商品Id: 新价格(元)}"""
        item_infos = [{"CommodityId": int(cid), "Price": str(price),
                       "Remark": None, "IsCanSold": True}
                      for cid, price in assets.items()]
        return self.call("PUT", "/api/commodity/Commodity/PriceChangeWithLeaseV2",
                         data={"Commoditys": item_infos})

    def off_shelf(self, commodity_ids):
        ids = ",".join(str(i) for i in commodity_ids)
        return self.call("PUT", "/api/commodity/Commodity/OffShelf",
                         data={"Ids": ids, "IsDeleteCommodityCache": 1,
                               "IsForceOffline": True})

    def sell_items(self, assets):
        """批量上架出售。assets: {SteamAssetId: 价格(元)} → 成功上架数量"""
        item_infos = [{"AssetId": asset, "Price": assets[asset], "Remark": None}
                      for asset in assets]
        rsp = self.call("POST", "/api/commodity/Inventory/SellInventoryWithLeaseV2",
                        data={"GameID": 730, "ItemInfos": item_infos})
        success, failed = 0, []
        for c in rsp.get("Data") or []:
            if c.get("Status") == 1:
                success += 1
            else:
                failed.append(str(c.get("AssetId")))
                print(f"  上架失败 AssetId={c.get('AssetId')}: {c.get('Remark')}")
        return success, failed

    def buy_costs(self, max_pages=6):
        """已完成购入订单 → (costs_name, costs_asset)。price 分→元。"""
        costs_name, costs_asset = {}, {}
        page = 1
        while page <= max_pages:
            r = self.call("POST", "/api/youpin/bff/trade/sale/v1/buy/list", data={
                "keys": "", "orderStatus": 340, "pageIndex": page, "pageSize": 20,
                "presenterId": 0, "sceneType": 0, "Sessionid": self.dt})
            data = r.get("Data") or r.get("data") or {}
            orders = data.get("orderList") or []
            if not orders:
                break
            for od in orders:
                if od.get("orderStatusName") != "已完成":
                    continue
                plist = od.get("productDetailList") or []
                if len(plist) <= 3:
                    for p in plist:
                        name, price = p.get("commodityName"), p.get("price")
                        aid = p.get("assertId") or p.get("commodityId")
                        if name and price:
                            costs_name[name] = float(price) / 100.0
                        if aid and price:
                            costs_asset[str(aid)] = float(price) / 100.0
                else:  # 大宗订单走批量详情
                    d = self.call("POST", "/api/youpin/bff/trade/v1/order/query/detail",
                                  data={"orderNo": str(od.get("orderId")),
                                        "userId": self.user_id,
                                        "Sessionid": self.dt})
                    for vo in (d.get("Data") or {}).get("userCommodityVOList") or []:
                        for c in vo.get("commodityVOList") or []:
                            name, price = c.get("name"), c.get("price")
                            aid = c.get("id")
                            if name and price:
                                costs_name[name] = float(price)
                            if aid and price:
                                costs_asset[str(aid)] = float(price)
                    time.sleep(2)
            if len(orders) < 20:
                break
            page += 1
            time.sleep(1)
        return costs_name, costs_asset

    # ---------------------------------------------------------- 求购 / 发货
    def publish_purchase_order(self, template_id, template_hash_name, commodity_name,
                               purchase_price, purchase_num):
        """发布 UUYP 求购单(最低价/0.1 倍数由服务端校验)。返回原始响应 JSON。"""
        amount = round(float(purchase_price) * int(purchase_num), 2)
        payload = {
            "templateId": int(template_id),
            "templateHashName": template_hash_name,
            "commodityName": commodity_name,
            "purchasePrice": purchase_price,
            "purchaseNum": int(purchase_num),
            "needPaymentAmount": amount,
            "totalAmount": amount,
            "incrementServiceCode": [1001],
            "priceDifference": 0,
            "discountAmount": 0,
            "payConfirmFlag": False,
            "repeatOrderCancelFlag": False,
        }
        return self.call("POST", "/api/youpin/bff/trade/purchase/order/savePurchaseOrder",
                         data=payload)

    def delete_purchase_order(self, order_nos):
        """撤销求购单(支持单个 orderNo 或列表)。"""
        if isinstance(order_nos, (str, int)):
            order_nos = [order_nos]
        return self.call("POST",
                         "/api/youpin/bff/trade/purchase/order/deletePurchaseOrder",
                         data={"orderNoList": [str(x) for x in order_nos]})

    def search_purchase_order_list(self, page_index=1, page_size=40, status=20):
        return self.call("POST",
                         "/api/youpin/bff/trade/purchase/order/searchPurchaseOrderList",
                         data={"pageIndex": page_index, "pageSize": page_size,
                               "status": status})

    def send_offer(self, order_no):
        """卖家发起订单:让 UUYP 代发 Steam 交易报价 → (ok, msg)"""
        rsp = self.call("PUT",
                        "/api/youpin/bff/trade/v1/order/sell/delivery/send-offer",
                        data={"orderNo": order_no, "Sessionid": self.dt})
        ok = str(rsp.get("code", rsp.get("Code"))) in ("0", "200")
        return ok, rsp.get("msg") or rsp.get("Msg") or ""

    def get_offer_status(self, order_no):
        return self.call("POST",
                         "/api/youpin/bff/trade/v1/order/sell/delivery/get-offer-status",
                         data={"orderNo": order_no, "Sessionid": self.dt})


def sms_up_config(device_token):
    """上行短信验证配置 → {"SmsUpNumber": 号码, "SmsUpContent": 内容, ...}(预登录可调)"""
    headers = generate_headers(device_token)
    r = requests.get(BASE + "/api/user/Auth/GetSmsUpSignInConfig",
                     headers=headers, timeout=20).json()
    return r


def sms_up_sign_in(phone, device_token):
    """上行短信校验:用户发出短信后轮询此接口 → 成功时 Data.Token"""
    headers = generate_headers(device_token)
    r = requests.post(BASE + "/api/user/Auth/SmsUpSignIn",
                      json={"Area": 86, "Code": "", "DeviceName": device_token,
                            "Sessionid": device_token, "Mobile": phone},
                      headers=headers, timeout=20).json()
    d = r.get("Data") or r.get("data") or {}
    return d.get("Token"), r


def sms_login(phone):
    """短信验证码登录 → (token, device_token)。deviceToken 需与后续请求一致。"""
    device_token = rand(32)
    headers = generate_headers(device_token)
    r = requests.post(BASE + "/api/user/Auth/SendSignInSmsCode",
                      json={"Area": 86, "Mobile": phone, "Sessionid": device_token,
                            "Code": ""},
                      headers=headers, timeout=20).json()
    print("发送验证码:", r.get("Msg") or r.get("msg") or r)
    code = input("输入验证码: ").strip()
    r2 = requests.post(BASE + "/api/user/Auth/SmsSignIn",
                       json={"Area": 86, "Code": code, "DeviceName": device_token,
                             "Sessionid": device_token, "Mobile": phone},
                       headers=headers, timeout=20).json()
    d = r2.get("Data") or r2.get("data") or {}
    token = d.get("Token")
    if not token:
        raise RuntimeError(f"登录失败,原始返回: {r2}")
    return token, device_token


# ---------------------------------------------------------------- 求购订单簿(真实平台价格/队列名次)
# UUYP PC 网关的求购列表接口需要 deviceW2 下发的 uk/deviceUk 校验头(deviceUk 由 RSA+AES 信封返回)。
# 加密流程与 Steamauto uuyoupinapi 一致:随机 16 字节 AES key,RSA PKCS1v15 加密 key,
# body 用 AES-128-ECB/PKCS7 加密后 base64。
_UU_PC_PUBLIC_KEY = """-----BEGIN PUBLIC KEY-----
MIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAv9BDdhCDahZNFuJeesx3gzoQfD7pE0AeWiNBZlc21ph6kU9zd58X/1warV3C1VIX0vMAmhOcj5u86i+L2Lb2V68dX2Nb70MIDeW6Ibe8d0nF8D30tPsM7kaAyvxkY6ECM6RHGNhV4RrzkHmf5DeR9bybQGE0A9jcjuxszD1wsW/n19eeom7MroHqlRorp5LLNR8bSbmhTw6M/RQ/Fm3lKjKcvs1QNVyBNimrbD+ZVPE/KHSZLQ1jdF6tppvFnGxgJU9NFmxGFU0hx6cZiQHkhOQfGDFkElxgtj8gFJ1narTwYbvfe5nGSiznv/EUJSjTHxzX1TEkex0+5j4vSANt1QIDAQAB
-----END PUBLIC KEY-----"""
_UU_UK_CACHE = {"key": None, "uk": None, "deviceUk": None, "ts": 0.0}
_UU_BOOK_URL = ("https://api.youpin898.com/api/youpin/bff/trade/purchase/order/"
                "getTemplatePurchaseOrderListPC")


def _uu_device_uk(device_token, force=False):
    """向 /api/deviceW2 获取 PC 求购接口所需的 (uk, deviceUk);缓存 10 分钟"""
    now = time.time()
    if (not force and _UU_UK_CACHE.get("key") == device_token
            and _UU_UK_CACHE.get("uk") and now - _UU_UK_CACHE.get("ts", 0) < 600):
        return _UU_UK_CACHE["uk"], _UU_UK_CACHE["deviceUk"]
    try:
        from cryptography.hazmat.primitives import padding as sympad
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import padding as asympad
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    except Exception:  # noqa
        return None, None
    key = rand(16).encode()
    pub = serialization.load_pem_public_key(_UU_PC_PUBLIC_KEY.encode())
    enc_aes = base64.b64encode(pub.encrypt(key, asympad.PKCS1v15())).decode()
    padder = sympad.PKCS7(128).padder()
    data = padder.update(json.dumps({"iud": str(uuid.uuid4())}).encode()) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    enc_data = base64.b64encode(enc.update(data) + enc.finalize()).decode()
    try:
        r = requests.post("https://api.youpin898.com/api/deviceW2",
                          json={"encryptedData": enc_data, "encryptedAesKey": enc_aes},
                          headers={"Content-Type": "application/json"}, timeout=15)
        if r.status_code != 200:
            return None, None
        dec = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        raw = dec.update(base64.b64decode(r.text)) + dec.finalize()
        unp = sympad.PKCS7(128).unpadder()
        obj = json.loads((unp.update(raw) + unp.finalize()).decode())
        uk, device_uk = obj.get("u"), obj.get("deviceUk")
        if uk and device_uk:
            _UU_UK_CACHE.update({"key": device_token, "uk": uk,
                                 "deviceUk": device_uk, "ts": now})
            return uk, device_uk
    except Exception:  # noqa
        pass
    return None, None


def _uu_pc_headers(token, device_token, uk, device_uk):
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://www.youpin898.com",
        "Referer": "https://www.youpin898.com/",
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/154.0.0.0 Safari/537.36"),
        "App-Version": "5.26.0", "appType": "1", "platform": "pc",
        "secret-v": "h5_v1",
        "authorization": "Bearer " + token,
        "deviceId": device_token, "deviceUk": device_uk, "uk": uk,
    }


def fetch_purchase_order_book(cfg, template_id, page_size=50, max_pages=2,
                              timeout=20):
    """UUYP 真实求购订单簿(价格降序/同价按平台时间优先) → list[dict] | None(失败)
    每条含 purchaseNo/purchasePrice/surplusQuantity/userId/userName/isRankFirst 等。
    调用方用 purchaseNo 可定位自己订单名次;page_size 默认 50 足以判断前 3 名。"""
    cfg = cfg or {}
    token = (cfg.get("uu_token") or "").strip()
    if not token or not template_id:
        return None
    device_token = (cfg.get("uu_device_token") or "").strip() or ("a" * 32)
    uk, device_uk = _uu_device_uk(device_token)
    if not uk:
        return None
    headers = _uu_pc_headers(token, device_token, uk, device_uk)
    out = []
    for page in range(1, int(max_pages) + 1):
        body = {"templateId": str(template_id), "pageIndex": page,
                "pageSize": min(50, int(page_size)), "minAbrade": 0,
                "maxAbrade": 1, "typeId": -1}
        try:
            r = requests.post(_UU_BOOK_URL, json=body, headers=headers,
                              timeout=timeout)
            j = r.json()
        except Exception:  # noqa
            return None
        if str(j.get("code")) != "0":
            return None
        data = j.get("data") or {}
        lst = data.get("purchaseOrderResponseList") or []
        out.extend(x for x in lst if isinstance(x, dict))
        total = int(data.get("total") or 0)
        if not lst or len(out) >= total or len(lst) < min(50, int(page_size)):
            break
        time.sleep(0.3)
    return out
