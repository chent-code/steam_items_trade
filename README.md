# steam_items_trade

CS2 饰品「倒余额」半自动交易系统：**UUYP/BUFF 低价买入 → Steam 高价卖出**，围绕这一核心做两条自动化链路：

- **卖侧调度**（每 10 分钟）：基于 UUYP 实时挂单簿的插队改价/自动跟涨/自动上下架、待发货订单检测与微信推送
- **买侧扫描**：csqaq 跨平台挂刀榜发现候选（比值 ≤0.70）→ UUYP/BUFF 实时挂单簿验证 → Steam 成交价7 现实口径排序 → 微信推送半自动买入

> **私有仓库**。`data/`（含全部 token/cookie/交易状态）已被 gitignore，永远不会入库；克隆到新机器后需按下方说明自行填充。

## 目录结构

```
steam_items_trade/
├── core/                  # 公共 Python 模块(跨平台,所有业务逻辑)
│   ├── paths.py           #   运行时路径唯一来源(data/config/logs/reports)
│   ├── uu_auth.py         #   UUYP 客户端:登录/风控指纹/API 封装
│   ├── watcher_inv.py     #   10 分钟调度:卖侧决策 + 待发货 + 收购扫描推送入口
│   ├── auto_buy_test.py   #   收购扫描:发现(smis,失败回退csqaq)/验证/Steam指标/独立运行入口
│   ├── smis.py            #   smis.club 行情客户端(Auth头/分页/缓存/回退)
│   ├── price_obs.py       #   价格观测:快照/信号/持仓落库(SQLite) + 历史查询
│   ├── invest_decision.py #   投资决策:护栏规则/决策日志/T+7 前瞻结果/复盘
│   └── steam_session.py   #   Steam 会话:双令牌续期/代理/账号角色隔离(price/trade)
├── scripts/
│   ├── windows/           # Windows 专用:启动/扫描 bat + scheduler.ps1 与 stop/start/status 开关
│   └── linux/             # Linux 专用:启动/扫描 sh + scheduler.sh 开关 + crontab 示例 + 部署脚本
├── config/
│   └── config.example.json  # 配置模板(真实配置在 data/config.json,不入库)
├── data/                  # 运行时数据(gitignore):config.json / *cookie*.txt / *state*.json / logs/ / reports/
├── docs/
│   ├── reference/         # 开源参考代码(Steamauto / steampy / uuyoupinapi,Phase A/B 蓝图)
│   └── research/          # 策略评估与调研文档(项目决策依据,按时间归档)
├── tools/
│   ├── research/          # 第一阶段(DB 回测研究)脚本,保留备查
│   └── probes/            # API 探针小脚本
└── tests/                 # 预留(后续补单测:口径计算/形态分类等纯函数优先)
```

**后续开发约定**（项目未定稿，新功能按此归位）：

- 新的业务逻辑模块 → `core/`，路径一律 `from paths import`，禁止 `__file__` 拼相对路径
- 平台相关的启动/部署 → `scripts/windows/` 或 `scripts/linux/`（两边同名对应）
- 纯函数（口径计算、形态分类、过滤规则）优先补进 `tests/`
- 新的数据文件若含密钥 → 一律放 `data/`（已被 gitignore 覆盖）

## 快速开始

### Windows

```
1. 安装 Python 3.10+ 并 pip install -r requirements.txt
2. copy config\config.example.json data\config.json  → 填入真实 token/uid
3. cookie 放 data\steam_cookie.txt（交易主账号）、data\steam_cookie_price.txt（价格观测备用账号，未建时先回落主账号）与 data\buff_cookie.txt（BUFF 完整 Cookie 头，可用 `tools/probes/buff_cookie_from_chrome.py` 提取）
4. 手动试跑(双击,窗口停留 + 微信回执): scripts\windows\UUYP_auto.bat
   收购扫描(双击,停留):               scripts\windows\UUYP_buy_scan.bat
5. 建计划任务(每 10 分钟)——务必用 _task 版(不弹窗、不 pause):
   schtasks /create /tn "UUYP_auto" /sc minute /mo 10 ^
     /tr "C:\path\to\steam_items_trade\scripts\windows\UUYP_auto_task.bat"
```

**Windows bat 注意事项**（踩过的坑，修改脚本时务必遵守）：

- bat 文件必须是 **CRLF 换行 + 纯 ASCII 内容**。`cmd.exe` 按 GBK 代码页解析，UTF-8 无 BOM 的中文注释会被拆成乱码命令、导致 `cd` 失效、python 在错误目录启动失败并秒退
- 脚本内 `echo` 不能含未转义的 `|`（会被当管道符）
- 双击版 `UUYP_auto.bat` 带 `pause` 和「Manual run finished」微信回执；计划任务版 `UUYP_auto_task.bat` 不带（否则任务会挂住等按键）
- **计划任务版完全静默**：所有 stdout 重定向到 `data/logs/auto_console.log`，控制台零输出——防止 Windows 控制台「快速编辑模式」选中文字时冻结进程（曾导致单轮挂死 20 小时、后续扫描全部停摆）。计划任务本身也应设为 Hidden + 15 分钟执行时限 + 忽略新实例
- 日志在 `data/logs/`，**按周命名**（`auto_log_<本周一>.txt`，如 `auto_log_2026-11-09.txt`），不是按天——找当天日期的文件会找不到；计划任务的控制台输出单独在 `auto_console.log`
- 例行调度默认**不推微信**（`push_dispatch` 未开，避免刷屏）；只有事件型消息才响：待发货订单、收购命中、转 Steam 提醒、出口评估、cookie 失效。双击版额外发一条运行回执便于确认脚本确实跑了
- 健康自检：`data/logs/auto_log_<周一>.txt` 应每 10 分钟出现一组「轮次开始 … 单轮模式结束」。若只有「轮次开始」没有结束行，说明该轮卡住；用任务计划程序看任务状态或用 `Get-ScheduledTaskInfo` 检查 `LastTaskResult`

