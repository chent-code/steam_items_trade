# smis.club（Steam 市场情报站）调研

> 2026-12-23
> 问题：smis.club/exchange 的 Steam 价格看起来比 csqaq 准，它从哪获取 Steam 价格？能否直接拿来用？

## 一、源码与站点结构

- 前端：React + Vite 静态站点（`/assets/index-*.js` 及按页面懒加载 chunk），没有 sourcemap（`.js.map` 均 404），没有 GitHub 仓库链接。
- 后端：`https://smis.club/api/*`，nginx 反向代理，**闭源**；GitHub/网络上未找到官方源码仓库。
  - 仅找到第三方工具 [tsuyuAme/smis-monitor](https://github.com/tsuyuAme/smis-monitor)（用 Playwright 截 Interceptor 的 Auth 头后调用 API）与一篇调研博客
    [smis.club挂刀行情站调研](https://mafulong.eu.org/2026/08/05/smis.club%E6%8C%82%E5%88%80%E8%A1%8C%E6%83%85%E7%AB%99%E8%B0%83%E7%A0%94/)。
  - 判断它怎么抓 Steam 价格只能通过前端代码 + API 返回字段 + 数值比对反推。

## 二、前端 API 鉴权（已从 JS 还原）

前端请求拦截器在每次请求加两个头：

- `Auth2`: 固定 UUID `3d4b7647-283e-5f5b-8c1c-65ff8b166e97`
- `Auth`: `Base64( AES-128-CBC( 当前毫秒时间戳字符串, key=iv="CMDDTYDF&WY196KJ", PKCS7 ) )`
  （JS 里 `N0="CMDDTYDF&WY196KJ"`，用 CryptoJS AES，key 和 iv 都是该字符串的 UTF-8 bytes）

用 Python `cryptography` 复现后可直接调用，无需登录 token（部分接口要 `Authorization: Bearer ...` 登录，但行情查询不需要）。

### 已验证的公开接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/commodity/exchange` | 挂刀行情列表，body 字段见下；`pageSize <= 50` |
| GET | `/api/commodity/{id}` | 饰品详情（含 `steamNameId`、`steamMedianTransactionPrice`） |
| POST | `/api/commodity/history/line` | 历史快照：`{commodityId, days, keys:[...]}` |
| POST | `/api/commodity/search` | 名称搜索：`{pageNum, pageSize, game:"csgo", name:"中文关键词", typeList:[], rarityList:[], qualityList:[], exteriorList:[]}`（用中文名搜，英文 hashName 返回空） |
| GET | `/api/commodity/refresh/status?id=...` / POST `/api/commodity/refresh` | 详情页手动刷新行情（服务端异步刷新） |

`/api/commodity/exchange` 关键 body 字段：
`model`(0~3，对应 挂刀/套现 × 挂底价/丢求购)、`platforms`、`minPrice`、`maxPrice`、`minRate`、`maxRate`、
`minTransactionQuantity`、`minWeekGrowthRate`、`maxWeekGrowthRate`、`minSteamSellSubBuyRatio`、`pageNum`、`pageSize`、`timeAfter`。

返回 item 关键字段：
- `id / hashName / cnName / buffId / uuypId / ...`
- Steam：`steamSellPrice / steamSellNum / steamBuyPrice / steamBuyNum / steamTransactionQuantity`（详情另含 `steamMedianTransactionPrice`、`steamNameId`）
- 平台：`uuypSellPrice/uuypBuyPrice/uuypSellNum`、`buffSellPrice/...` 等
- 比值：`uuypToSteamBySellRatio = uuypSellPrice / (steamSellPrice × 0.8696)`（实测 19.3/(26.56×0.8696)=0.8359，与返回 0.8359 一致）、`buffToSteamBySellRatio` 等同口径；`extremeRatio` 为各平台最低比值
- `updateTime`（该饰品行情快照时间）、`priceRatio1/3/7/...`（1/3/7/15/30/90/180/360 天涨跌幅）

## 三、它的 Steam 价格从哪来？（推断 + 数值验证）

虽然服务端源码闭源，但字段设计几乎直接对应 Steam 官方市场接口：

1. **`steamNameId` = Steam `item_nameid`**
   - 详情接口返回 `steamNameId: 176099152`（Sticker | Incineration (Holo)），这正是 Steam 社区市场
     `itemordershistogram?item_nameid=...` 订单簿接口的 `item_nameid`，也是 Steam 市场页面
     `Market_LoadOrderSpread(176099152)` 使用的 ID。
   - 该接口直接提供 Steam 在售最低卖一、求购最高买一以及挂单数量，对应 smis 的
     `steamSellPrice`(26.56) / `steamBuyPrice`(24.35) / `steamSellNum`(50) / `steamBuyNum`(2133)。
2. **`steamMedianTransactionPrice` / `steamTransactionQuantity` 对应 Steam 成交历史**
   - 用我们自己的价格观测账号直连 Steam 官方 `pricehistory`（该账号币种为 USD，按当日汇率 6.7124 换算 CNY）
     拉取同一饰品，最新一条成交点换算后为 **26.5811 CNY**；smis `steamMedianTransactionPrice` 为 **26.58**，逐分吻合。
   - 近 24h 成交量：官方 `pricehistory` 汇总约 14~15 件，smis `steamTransactionQuantity` 为 **14**，吻合。
   - 这也可能是 `priceoverview`（lowest/median/volume）与 `itemordershistogram` 的组合；两者都是 Steam 官方数据。
3. **历史快照**：`history/line` 返回的 `steamSellPrice/steamBuyPrice/steamMedianTransactionPrice/steamTransactionQuantity`
   时间戳间隔约 1.5~2 小时（实测相邻约 6500~7500 秒），说明其后端是**周期性轮询 Steam 官方接口并存快照**，不是实时推送。

结论：**smis 的 Steam 价格不是来自 csqaq，而是直接取自 Steam 官方市场接口（订单簿 + 成交历史/行情）**；
所以比 csqaq 那种滞后/二手 Steam 快照更准。但因为后端闭源，无法 100% 确认它具体是 `itemordershistogram` 还是
`market/listings` 页面解析，只能确认数值与官方接口一致。

## 四、能否直接用？优缺点

**优点**
- Steam 卖一/买一/买卖挂单量、日成交均价、24h 成交量都有，且和我们直连官方 `pricehistory` 的数值一致；
- 同时提供 UUYP/BUFF 等平台价格和现成的 `*ToSteamBySellRatio`，口径与我们一致（价格 ÷ (Steam价 × 0.8696)）；
- 接口简单，列表按需筛选分页，可批量获取。

**缺点 / 风险**
1. **数据有延迟**：实测列表 `updateTime` 集中在 23:07~23:14，而请求时 23:37（约 20~30 分钟前的数据）；
   页面提示"最新数据请到详情页手动更新"，只有详情页刷新会触发服务端实时抓取。每 10 分钟决策若直接用列表值，会略滞后。
2. **API 非官方/无文档**：`Auth` 头的 AES key 硬编码在前端 JS 里，属于前端混淆而非正式鉴权；站点改版/换 key 后接口会失效，需要随时修复。
3. **只有日成交均价/24h 量，没有我们策略需要的"最近 100 笔均价 + 近 10 周平均周跌幅 + 异常价剔除"**；
   `history/line` 的历史采样间隔 1.5~2 小时，只适合辅助校验，不能替代我们自己的 `pricehistory` 指标计算。
4. `pageSize <= 50`，没有按英文 hashName 的精确搜索（搜索吃中文名），批量匹配需要先拉列表用 `hashName`/`cnName` 对齐或维护 id 映射。

## 五、建议的用法

1. **最终决策继续用我们直连的 Steam 官方 `pricehistory`**（价格观测账号）：这是唯一能算
   "最近 100 笔成交均价 + 近 10 周平均跌幅 + 剔除异常高价日 + 成交时点滞后校正" 的数据源；
   且已修正 USD→CNY 汇率（`steam_fx.json` 实时缓存 6.7124），与 smis 的官方成交价逐分一致。
2. **把 smis 作为辅助数据源**，用它替换 csqaq 的不可靠 Steam 字段：
   - 发现层/预筛：可用 smis `exchange` 列表的 `uuypSellPrice/buffSellPrice/steamSellPrice/steamTransactionQuantity`
     替代 csqaq 的 `steam_sell_price / steam_buy_price`（至少用来交叉校验）；
   - 流动性过滤：用 smis `steamSellPrice/steamBuyPrice`（真实订单簿卖一/买一）或平台自身买一/卖一，
     不再用 csqaq 的 Steam 买一/卖一；
   - 候选复核：对进入决策的候选，可用 `cnName` 搜索或 `hashName` 匹配 smis 列表，再调到详情页手动刷新获取更新值。
3. 若接入，需要新增 `cryptography` 依赖（当前 `requirements.txt` 只有 requests），并加缓存/失败回退（smis 不可用时回落 csqaq/直连 Steam），不要让它成为最终决策的单点依赖。

## 六、落地实现（2026-12-24）

- 新增 `core/smis.py`：还原前端 Auth 头（AES-128-CBC 毫秒时间戳 + 固定 Auth2）、`build_exchange_body`
  （platforms=buff/uuyp、平台价 10~100、成交量下限、比例上限、model=0）、分页抓取、本地缓存（`data/smis_cache.json`）。
- `auto_buy_test.scan_candidates` 默认走 smis 发现层：直接映射 `hashName/cnName/uuypId/buffId/uuypSellPrice/buffSellPrice/
  uuypBuyPrice/buffBuyPrice/steamSellPrice/steamBuyPrice/steamTransactionQuantity`，保留 csqaq 同键归一化行给 `price_obs` 落库；
  抓取失败先读缓存，仍失败自动回退原 csqaq 发现层。
- 实测平台价对比（2026-12-24）：12 个饰品 × UUYP/BUFF 卖一，与官方实时接口对比，csqaq 与 smis 数值几乎逐分一致
  （23/24 完全相同；剩 1 个两者同为稍旧快照）。故平台价两家都可用；选择 smis 统一做发现层是因为它同时提供准确的 Steam 价，
  避免 csqaq Steam 字段污染发现排序。
- Steam 最终预测退出价、100 笔均价、10 周跌幅、异常日过滤仍来自直连 Steam 官方 `pricehistory`；形态/尖峰也从该历史计算。