### 暂停 / 恢复 / 查看调度

| 想做什么 | Windows（双击 `scripts/windows/` 下） | Linux（`scripts/linux/` 下） |
|---|---|---|
| **停止 10 分钟轮询** | `UUYP_stop.bat` | `./scheduler.sh stop` |
| 恢复轮询 | `UUYP_start.bat` | `./scheduler.sh start` |
| 查看状态 | `UUYP_status.bat` | `./scheduler.sh status` |
| 重启一次 | PowerShell：`scheduler.ps1 -Action restart` | `./scheduler.sh restart` |

**「停止」做了两件事**（只禁用任务不够）：
1. `Disable-ScheduledTask`（Windows）/ 注释掉 crontab 行（Linux）→ 挡住后续触发，**可逆、不删任务**
2. 结束**正在跑的那一轮**（精确匹配命令行含 `watcher_inv.py auto` 的 python 进程）——之前出现过单轮挂死 20 小时、后续轮次全被挡掉的情况

`status` 会显示：任务启用状态、上次/下次运行时间、`LastTaskResult`、在跑轮次数量、以及 `auto_console.log` 尾部 6 行。Windows 侧若提示权限失败，右键「以管理员身份运行」bat。

核心实现是 `scripts/windows/scheduler.ps1`（PowerShell，纯 ASCII）与 `scripts/linux/scheduler.sh`（bash），三个 bat 只是双击包装。任务名默认 `UUYP_auto`，可用 `scheduler.ps1 -TaskName <名字> -Action stop` 指定。

> 注意区分：`notify_only=true` 是「照常轮询但不动资产」，这里的 stop 是「连轮询一起停」。两者互不影响。

### Linux

```
1. ./scripts/linux/setup_linux.sh        # 建 venv + 依赖 + data/ 骨架
2. 编辑 data/config.json,放入 cookie 文件（UUYP/BUFF；Steam 交易主账号 data/steam_cookie.txt 与价格观测备用账号 data/steam_cookie_price.txt 分离）
3. 手动试跑: ./scripts/linux/uuyp_buy_scan.sh
4. crontab -e,参照 scripts/linux/crontab.example 配置每 10 分钟调度
```

## 配置项速查

| 键 | 默认 | 说明 |
|---|---|---|
| `uu_token` / `uu_device_token` | 必填 | UUYP 登录凭证（`uu_token` 约 10 天过期，Chrome 网页重新登录后 watcher 自动导入） |
| `uu_chrome_profile` | 空 | 非默认 Chrome profile 目录（默认 `~/.config/google-chrome/Default`） |
| `csqaq_token` | 必填 | csqaq 数据服务(买侧发现层) |
| `wxpusher.app_token` / `uid` | 必填 | 微信推送 |
| `smis_discovery_enable` / `smis_max_ratio` | true / 1.0 | 发现层用 smis.club(同一接口返回准确 UUYP/BUFF/Steam 价与比例;失败自动回退 csqaq) / 接口比例上限 |
| `smis_page_size` / `smis_cache_minutes` | 50 / 120 | smis 每页条数(≤50) / smis 不可用时本地缓存兜底有效期(分钟) |
| `prefilter_ratio_max` | 1.0 | 发现层松筛(平台卖一÷Steam卖一×0.8696),最终决策用预测退出价比值 |
| `steam_metrics_max_per_round` | 12 | 每轮最多拉多少件 Steam pricehistory(限频) |
| `steam_trades_window` | 100 | Steam 当前价 = 最近 N 笔成交(按日成交量加权)均价 |
| `steam_decay_weeks` | 10 | Steam 周跌幅 = 最近 N 个完整周周均价的平均环比跌幅 |
| `steam_min_listed_weeks` | 10 | 上市不满 N 周的饰品直接排除(新品价格高且波动大) |
| `steam_launch_exclude_weeks` | 2 | 计算周跌幅时剔除上市最初 N 周 |
| `steam_min_decay_weeks` / `steam_decay_cap_pct` | 4 / 10.0 | 最少有效周数 / 单周跌幅上限% |
| `steam_price_max_lookback_days` / `steam_min_price_trades` | 14 / 20 | 当前价只看最近 N 天成交 / 近期最少笔数(不足则数据不足) |
| `steam_price_lag_adjust` | true | 按平均成交时点用周跌幅把均价回推到当前价(消除低成交量滞后高估) |
| `steam_spike_recent_days` / `steam_spike_base_days` | 14 / 30 | 近期尖峰检测窗口 / 尖峰前基线窗口(天) |
| `steam_spike_pct` / `steam_spike_min_days` | 0.15 / 2 | 日 VWAP 高于基线阈值 / 连续尖峰日最少天数 |
| `steam_spike_exclude` | true | 尖峰日成交不参与当前 100 笔均价，并给出回落基准 `spike_base` |
| `steam_spike_exit_tolerance` | 0.20 | 尖峰退出价上限 = 尖峰前基线 × (1+该值)；回测尖峰后 7 天中位仍高于基线 17~23% |
| `steam_outlier_window_days` / `steam_outlier_pct` / `steam_outlier_min_neighbors` | 7 / 0.5 / 2 | 异常高价日剔除:高于邻近日中位数×(1+pct) 即剔除 |
| `min_turnover` | 10 | 日成交量下限(买家到货率硬上限) |
| `min_bid_ask` | 0.85 | Steam求购比下限(买一÷卖一,滤掉砸单为主的市场) |
| `accept_ratio` | 0.75 | 卖侧:比值 ≥0.75 自动上架 |
| `delist_ratio` | 0.70 | 卖侧:已上架跌破 0.70 下架转 Steam |
| `undercut_pct` | 1.0 | 插队幅度%(对他人最低价) |
| `buy_max_per_item` | 3 | 单品种最多买入件数(挂单簿达标档位数) |
| `buy_scan_enable` / `buy_scan_pages` | true / 8 | 调度内收购扫描开关与页数 |
| `exit_check_enable` | true | 出口评估开关(三场地×挂/砸比较推送) |
| `buff_sell_fee` | 0.015 | BUFF 卖家费率 |
| `exit_edge_min` | 0.2 | 砸单比挂单优多少元才提醒 |
| `exit_notify_hours` | 12 | 同一物品出口提醒冷却 |
| `buff_dump_gate` | 1.02 | BUFF卖一≤UUYP卖一×此值才查求购簿 |
| `spread_warn` | 0.88 | 买一/卖一低于此判定卖一虚高(UUYP/BUFF) |
| `decay_window_days` | 180 | 形态分类/尖峰检测的 csqaq 曲线窗口(天) |
| `decay_cap_pct` | 5.0 | 旧 180 天趋势坡度上限%(仅形态/尖峰辅助) |
| `spike_pct` / `spike_base_days` / `spike_tolerance` | 0.15 / 30 / 0.05 | 短期尖峰判定与回落基准 |
| `spike_guard` | reprice | reprice(尖峰出口取预测价与回落基准较小者) / filter(尖峰全剔) |
| `steam_proxy` | 空 | Steam 出网代理，如 `socks5h://127.0.0.1:10808`；也可用环境变量 `STEAM_PROXY`。没有 PySocks 时 Steam 请求自动走系统 `curl` |
| `obs_enable` / `obs_interval_min` | true / 60 | 价格观测开关与全池快照最小间隔(分钟,复用买侧扫描,零额外请求) |
| `obs_holdings_interval_min` / `obs_pages` | 60 / 8 | 持仓快照间隔(分钟) / 独立抓取 csqaq 页数 |
| `decision_enable` / `decision_filter_enable` | true / true | 投资决策开关 / 拦截项不推送但留痕 |
| `min_price` / `buy_max_item_price` | 10 / 100 | 单件最低价(元,省 Steam 请求) / 单件最高价(元,超过不买不挂求购) |
| `buy_base_price` / `buy_target_ratio` | 50 / 0.75 | 折扣基准价(元)与基准目标比值；≤50元目标 0.75 |
| `buy_ratio_step_per_10` | 0.01 | 50元以上每多10元目标比值降 0.01（60→0.74 … 100→0.70） |
| `buy_ask_tolerance` | 0.10 | 卖一筛选线 = 该价位目标比值 + 容忍（50元档0.85，100元档0.80） |
| `bid_order_qty` | 1 | 挂求购单默认件数 |
| `cooldown_days` | 7 | 同品种实际买入后冷却天数 |
| `max_pos_value` / `daily_budget` | 50 / 1000 | 单价≤50元时同品种投入上限(元) / 日新增买入预算(元) |
| `buy_max_per_item` | 3 | 单品种数量上限(挂 Steam 时买盘接得住) |
| `max_frozen` / `max_open_orders` | 1500 / 50 | 冻结余额上限(元) / 挂单数上限 |
| `circuit_break_losses` / `circuit_break_drawdown` / `circuit_pause_days` | 5 / 0.15 / 7 | 连续亏损笔数 / 近 7 日已实现回撤 / 熔断停牌天数 |
| `hold_days` / `outcome_tol_days` | 7 / 2 | 前瞻结果持有天数 / 取 T+7 快照的容差天数 |
| `buy_auto_place_enable` | true | 调度扫描命中 BUY/BID 后自动挂 UUYP 求购单（已有同品种挂单跳过，受 `max_open_orders`/`max_frozen` 约束；不询问确认） |
| `buy_auto_place_buff_enable` / `buff_buy_price_step` | true / 0.1 | BUFF 场地求购单自动挂单 / BUFF 求购价步长(实测 0.1 元) |
| `order_monitor_buff_enable` / `buff_request_sleep` | true / 1.5 | 求购复查同时拉取 BUFF「正在求购」订单 / BUFF 请求间隔(秒) |
| `order_monitor_rank_check` / `order_monitor_max_rank` | true / 3 | 每轮读平台真实求购订单簿计算我方队列名次 / 被超价后仍在前 N 名不撤单（跌出前 N 撤单 `rank_too_low`） |
| `buy_auto_place_live_check` | true | 挂单前实时复核平台求购订单簿：当前买一 ≥ 目标价（无法成为买一）则跳过本次挂单 |
| `order_monitor_enabled` / `order_monitor_auto_cancel` | true / true | 每轮复查现有求购单 / 不达标（Steam 跌价或平台卖一跌破求购价）自动撤单(false=只提醒) |
| `order_monitor_follow_notify_only` | false | true 时 `notify_only=true` 下买侧求购单也只提醒不自动撤 |
| `order_monitor_notify_hours` / `order_monitor_max_per_round` | 6 / 10 | 同一求购单提醒冷却(小时) / 每轮最多复查单数 |

## Steam 会话自动续期与账号分离

价格观测与 Steam 交易使用**两个独立账号 / 两套 cookie 文件**，按角色隔离，互不串用：

| 角色 | 用途 | cookie 文件 | sessionid | 元数据 |
|---|---|---|---|---|
| `trade`（默认） | Steam 交易主账号（接/发报价、确认等，Phase A） | `data/steam_cookie.txt` | `data/steam_sessionid.txt` | `data/steam_auth.json` |
| `price` | 价格观测备用账号（调 pricehistory，算成交价7） | `data/steam_cookie_price.txt` | `data/steam_sessionid_price.txt` | `data/steam_auth_price.json` |

- 代码入口：`core/steam_session.py` 的 `ensure_session(cfg, role=...)` / `http_get(..., role=...)`；价格观测调用（买侧成交价7、出口评估、转 Steam 提醒）固定使用 `role="price"`，未来交易自动化使用 `role="trade"`。
- `price` 文件尚未建立时兼容旧单账号部署：价格观测运行时回落读/写 `data/steam_cookie.txt`（日志提示一次，不会复制出重复文件）；建立 `data/steam_cookie_price.txt` 后自动完全隔离。
- Steam `priceoverview`（实时卖一 `steam_real_ask`）是匿名接口，不需要 Steam 登录账号，只受 `steam_proxy` 影响；需要账号的是 `pricehistory`。

两个 cookie 文件均为两行制：

- 第 1 行 `steamLoginSecure` = `<steamid>||<access token>`，约 **24h** 过期；
- 第 2 行 `steamRefresh_steam` = `<steamid>||<refresh token>`，约 **200 天** 过期。

`core/steam_session.py` 会在每次 Steam 调用前检查对应角色 access token 剩余寿命，**不足 6 小时自动用第 2 行换新第 1 行并回写该角色的文件**（`ajaxrefresh → settoken`），不需要 cron，也不需要每天重抓 cookie。两套角色各自独立续期、独立错误状态。refresh token 本身约 200 天有效；可用 `python tools/probes/steam_refresh_cookie.py --role price --check` 查看剩余时间，临近过期（<30 天）会提示重新提取。

首次获取/重新提取（`--role price` 写备用观测账号，`--role trade`/省略写交易主账号）：

- Chrome 已登录对应账号：`python tools/probes/steam_cookie_from_chrome.py --role price --profile <对应 Chrome profile>`（Linux，读 Chrome cookie 库 + keyring）
- 没有现成会话：`python tools/probes/steam_qr_login.py --role price`（扫码登录后自动落盘；浏览器 profile 按角色分开，避免账号串用）
- 手动兜底：F12 → Network → `finalizelogin` 的 `Set-Cookie`，或 `login.steampowered.com` 的 `steamRefresh_steam`，按两行制写入对应文件

代理：本机 Chrome 走 SOCKS5 时，在 `data/config.json` 加 `"steam_proxy": "socks5h://127.0.0.1:10808"`（或环境变量 `STEAM_PROXY`）。SOCKS 需要 PySocks；没有时 `steam_session` 自动回退系统 `curl`。

## Steam 半自动交易（Phase A，无需 mafile）

`core/steam_trade.py` 使用交易主账号 Web 会话自动接/发报价；Steam 要求手机确认时通过 WxPusher 推送「Steam 报价待手机确认（接受/发送报价）」，人工在手机 App 点确认即可。

- 接受报价：UUYP 待发货订单带 `offer_id` 时，`check_deliver` 会自动调用 `accept_trade_offer`；确认开关 `steam_auto_accept` 默认跟随 `notify_only`（观察模式不自动动资产），显式设 `"steam_auto_accept": true` 可单独开启
- 发送报价：`send_trade_offer(partner_steamid, token, asset_ids, cfg, ...)` 已实现（`token` 来自买家交易链接）；待接入 UUYP/BUFF 卖家发起订单的买家交易链接来源
- 只依赖现有会话 + `sessionid`，不需要 `identity_secret`；HTTP 走 `steam_session.http_post`（SOCKS 无 PySocks 时自动回退 curl）

## UUYP 令牌自动导入（约 10 天有效）

UUYP 网页登录（`https://www.youpin898.com/`）后会把 10 天有效的 JWT 写入 Chrome cookie `uu_token`，服务端没有 refresh 接口，到期后需要重新网页登录一次。

- watcher 每轮启动会自动从 Chrome（默认 `~/.config/google-chrome/Default`，可用配置 `uu_chrome_profile` 指定其他 profile 目录）读取 `uu_token`；与 `data/config.json` 不同、未过期且 `getUserInfo` 校验通过时自动写回配置，无需手动复制 token。
- 剩余不足 24 小时：复用 WxPusher 推送「UUYP 令牌即将过期」一次。
- 已过期或接口返回 `84101`：推送「UUYP 令牌已失效」一次，并**暂停本轮 UUYP 操作**（`UUClient` 也会在本地按 JWT exp 提前 30s 停手；重新网页登录后下一轮自动恢复）。
- 手动立即导入/检查：`python tools/probes/uu_token_from_chrome.py [--no-write] [--profile <Chrome profile 目录>]`
- Chrome 登录后 cookie 可能延迟几秒落盘；若 watcher 仍未导入，可先用上面的 probe 确认。

## BUFF 登录态（完整 Cookie 头）

`data/buff_cookie.txt` 保存从 Chrome 提取的完整 Cookie 头（单行）：

```
session=...; csrf_token=...; Device-Id=...; remember_me=...; ...
```

- 完整头同时覆盖只读行情与后续交易接口需要的 `session` / `csrf_token` / `Device-Id` 等风控 cookie；旧版只存裸 `session` 值的文件仍兼容
- 提取/校验/写入：`python tools/probes/buff_cookie_from_chrome.py [--no-write] [--profile <Chrome profile 目录>]`（Chrome 需已登录 `https://buff.163.com/`；脚本不打印 cookie 原文）
- API 入口使用 `https://buff.163.com/api/...`（`api.buff.163.com` 本机 DNS 不可达）；成功响应为 `code: "OK"`

## 核心口径

- **Steam 数据清洗（异常高价剔除）**：余额转移/对倒等操作会在低价饰品上留下畸高成交；先逐日检查，若某日价格 > 邻近日（±`steam_outlier_window_days=7` 天）价格中位数 × (1+`steam_outlier_pct=0.5`)，判为异常日剔除（`steam_outliers_removed` 记录条数），再参与所有均价/跌幅计算
- **Steam 当前价** = 最近 `steam_trades_window=100` 笔成交的成交量加权均价，且**只回看最近 `steam_price_max_lookback_days=14` 天**；若近 14 天成交不足 `steam_min_price_trades=20` 笔 → 数据不足（`insufficient_recent_trades`）。低成交量商品 100 笔可能跨很多天，再按成交的**平均年龄**用周跌幅回推当前价：`现价 = 原始均价 × (1 − 周跌幅 × 平均成交年龄天数/7)`（`steam_price_lag_adjust`），消除下跌市场中均价偏高的滞后偏差
- **近期尖峰回落剔除（2026-12-24 新增）**：若近 `steam_spike_recent_days=14` 天内出现连续 ≥`steam_spike_min_days=2` 个交易日的日 VWAP ≥ 前 `steam_spike_base_days=30` 天基线中位数 × (1+`steam_spike_pct=0.15`)，且最新成交日已回落到阈值下方，则判为近期尖峰。`steam_spike_exclude=true` 时**尖峰日成交不参与当前 100 笔均价**（往前补足正常成交日，回看上限仍为 14 天）；同时输出 `spike_baseline`（尖峰前基线）与 `spike_base = spike_baseline × (1+steam_spike_exit_tolerance=0.20)`，决策层退出价取 `min(预测退出价, spike_base)`（`spike_days` / `spike_rise` / `spike_excluded_trades` 落库留痕）。2026-12-24 对 45 个饰品 603 次历史尖峰回测显示：尖峰后 7 天价格相对峰值中位回落 12~23%，但相对尖峰前基线中位仍高 17~23%，只有约 25% 回到基线×1.05，因此主要防线是**剔除尖峰日成交**本身（剔除后 100 笔均价 +7 天预测中位偏差 +3~5%，优于含尖峰的 naive 均价 −7% 偏差），基线×1.05 仅作兜底会过度保守，故上限放宽到基线×1.20；详见 `docs/research/尖峰结构回测_2026-12-24.md`
- **Steam 周跌幅** = 最近 `steam_decay_weeks`（默认 10）个完整自然周的周均价（成交量加权，已剔除异常日）的平均周环比跌幅；上涨周按 0 计，单周上限 `steam_decay_cap_pct`（默认 10%）；计算时剔除上市最初 `steam_launch_exclude_weeks`（默认 2）周，有效周数不足 `steam_min_decay_weeks` 则数据不足
- **新品排除**：上市不满 `steam_min_listed_weeks`（默认 10）周 → 直接 REJECT（调研结论：新品首发价为阶段峰值，最初几周常跌 30–50%，价格极不稳定，详见 `docs/research/新品上市价格波动调研_2026-12-23.md`）
- **预测一周后退出价** = Steam 当前价 × (1 − Steam 周跌幅)；尖峰标的取 `min(预测价, 尖峰回落基准)`
- **比值** = 场地价格 ÷ (预测一周后退出价 × 0.8696)
- **购买决策**（买侧，2026-12-23 细化单价/数量/仓位规则）：
  - **单件价格区间** `min_price=10` ~ `buy_max_item_price=100` 元：<10 元不参与（省 Steam 请求），>100 元不买不挂求购；越界的候选不会拉取 Steam 历史
  - **按单价动态目标折扣**：
    - 单价 ≤ `buy_base_price=50` 元 → 目标比值 `0.75`
    - 单价 50~100 元：每多 10 元目标比值降 `0.01`（即 0.1 折）：60元 0.74 / 70元 0.73 / 80元 0.72 / 90元 0.71 / **100元 0.70**
    - 卖一筛选线 = 该价位目标比值 + `buy_ask_tolerance=0.10`（50元档 0.85；100元档 0.80）
  - 卖一比值 ≤ 该价位目标比值 → **直接买卖一（BUY）**
  - 目标比值 < 卖一比值 ≤ 筛选线 → 观测该品种**求购买一**：
    - 买一比值 ≤ 该价位目标比值 **且当前买一价严格低于目标限价** → **挂该目标折扣价求购单（BID）**：限价 = ⌊目标比值 × 预测退出价 × 0.8696⌋（0.1 元步长向下取整），我方即成为买一。当前买一取平台**真实求购订单簿**最高价：UUYP 走 `getTemplatePurchaseOrderListPC`（`/api/deviceW2` 取 uk 校验头），BUFF 走 `market/goods/buy_order`；取不到才回退 csqaq/smis 快照
    - 买一比值 > 目标比值 → 挂目标折扣无法成为买一 → 拦截 `bid_above_target`
    - 当前买一价已等于目标限价（比价达标但同价）→ 平台按时间优先新单排在队尾成为买二 → 拦截 `bid_tie_target`
    - 缺买一数据 → 观察 `bid_missing`
  - 卖一比值 > 筛选线 → 拦截 `ask_ratio_over_screen`
  - **仓位/数量**：
    - 单品种数量上限 `buy_max_per_item=3` 件
    - 单价 ≤50 元：同品种投入上限 `max_pos_value=50` 元（如 27 元只能买 1 件，15 元可买 3 件）
    - 单价 50~100 元：单件限购 1 件（`price_tier_qty_cap`），受单品价格上限 100 元约束
    - 尖峰标的仓位上限减半
  - 求购买一来源：UUYP 用 csqaq `buy_price` 曲线最新点（失败回退快照 `yyyp_buy_price`，标≈）；BUFF 用求购簿 `buff_buy_orders`（失败回退快照 `buff_buy_price`，标≈）
- **求购比** = Steam买一 ÷ 卖一；<0.85 的市场成交以卖家砸单为主，挂卖单极慢，直接过滤
- **尖峰**：Steam 官方历史中近 7 日中位价相对 8~90 日前基线涨幅 ≥15%，或近 14 天日 VWAP 出现连续 ≥2 天高于前 30 天基线 15% 且已回落 → 判定近期尖峰（已回落尖峰同时从当前 100 笔均价中剔除尖峰日成交）；`spike_guard=reprice` 时退出价取预测退出价与回落基准较小者并仓位减半，`filter` 直接剔除
- **卖侧改价参考** = UUYP 实时挂单簿的**他人最低价**（UserId 排除自己；csqaq 快照有滞后幽灵价，禁止用于触发动作）
- **策略底线**：资产不允许可交易空窗——灰色带(0.70~0.75)不下架只提醒，催出而非观望
- **出口评估**（三场地 × 挂卖一/丢买一，每轮推送「最优出口提醒」）：
  - 到手 = 价 × 费率（UUYP 0.99 / BUFF 0.985 / Steam 0.8696），场地按到手价比较
  - **挂卖一 vs 丢买一** 由成交与买一的贴近度判定：Steam 用 成交价7（唯一真实成交数据）；
    UUYP/BUFF 无成交数据，用 买一/卖一 比价代理（<0.88 = 卖一虚高）
  - 卖一虚高 → 贴成交价挂（Steam 锚点=成交价7）或直接丢买一——防"僵尸卖一慢慢阴跌，
    几天后还不如当初砸买一"
  - **双挂等净**：BUFF挂价 = UUYP挂价 × 1.0051，两边到手一分不差、买家曝光翻倍
  - BUFF 求购价按需深查（gate+缓存+限量）；Steam 无求购数据（暂缺）

## 价格观测与投资决策

交易执行之外的两层数据/规则基础，全部落在 `data/price_obs.db`（gitignore，不会入库），与现有 10 分钟调度衔接：

### 价格观测层（`core/price_obs.py`）

| 表 | 内容 | 写入时机 |
|---|---|---|
| `market_snaps` | 全池挂刀快照（UUYP/BUFF/Steam 卖一/**求购买一**/挂单量/日成交/多口径卖买比值） | 复用买侧扫描已拉取的 csqaq 原始行，按 `obs_interval_min` 节流；独立快照 `price_obs.py snapshot` |
| `observations` | 候选信号观测（实时卖一、**求购买一/买一比值**、Steam 现价/预测退出价/周跌幅、上市周数、尖峰、比值等） | 买侧候选验证/估值后 |
| `holdings_snaps` | 持仓价格快照（数量、UUYP/Steam 价、比值、买一） | 调度每轮 `build_rows` 后，按 `obs_holdings_interval_min` 节流 |
| `decisions` / `trades` / `forward_outcomes` | 投资决策、人工成交、T+7 前瞻结果 | 见下 |

- 买侧扫描每轮本来就会拉 csqaq 挂刀榜，观测层通过 `scan_candidates(..., collect=...)` 回调**复用原始行**，不增加请求量；`watcher` 里另有 `maybe_auto` 兜底（买侧扫描关闭/失败时才独立抓取）
- 查询：`python core/price_obs.py show "AK-47 | Redline" --days 30 [--json]`、`python core/price_obs.py stats`、`python core/price_obs.py snapshot [--pages 8]`

### 买侧自动执行（10 分钟调度内置）

调度每轮（`watcher_inv.py auto`，非 dry-run）执行：发现扫描（用平台真实求购订单簿取买一）→ 对命中 BUY/BID 发微信推送 → 调 `auto_place_buy_orders` **自动挂 UUYP/BUFF 求购单**（BUY 严格低于卖一取最高 0.1 合法步长价，BID 按目标折扣价向下取 0.1 步长；**提交前再次实时复核平台求购订单簿，若当前买一 ≥ 我方目标价（无法成为买一）则跳过**；已有同品种求购单跳过；受 `max_open_orders`/`max_frozen` 限制）→ `order_monitor` 复查现有 UUYP + BUFF 求购单（Steam 跌价比值不达标或平台卖一跌破求购价 → 自动撤单；订单消失/疑似成交/部分成交 → 推送提醒）。`notify_only` 只约束卖侧上架/改价/下架；买侧自动挂单/撤单由 `buy_auto_place_enable`(UUYP)、`buy_auto_place_buff_enable`(BUFF)、`order_monitor_auto_cancel` 控制。

### 发现层数据源（smis 为主，csqaq 回退）

`core/smis.py` 通过还原的 smis.club 前端请求头调用 `/api/commodity/exchange`（model=0 平台买→Steam卖方向），
请求时带 `platforms=buff/uuyp`、平台价 `10~100元`、成交量≥`min_turnover`、比例≤`smis_max_ratio`，按 smis 用准确 Steam 卖一算出的
挂刀比例升序取页（`buy_scan_pages`/`--pages` 页，每页≤50）。smis 返回的 `uuypId/buffId` 与 csqaq 的 `template_id/buff_id` 一致，
可直接接现有实时验证（UUYP 挂单簿 / BUFF 求购簿）流程；`price_obs` 落库通过归一化回调复用。

- 发现层不再信任 csqaq 的 Steam 价格：UUYP/BUFF 价格实测两家一致且准确；Steam 价格改由 smis 的 `steamSellPrice/steamBuyPrice`
  （官方订单簿）做流动性过滤，最终预测退出价仍由我们直连 Steam 官方 `pricehistory` 计算；形态/尖峰信号也改用同一份 Steam 历史，
  不再调用 csqaq 的 Steam 曲线
- smis 请求全部失败时先回退 `data/smis_cache.json`（`smis_cache_minutes` 内有效），仍无数据则自动回退原 csqaq 发现层
- smis 来源的候选没有 csqaq `goodId`：先按 Steam 预测退出价算出比值，再对进入 UUYP 求购筛选带（需实时买一）的候选用 csqaq 按名称补查 `goodId` 并查询实时买一（2026-12-24 修复：此前 goodId 补查在 enrich 之前读取 ratio_ask，导致永远不查、误用 smis 快照买一）；查不到才用 smis 快照买一（标≈）

### 求购单复查（每 10 分钟调度内置）

`core/order_monitor.py` 在调度每轮（`cmd_auto_loop`，非 dry-run）自动执行，也可手动跑 `python core/order_monitor.py check [--dry-run]` / `python core/order_monitor.py dump`：

- 拉取当前 UUYP **求购中**订单（`search_purchase_order_list(status=20)`）与 BUFF **正在求购**订单（解析 `https://buff.163.com/market/buy_order/wait_supply?game=csgo` html），逐单用最新 Steam `steam_price_now/周跌幅 → steam_pred7` 重算（若触发近期尖峰回落，同样取 `min(steam_pred7, spike_base)` 作为退出估值）：
  `现值比值 = 求购限价 ÷ (steam_pred7 × 0.8696)`，要求 ≤ 该单价档目标比值（≤50元 0.75；50~100元每多10元 −0.01；100元 0.70）
- 不满足（典型：Steam 价格下跌导致预测退出价走低）→ 非观察模式**自动撤单**（UUYP: `uu.delete_purchase_order`；BUFF: `POST /api/market/buy_order/cancel`）并推送新目标价；`notify_only=true` 或 `order_monitor_auto_cancel=false` 时只推送「建议撤单」。平台卖一实时取数：UUYP `GetCsGoPagedList`，BUFF `market/goods/sell_order`
- **真实求购队列名次**（`order_monitor_rank_check=true`）：每轮读平台真实求购订单簿定位我方订单——UUYP 用 `getTemplatePurchaseOrderListPC`（`purchaseNo` 匹配），BUFF 用 `market/goods/buy_order`（订单 `id` 匹配），按价格降序/同价平台时间优先排名；**被其他人（含自动加价脚本）超价后，只要仍在买一~买三（`order_monitor_max_rank=3`）就不撤单**；跌出前 3 → 撤单 `rank_too_low`，避免长期排队。订单簿读取失败本轮跳过名次判断
- 上市不足 10 周 / 求购价超出 10~100 元 / 卖一跌破求购价 → 撤单；Steam 抓取失败、数据不足、限频熔断 → **跳过不撤单**；同一订单提醒按 `order_monitor_notify_hours` 冷却，避免每 10 分钟刷屏；订单从列表消失（成交/手动撤销）自动清状态并推送含平台名的「状态变化/可能已成交」；BUFF 订单 `已收货/求购数` 增加时推送「求购单部分成交」
- 求购单缺 `market_hash_name` 时用 `template_id` / 中文名从观测库、决策库反查；解析字段做多别名兼容，首次有真实挂单可先跑 `dump` 核对字段名与价格单位

### 投资决策层（`core/invest_decision.py`）

- **规则引擎**（纯函数 `decide_candidate`）：对每个候选输出 `BUY`（直接买卖一）/ `BID`（挂 0.75 目标折扣求购单成为买一）/ `WATCH` / `REJECT` 及原因代码与证据
  - 上市不满 `steam_min_listed_weeks`（默认 10 周）→ REJECT `new_listing`；缺 Steam 预测退出价 → REJECT `steam_metrics_missing`
  - 单件价格须在 [10, 100] 元；按单价得到目标比值（≤50元 0.75，每多10元 −0.01，100元 0.70）与筛选线（目标+0.10）
  - 卖一比值 = 卖一 ÷ (预测退出价 × 0.8696)；≤目标比值 → BUY；目标~筛选线看求购买一：买一比值 ≤目标且当前买一价 < 目标限价 → BID；买一比值 >目标 → REJECT `bid_above_target`；同价已占位 → REJECT `bid_tie_target`；缺买一 → WATCH
  - 数量/仓位：单品种≤3件；单价≤50元同品种≤50元；50~100元单件限购1件
  - 流动性（日成交/Steam求购比）/ 同品种 `cooldown_days` 冷却 / 熔断（连续亏损或周回撤）照旧
  - 尖峰：`spike_guard=reprice` 出口价取预测退出价与回落基准较小者并仓位上限减半；`filter` 直接剔除
  - 仓位 = min(订单簿目标价内档位数或挂求购默认件数, `buy_max_per_item`, 单品仓位 `max_pos_value` 能买件数, 日预算剩余, 冻结余额剩余)
  - 预期毛利 = (预测退出价 × 0.8696 − 实际入场价) × 件数（BID 入场价=目标求购限价）
- **决策留痕**：所有候选（含被拦截的）写入 `decisions`，带完整证据链（Steam 现价/周跌幅/预测退出价/上市周数、卖一比值、求购买一与买一比值、目标求购限价、尖峰、流动性、预期毛利等）；被 REJECT 的默认不推送但日志可见（`decision_filter_enable=false` 可关闭过滤）
- **推送**：表格列 动作/卖一比值/买一比值/周跌/Steam现价/预测退出/求购买一/卖一/场地/预期毛利；决策摘要区分「直接买」与「挂求购（限价、当前买一）」；`auto_buy_test.py --mode qiugou --yes` 对 UUYP 与 BUFF 场地的 **BUY/BID 决策统一挂求购单**（不需要「立即购买」接口）：BUY 贴卖一价挂求购，BID 挂目标折扣限价；两者提交前按平台求购价步长（`uuyp_buy_price_step` / `buff_buy_price_step` = 0.1，实测 UUYP/BUFF 求购最小单位均为 0.1 元）向下取整，即卖一为 13.64 时挂 13.6——保证不超过卖一/目标价且为平台合法可挂价。BUFF 下单走 `market/buy_order/create/preview` → `market/buy_order/create`（先求后付，供应后扣款），已挂单通过 `market/buy_order/wait_supply` 页面解析
- **成交记录**（人工/后续自动化回填）：`python core/invest_decision.py mark-buy <名字> --price 27.5 --qty 1 [--venue UUYP]`、`mark-sell <名字> --price 31 --qty 1`；用于持仓、冷却、日预算与熔断计算
- **前瞻日志**：每个信号在 T+`hold_days`（默认 7 天）后自动从 `market_snaps` 取退出快照，计算：
  - 同场地 ask 退出收益（扣卖出手续费）、Steam 退出参考、买一退出参考
  - 折扣比值变化（`ask ÷ Steam买一/卖一 × 0.8696`）
  - **同价位十分位匹配基准**中位收益与超额（样本不足回退全池中位）
  - 到期仍无快照（超出容差+1 天宽限）标 `no_data`
- **复盘报告**：`python core/invest_decision.py review [--days 90] [--save]`，按 BUY/BID/WATCH/REJECT 分组统计样本数、胜率、平均 ask 退出收益、超额、比值变化、Steam 退出参考，并汇总实盘成交盈亏；完成样本 <26 条时提示仅作冒烟测试
- 回归测试：`python tests/test_price_obs.py`、`python tests/test_invest_decision.py`、`python tests/test_steam_metrics.py`、`python tests/test_order_monitor.py`（纯本地临时 DB/合成日线，零网络）

## 数据源与限速备忘

| 数据 | 来源 | 限制 |
|---|---|---|
| UUYP 全部接口 | api.youpin898.com | **分页 pageSize 上限 20**（传大会静默返回空）；实时挂单簿限频时静默返回空（已加缓存/退避） |
| Steam pricehistory | steamcommunity.com | 需 cookie，429 退避，每轮限量 |
| Steam priceoverview | steamcommunity.com | 无需登录，30 分钟缓存 |
| BUFF sell_order / buy_order / goods | buff.163.com/api（`api.buff.163.com` 本机不可达） | 需 session cookie，2s 间隔 |
| csqaq | api.csqaq.com | IP 绑定制（30s 限速），平台价/UUYP求购曲线/回退发现层与 goodId 查询（Steam价字段不再用于决策） |
| smis.club | smis.club/api | 发现层主数据源（UUYP/BUFF/Steam 卖一买一+24h成交，按准确 Steam 算比例升序；pageSize≤50；行情有约 10~30 分钟快照延迟；接口靠前端混淆 Auth 头，失败回退本地缓存/csqaq；需 `cryptography`） |

**全局熔断（防止单轮被拖死）**：Steam pricehistory 撞 429 后只退避一次，仍限则 5 分钟内本轮剩余商品全部跳过；BUFF 域名不可达时同样熔断 5 分钟（否则每件 20s 超时 ×7 件 + 每件 429 退避 120s，会撞上计划任务 15 分钟执行时限，日志停在中间、后续轮次全部被 IgnoreNew 挡掉）。熔断期回退 csqaq 快照 / 成交价留空，不阻断主流程。

## 从旧目录(skin-index)迁移

- 新仓库 `data/` 已迁移真实 config/cookie/state，可直接运行
- 历史日志与 CSV 报告未迁移（在旧目录 `logs/` `reports/`，需要时手动搬）
- **切换时注意**：旧 skin-index 的计划任务必须先停用，否则两套系统会互相打架（双重推送/双重改价）

## 观察模式（只发通知，不动资产）

`data/config.json` 设 `"notify_only": true` 后，调度照常每 10 分钟跑，但**自动上架 / 自动改价 / 自动跟涨 / 自动下架全部不执行**，改为微信推送「调度建议(仅通知)」，由人工决定是否在 App 操作。

- 计划照算（含实时挂单簿、比值、价格快照），推送里带目标价与原因，例如 `[建议改价] … 40.30→41.58 (对手42.0)`
- **状态回滚**：未执行的动作不会写入「已上架/已下架」状态，否则下一轮会误判已处理而不再提醒
- **去重**：建议内容（动作+标的+目标价）不变时不重复推送；价格变了或出现新动作才重推，12 小时兜底
- 转 Steam 提醒里原本「已自动下架」的文案会自动改为「建议下架转 Steam(观察模式,未执行)」
- 买侧收购扫描、出口评估、待发货检测本来就是通知型，**不受影响**
- 恢复全自动：把 `notify_only` 改回 `false`（或删掉），下一轮立即生效，无需重启任务

回归测试：`python tests/test_notify_only.py`（纯 mock，零网络、零资产写）

## Roadmap（未定稿，按优先级）

1. **Phase A**：Steam 侧自动化（接报价/发报价/手机确认自动化/发货前自动撤 Steam 卖单）——蓝图见 `docs/research/Steam侧发货自动化调研` 与 `docs/reference/steampy`；**所需凭据与获取方式见 `docs/CREDENTIALS.md`**
2. **出口评估自动化**：目前三场地比较是推送+人工执行；后续接 BUFF 挂单/砸单 API（cookie 已具备），Steam 端依赖 Phase A
3. ~~**Steam cookie 双令牌自动续期**~~（已实现：`core/steam_session.py`，并支持 price/trade 双账号角色隔离）
4. **个人成交数据回归**：记录每次买入的实际脱手天数，回校 min_turnover / min_bid_ask / spread_warn / hold_weeks
5. **BUFF 自动购买**（需 Steam 确认联动，依赖 Phase A/B）
6. `tests/` 单测补齐：口径计算、形态分类、流动性过滤、出口评估锚点、趋势信号(Theil-Sen/尖峰)
