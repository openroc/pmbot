# pmbot 代码审查报告（Code Review）

- 审查对象：`pmbot` v1.0.0（commit `861b17f`，tag `v1.0.0`）
- 仓库：`git@github.com:openroc/pmbot.git`
- 审查日期：2026-12-10
- 审查方式：静态通读 + 针对性运行时探针（只读；审查过程未修改任何被审查文件，探针脚本为临时文件并已删除）
- 结论：**FAIL — 3 个 High、8 个 Medium、13 个 Low**

---

## 1. 范围与方法

### 1.1 已完整通读的文件（48 个）

| 层 | 文件 |
| --- | --- |
| 核心 | `models.py`、`errors.py`、`config.py`、`logging_setup.py`、`monitoring.py`、`http.py` |
| 接口 | `clients/clob.py`、`clients/gamma.py`、`clients/auth.py` |
| 行情 | `marketdata/collector.py`、`marketdata/recorder.py` |
| 策略 | `strategy/base.py`、`strategy/strategies.py` |
| 风控 | `risk/manager.py`、`risk/guards.py` |
| 执行 | `execution/broker.py`、`execution/engine.py`、`execution/paper.py`、`execution/live.py` |
| 模拟 | `simulation/synthetic.py`、`simulation/backtest.py`、`simulation/metrics.py` |
| 编排 | `app.py`、`cli.py` |

同时读取了 `config/config.yaml`、`tests/`（16 个文件）、`docs/`（6 篇）作为交叉验证基准，并对已安装的 `py-clob-client 0.34.6` 做了签名内省（`OrderArgs`、`ClobClient.get_orders/post_order/cancel`）。

### 1.2 验证方法

- 每一条结论都在**当前代码**上复核过调用方、测试与数据流；
- 高风险结论用一次性探针脚本**实际跑出复现**（脚本位于工作区根目录的 `_review_check*.py`，审查结束后已删除）；
- 子审查线独立复核了 15 条管道层结论，主审逐条回读源码验证后才并入本报告；
- 未采用任何"看起来像问题"的猜测项。

### 1.3 环境边界（影响结论的适用范围，非缺陷）

本机**无出网权限**（`clob.polymarket.com` / `gamma-api.polymarket.com` 全部超时，仅阿里云 PyPI 镜像可达）。因此：

- 所有 API 契约结论基于**已安装的 `py-clob-client 0.34.6` 源码**与仓库自身 fixture，**不是**真实交易所响应；
- 交易所响应的具体字段形状（如 `/book` 的 `timestamp` 单位）**未经真实验证**，相关结论已明确标注；
- 所有测试仍为全绿（110 passed），说明现有测试**没有覆盖**下面这些路径。

---

## 2. 结论概览

| 严重度 | 数量 | 分布 |
| --- | --- | --- |
| **High** | 3 | live 订单生命周期断裂、防御性止损无法平仓、行情录制功能完全失效 |
| **Medium** | 8 | 仓位翻转成本基准错误、总敞口限制对空头失效、碎屑仓位无法平仓、陈旧行情驱动止损、交易循环非 `PMBotError` 即死、doctor 退出码恒 0、配置文件缺失静默回落默认值、告警风暴 |
| **Low** | 13 | 零成交被报成"部分成交"、纸面成交 ID 不唯一、指标口径错误、掩码泄露 8 位密钥、未知策略参数被吞、若干配置项形同虚设等 |

**核心判断：传输层（限流/重试/熔断）、CLOB 请求契约、凭据处理与 `Decimal` 资金链路是扎实的；缺陷集中在"接线"层（app / CLI / config / monitoring）与"下单—成交—平仓"的生命周期闭环上。**

---

## 3. High

### H1 — Live 模式无法跟踪、观测或撤销自己的订单

**位置**：`src/pmbot/execution/live.py:71-98`、`src/pmbot/clients/clob.py:253-277`、`src/pmbot/execution/engine.py:247-284`

**缺陷**：内部生成的 `client_order_id`（uuid4）**从未被发送到交易所**。`signing_build_order()` 构造的 `OrderArgs` 只有 `token_id / price / size / side / fee_rate_bps / nonce / expiration / taker` 八个字段，**没有 client order id**（已内省确认）。而 `LiveBroker.cancel_order()` / `get_state()` 却用这个 uuid 去匹配交易所返回的 `clientOrderID`——两者永远不相等。

**复现**（探针，模拟交易所返回签名哈希作为 clientOrderID）：

```
cancel_order(our_id) returned: True
  exchange received cancel for: ['our-internal-uuid-1234']   <-- 传错了 ID
get_state(our_id) -> None                                     <-- 永远查不到状态
```

**影响**（按严重度递增）：

1. **撤单静默失败**：`PolymarketCLOBClient.cancel_order()` 只在异常时抛出，交易所回"未找到该订单"是正常 HTTP 200 响应 → `LiveBroker.cancel_order()` 返回 `True` → 引擎在 `shutdown()` / 熔断时**以为已撤单，实际订单仍挂在交易所上**。
2. **成交无法观测**：`get_state()` 恒为 `None` → `_collect_fills()` 拿不到任何 fill；只有 ack 里 `size_matched > 0` 时才会补一个成交。挂单中途成交完全不可见。
3. **系统自锁**：未成交的 LIVE 订单既不会被 `resolve_open()`（`engine.py:169-170` 只在 MATCHED 时解除），也不会在超时后被撤销（`engine.py:276-283` 的撤销分支因 `time.monotonic() < deadline` 不成立而不触发）。**累计 8 张挂单后 `max_open_orders` 触发，机器人彻底停止交易**，且这 8 张单永远撤不掉。
4. 现有测试 `tests/test_live_path.py` 用桩客户端返回的 `clientOrderID` 与被测 id 恰好一致，因此掩盖了该缺陷。

**修复方向**：以 ack 返回的 `orderID`（`payload["orderID"]`）作为与交易所关联的主键——`place_order()` 已经拿到了它，只需把 `exchange_order_id` 存进 guard 的挂单登记表，并让 `cancel_order()` / `get_state()` 优先按该 ID 查询；若仍需使用自有 ID，则必须找到交易所支持的传递方式（py-clob-client 的 `nonce` 不是这个用途）。

---

### H2 — 防御性止损用中间价下单，几乎必然挂单不成交，仓位不会被平掉

**位置**：`src/pmbot/risk/manager.py:376-409`（生成 CLOSE 信号）、`src/pmbot/execution/engine.py:187-221`（`_build_order`）

**缺陷**：`stop_loss_signals()` 用 `book.mid` 作为平仓价，`_build_order()` 对 `Action.CLOSE` 直接沿用该价格（只做 tick 取整），**不是用买一价（平多）或卖一价（平空）**。中间价位于买卖价之间，因此这张平仓限价单**不跨价差**，在纸面/回测里变成一张永远挂着的 REST 单。

**复现**（探针：bid 0.39 / ask 0.40，多头 500 股 @0.55，浮亏 −77.5）：

```
stop signals  : [('CLOSE', '0.395', 'stop loss: unrealised P&L -77.50 exceeds 18.45')]
order sent    : SELL @ 0.40 x 500.00
fills         : []
position after: 500          <-- 仓位原封不动
```

**影响**：`docs/RISK_CONTROLS.md` 声称的"止损会强制平掉超限仓位"在真实路径上**不成立**——恰恰在下跌行情（买一价已下移）中最容易失效。回测里该单会被立即撤销，仓位长期挂着，浮亏继续扩大，`max_drawdown` 成为唯一实际生效的防线；live 模式里它会变成一张挂在盘口上的卖单，直到价格反弹到中间价才成交。**这正是"止损"最需要生效的场景失效。**

**修复方向**：平仓单的定价应取**可成交方向的一侧**——平多用 `best_bid`、平空用 `best_ask`（或直接用市价/可扫价类型），并在文档中同步说明。

---

### H3 — 行情录制功能在所有出厂路径上从未启用，文档描述的工作流不可用

**位置**：`src/pmbot/app.py:59-107`（`TradingApp.__init__`）、`src/pmbot/app.py:285-292`（`build_app`）、`src/pmbot/cli.py:153-179`（`cmd_paper` / `cmd_live`）

**缺陷**：`MarketDataRecorder` 全仓库只在两处被构造：`cli.py:141`（**回测的读取端**）和 `tests/test_marketdata.py:76`。`TradingApp` 只是**接收**一个 `recorder` 参数（默认 `None`），而 `build_app()` / `cmd_paper()` / `cmd_live()` **从不传入**。

**复现**：`app.recorder is None → True`；用出厂 `config/config.yaml`（`market_data.record: true`）跑 `pmbot paper` 后，配置的 `data/marketdata.sqlite` **根本没有被创建**。

**影响**：

1. `pmbot backtest --db data/marketdata.sqlite` 必然以退出码 2 结束（"no recorded snapshots found"）——`docs/INSTALLATION.md` 描述的"paper → backtest"流程**无法执行**；
2. `market_data.record`、`market_data.db_path`、`PMBOT_DB_PATH` 三个配置项完全惰性；
3. **文档失实**：`docs/INSTALLATION.md`（"Paper mode also writes every book it sees to the recorder database"）、`docs/CONFIGURATION.md`、`docs/OPERATIONS.md`（数据文件表）、`docs/ARCHITECTURE.md` 均描述了该行为。

**修复方向**：在 `TradingApp.__init__` / `build_app()` 中，当 `settings.market_data.record` 为真时构造 `MarketDataRecorder(settings.market_data.db_path)`，并让 `setup_collector()` 收到它（`shutdown()` 里的 `recorder.close()` 已经就位）。

---

## 4. Medium

### M1 — BUY 侧仓位翻转后保留旧成本均价（与 SELL 侧不对称）

**位置**：`src/pmbot/risk/manager.py:150-165`

**缺陷**：`apply_fill()` 的 BUY 分支在"平空后反手做多"（`position.size` 由负转正）时**没有更新 `avg_price`**，仍保留空头的旧均价；而 SELL 分支在同样情形下（第 181-183 行 `position.size < 0 → avg_price = price`）**是正确的**。

**复现**（探针：空 10 @0.50，买入 15 @0.40）：

```
size       : 5      (正确)
avg_price  : 0.50   (应为 0.40)
unrealised at mark 0.40: -0.50   (应为 0)
```

**影响**：反手后新多头的成本基准错误 → 未实现盈亏、止损触发阈值、后续平仓的已实现盈亏全部偏移。`market_headroom()` 对"减仓类"交易允许 `current + cap_shares`，因此**买入足以覆盖空头并反手是可达路径**（策略发出 BUY 且头寸为负时）。

**修复方向**：BUY 分支补上 `position.size > 0 → avg_price = price`（与 SELL 分支对称）。

---

### M2 — 总敞口上限对空头完全失效

**位置**：`src/pmbot/risk/manager.py:113-119`、`src/pmbot/risk/manager.py:351-366`

**缺陷**：`RiskManager.total_exposure` 的文档写的是"Total **absolute** market value"，但实现取的是 `Portfolio.market_value` 的**有符号**和。空头头寸的 `market_value` 为负（`models.py:236-239`），于是净空头时 `total_exposure` 是**负数**，永远小于上限。

**复现**（探针：空 1000 股 @0.50，equity 1000）：

```
signed market_value: -500.00
total_exposure     : -0.5      (上限 0.6)
per-market exposure: 0.5
```

**影响**：一个名义 500（= 权益的 50%）的空头，对总敞口上限**完全不可见**。单市场上限（25%）仍能兜底，但总敞口可随市场数累积到 N×25%，突破 `max_total_exposure = 60%` 的既定语义。

**修复方向**：`total_exposure` 与 `evaluate()` 中的 `projected_exposure_value` 均按**绝对值**口径计算（多空对称）。

---

### M3 — 小于 `min_order_size` 的残余仓位永远无法平掉

**位置**：`src/pmbot/execution/engine.py:198-201`、`src/pmbot/risk/guards.py:135-138`

**缺陷**：`Action.CLOSE` 的订单量直接取 `abs(position.size)`，随后照常过 `check_size()` 的最小单量校验。

**复现**（探针：残余 3.5 股）：

```
close order size: 3.50
ok: False | rule: 'min_order_size' | [min_order_size] size 3.50 below 5
position after: 3.5        <-- 永久无法平掉
```

**影响**：一笔 5 股的订单部分成交成 3.5 股后，剩余仓位既平不了也触发不了止损，会一直挂在组合里并影响权益/敞口计算。

**修复方向**：减仓类订单（CLOSE / reduce-only）应豁免最小单量校验——交易所允许 reduce-only 订单低于最小下单量。

---

### M4 — 止损与盯市路径使用已被系统判定为"陈旧"的行情

**位置**：`src/pmbot/app.py:167-172` 对比 `src/pmbot/app.py:190-215`

**缺陷**：策略循环显式调用 `collector.require_fresh()` 跳过陈旧行情，但**止损标记图** `marks` 由 `collector.latest_all()` 无条件构建（`app.py:191-195`），随后用它生成 CLOSE 信号并给该信号定价；`_mark_positions()`（`app.py:209-215`）同样不做新鲜度过滤。

**复现**（探针：60 秒前的行情，`is_stale() == True`）：策略路径已跳过该 token，但 `step()` 仍以**陈旧中间价 0.39** 生成并提交了一张 CLOSE 订单。

**影响**：系统一边拒绝用陈旧价格交易，一边用同一陈旧价格平仓和盯市；权益、回撤、日亏限额也建立在陈旧标记之上。

**修复方向**：`marks` 只取通过 `require_fresh` 的行情；陈旧 token 不触发止损；`_mark_positions()` 不覆写为陈旧中间价。

---

### M5 — 交易循环遇到任何非 `PMBotError` 异常即终止

**位置**：`src/pmbot/app.py:230-251`、`src/pmbot/cli.py:234-247`

**缺陷**：`run()` 只在 `collector.poll_once()` 外包了 `except PMBotError`，而 **`self.step()` 完全无保护**；`cli.main()` 也只捕获 `PMBotError` 与 `KeyboardInterrupt`。

**复现**（探针：客户端抛出 `sqlite3.OperationalError`）：`ESCAPED FROM run(): OperationalError database is locked`（`finally` 里的 `shutdown()` 仍执行，但机器人已死，CLI 会打印 traceback 并以退出码 1 结束）。

**影响**：一次瞬时/意外异常即终止整个交易会话（live 模式下机器人直接下线，而不是降级继续），与 `docs/ARCHITECTURE.md` 中"market_data failures do not kill the loop"的描述矛盾。H3 修好之后，录制器的 sqlite 错误将成为现实触发路径。

**修复方向**：`poll_once()` 与 `step()` 外层均捕获 `Exception`，经 `monitor.record_error()` 记录后继续下一轮。

---

### M6 — `pmbot doctor --offline` 恒返回退出码 0，即使检查失败

**位置**：`src/pmbot/cli.py:52`

**缺陷**：`return 0 if report["ok"] or args.offline else 1`。

**复现**（探针）：报告内容为 `{"name": "credentials", "ok": false}` 且顶层 `"ok": false`，进程退出码却是 **0**。

**影响**：任何以 doctor 退出码作为门禁的 CI / 包装脚本都会看到"绿灯"，而检查实际是失败的。

**修复方向**：改为 `return 0 if report["ok"] else 1`；`--offline` 只应跳过 `clob-api` 这一项（标记为 `skipped`），不应改变其余检查的退出语义。

---

### M7 — 配置文件路径不存在时静默回落到内置默认值

**位置**：`src/pmbot/config.py:262-273`

**缺陷**：`Settings.load()` 只在**显式传入** `path` 时才在文件缺失时抛 `ConfigError`；当路径来自 `PMBOT_CONFIG` 或默认相对路径时，缺失文件会静默得到 `raw = {}` → 全部使用内置默认值。

**复现**（探针：`PMBOT_CONFIG=no/such/config.yaml`）：doctor 报告 `"config", "ok": true, "detail": "mode=paper, bankroll=1000.0"`，**完全没有提到文件缺失**。

**影响**：机器人在操作者意料之外 defaults 下启动（paper 模式、bankroll 1000、无 token、默认风控），且 doctor 还报告配置健康——属于校验绕过。

**修复方向**：解析出的路径（无论来自 env 还是默认值）不存在时抛出 `ConfigError`，至少也要显式告警并指出文件名。

---

### M8 — 告警风暴：越过阈值后每个错误都会再发一次告警与一次 webhook

**位置**：`src/pmbot/monitoring.py:54-68`

**缺陷**：`record_error()` 只要 `window_count >= threshold` 就调用 `raise_alert()`，**没有边沿检测、没有冷却、没有重新武装**。

**复现**（探针：threshold=2）：连续产生 "2 errors"、"3 errors"、"4 errors" 三次告警，每次都尝试一次 webhook 投递。

**影响**：结合 `app.py:171` 的"每个 token 每次轮询记一次 `stale_data`"，2 个 token + 2 秒轮询 ≈ 1 次/秒的持续告警与 webhook POST；`ErrorMonitor._alerts` 列表也会无界增长。

**修复方向**：只在阈值**跨越**时告警（或加冷却/重新武装），并对保留的告警列表设上限。

---

## 5. Low

### L1 — 零成交被报告为"partially filled"

**位置**：`src/pmbot/execution/engine.py:165-166`

`result.ok = bool(fills) and fills[0].size >= order.size`；`result.reason = "" if result.ok else "partially filled"`。当 `fills` 为空时同样是 `"partially filled"`。

**探针实证**：`ok: False | reason: 'partially filled' | fills: []` —— 一张完全没成交的订单被记为"部分成交"。这会掩盖 H2 描述的"挂单不成交"问题，使日志读起来像正常现象。

**修复方向**：区分"无成交"与"部分成交"两种原因。

### L2 — 纸面交易所订单 ID 永远相同

**位置**：`src/pmbot/execution/paper.py:58`、`src/pmbot/execution/paper.py:126`

`self._counter` 初始化为 0 后**从未自增**，所有纸面订单的 `exchange_order_id` 都是 `"paper-0"`。

**探针实证**：`order a exchange id: 'paper-0'` / `order b exchange id: 'paper-0'`。

**影响**：paper 模式下的订单核对与日志无法区分订单（交易所真实模式下不受影响）。**修复方向**：`place_order` 成功后 `self._counter += 1`。

### L3 — `exposure_ratio` 指标口径与名称不符

**位置**：`src/pmbot/simulation/backtest.py:210-216`

`exposure_ratio` 实际统计的是"权益发生变化的步数占比"，而非任何形式的敞口暴露（时间在市比例或平均毛敞口）。

**影响**：仿真报告中的该指标无解释力，可能被误读为风险暴露。**修复方向**：改名为"权益变动步占比"，或改为真正的时间在市比例 / 平均毛敞口。

### L4 — 交易统计器在反手时丢失新开的仓位

**位置**：`src/pmbot/simulation/backtest.py:59-94`

`_TradeTracker.on_fill()` 在反向成交超出原仓位时，只平掉被覆盖的部分，**超出部分形成的新仓位不再被跟踪**。

**探针实证**：买入 10 后卖出 15 → 记录 1 笔交易，被卖出的超出 5 股所形成的空头完全未被统计。

**影响**：回测的胜率/盈亏比等指标在发生反手时低估交易次数。**修复方向**：平仓后若仍有剩余量，用反向开仓的语义继续跟踪。

### L5 — `masked()` 对短密钥泄露 8/13 个字符

**位置**：`src/pmbot/clients/auth.py:51-64`

`f"{value[:4]}...{value[-4:]}" if len(value) > 12 else "***"` —— 长度刚过 12 的密钥会暴露**首尾各 4 位**（13 位密钥泄露 61%），且该输出由 `pmbot doctor` 打印（`app.py:315`），会进入 CI 日志。

**修复方向**：只显示固定长度前缀（不显示后缀），或把阈值提高到远高于真实密钥长度并对短值完全脱敏。

### L6 — 未知策略参数被静默吞掉

**位置**：`src/pmbot/strategy/strategies.py:46`、`src/pmbot/strategy/strategies.py:147`

两个策略构造函数的 `**_ignored: object` 吞掉一切未知参数，而 `strategy.params` 是自由 dict（`config.py:49`），**不经过章节级的未知键校验**。

**影响**：`threshold` 拼成 `threshhold` 之类，机器人以与操作者预期不同的阈值/价差交易且无任何提示——交易系统里的静默行为漂移。**修复方向**：移除 `**_ignored`，按构造签名校验未知参数并抛错。

### L7 — `http.py` 的 `stats["failures"]` 口径错误且无人读取

**位置**：`src/pmbot/http.py:145`、`src/pmbot/http.py:221`

只有传输层异常耗尽重试才自增；HTTP 429/5xx 走 `RateLimitError`/`TransportError` 分支（`http.py:204-209`）时**不自增**。同时全仓库无人读取 `session.stats`。

**影响**：当前无行为影响，但该指标一旦被展示就是误导性的。**修复方向**：对所有失败请求统一自增，并在 doctor / status 中消费 `stats`——或直接删除该计数器。

### L8 — 日志与退避配置在 7 个 CLI 命令中的 5 个上被忽略

**位置**：`src/pmbot/cli.py:237`、`src/pmbot/cli.py:60-65`、`src/pmbot/cli.py:88-93`

`main()` 无条件 `configure_logging(level="INFO")`；只有 `cmd_paper`/`cmd_live` 经由 `build_app()` 重新按配置初始化。`cmd_markets`/`cmd_book` 构造 `ResilientSession` 时也没有传入 `backoff_base_s`/`backoff_max_s`。

**影响**：`monitoring.json_logs`、`PMBOT_LOG_LEVEL`、`network.backoff_*` 对 `doctor|markets|book|simulate|backtest` 五个命令**无效**，这些命令也不写日志文件。**修复方向**：在 `main()` 中统一按 settings 配置日志，并把退避参数传给所有 `ResilientSession`。

### L9 — 两个配置项被声明、被文档化、被校验，却无任何实现

**位置**：`src/pmbot/config.py:110`（`network.data_host`）、`src/pmbot/config.py:219`（`monitoring.heartbeat_interval_s`）

全仓库 grep 只在 config.py 与文档中出现，无读取方、无 data-API 客户端、无心跳任务。

**影响**：两个旋钮暗示存在实际不存在的能力，改动它们毫无效果。**修复方向**：实现，或从配置与文档中移除。

### L10 — 状态输出既漏报 token 又多报持仓

**位置**：`src/pmbot/app.py:270-282`、`src/pmbot/models.py:257-260`

* `status().tokens` 取 `self.settings.token_ids`——当配置用的是 `market_ids` 时（token 在运行时由 `resolve_tokens()` 解析），该字段恒为空，与实际交易对象不符；
* `status().positions` 取 `len(self.portfolio.positions)`，而 `Portfolio.position()` 会为**每个被触及的 token** 插入 size=0 的占位行（`engine.py:106` 每次执行信号都会调用），因此把零持仓计为持仓。

**影响**：CLI 末尾的 JSON（`cli.py:160, 178`）是运维/监控的主要依据，却同时低报 token、高报持仓。**修复方向**：在 app 上保存解析后的 token 列表；持仓只统计 `size != 0` 的行。

### L11 — `history_window` 未做校验

**位置**：`src/pmbot/config.py:237-255`、`src/pmbot/marketdata/collector.py:43`、`src/pmbot/marketdata/collector.py:108`

`Settings.validate()` 未检查该项。`history_window: 0` → `deque(maxlen=0)` 静默丢弃所有快照 → `MomentumStrategy` 永远返回 "not enough history"；`history_window: -1` → `deque` 构造抛 `ValueError`（**非 `PMBotError`**）→ 结合 M5 直接带 traceback 崩在启动阶段。

**修复方向**：在 `Settings.validate()` 中要求 `history_window >= 2`，并以 `ConfigError` 而非 `ValueError` 报错。

### L12 — `pmbot book` 把 0 值中间价/价差报成 `null`

**位置**：`src/pmbot/cli.py:102-103`

`"mid": str(book.mid) if book.mid else None` —— 用了真值判断而非 `is not None`；`Decimal("0.00")` 为假值。

**影响**：合法的零价簿被输出为 `"mid": null`，下游无法与"无数据"区分。**修复方向**：显式判 `is not None`。

### L13 — 新鲜度以交易所时钟为准，而非本地接收时间

**位置**：`src/pmbot/marketdata/collector.py:64-69`、`src/pmbot/clients/clob.py:53-58`

`age_seconds()` 用 `time.time()*1000 - book.timestamp` 计算年龄，而 `book.timestamp` 来自**交易所 payload 的 `timestamp`**（仅当 payload 无时间戳时才回落到本地 `now_ms`）。collector 从不记录快照的**本地到达时间**。

**影响**：本机时钟落后交易所超过 `max_staleness_s` 时，所有年龄被 `max(0.0, ...)` 钳为 0 → **陈旧数据防护静默失效**；时钟超前时，所有 token 被永久判定为陈旧 → 机器人持续记录 `stale_data` 并停止交易。

**注意**：`/book` 响应中 `timestamp` 的单位（秒/毫秒）本机无法联网核实；无论单位如何，"用外部时钟判定本地新鲜度"这一耦合本身都是需要消除的。

**修复方向**：给每个快照打上本地到达时间戳，用它计算年龄；交易所时间戳仅作为元数据保留。

---

## 6. 已核查且确认无问题的部分

以下行为经过逐条验证，**没有发现问题**，列出以说明本次审查的实际覆盖范围：

**传输层** — 令牌桶的加锁与限速正确（锁内补充/扣减、锁外休眠），支持有界突发；熔断器 `closed → open → half_open → closed` 状态机正确，`record_success()` 清零失败计数，`half_open` 下失败会重新打开并刷新计时；可重试状态码 `408/425/429/500/502/503/504` 正确重试，其他 4xx 立即抛 `ApiError` 且不重试；`Retry-After` 数值可解析、非数值回落指数退避 + 抖动；`requests` 的所有异常都被转成 `TransportError`，**不会有 requests 异常逃逸出 `request()`**。

**CLOB 客户端** — 请求路径与参数符合文档化 REST 契约（`GET /markets`、`/markets/{condition_id}`、`/book?token_id=`、`POST /books` 传 `[{"token_id":…}]`、`/midpoint`、`/spread`、`/price`、`/tick-size`），分页使用 `next_cursor`；`_decimal()` 对 `None`/缺键/字符串数字均有防御；bids/asks 被确定性地重排（买降序、卖升序）；**没有任何不支持的关键字被传给 `py-clob-client`**——`get_orders()`、`get_trades(TradeParams(market=…))`、`cancel(order_id)`、`cancel_orders(ids)`、`post_order(order, orderType)` 与已安装的 0.34.6 签名逐项吻合，`open_only` 是 pmbot 自己的参数、从未转发给库。

**凭据** — 只从环境变量读取，不落盘；无任何位置记录密钥/密文/口令；`AuthError` 的消息不包含密钥材料；L2-only 路径自洽（无签名器时 `create_order` 会失败并抛 `AuthError`）；L1-only 路径会通过交易所派生 L2 凭据。

**行情采集** — 乱序快照防护（`book.timestamp < previous.timestamp` 时跳过）正确；历史窗口有界；所有状态访问受 `RLock` 保护；部分抓取失败时缺失 token 的旧快照保留（并因此正确地表现为陈旧）。

**录制器** — 价格/数量以 `TEXT` 存 `str(Decimal)`，往返**精确无损**；SQLite 同时使用 `check_same_thread=False` 与显式锁、WAL 日志模式、逐次提交；schema 以 `IF NOT EXISTS` 幂等创建；`iter_snapshots` / `iter_fills` 能正确还原 `Decimal`。

**配置** — 未知的**章节**键会被 `ConfigError` 拒绝；布尔值从字符串的强制转换正确（`"false"/"off"/"no"` → `False`）；`mode` 与各风控上限均已校验；强制 `max_staleness_s > poll_interval_s`；环境变量覆盖发生在 YAML 合并**之后**、校验**之前**，因此 `PMBOT_MODE`/`PMBOT_BANKROLL`/`PMBOT_LOG_*`/`PMBOT_DB_PATH`/`POLYMARKET_PROXY`/`PMBOT_ALERT_WEBHOOK` 确实生效。

**模型** — 资金链路全程 `Decimal`（`Portfolio`/`Position`/`Order`/`Fill`/`Order.notional`），浮点只出现在展示与元数据中；除零均有防护（`imbalance()` 空簿、`_sweep()` size=0 → `None`、mid/spread 单边缺失 → `None`）；`Portfolio.position()` 返回活对象，外部修改可见。

**策略** — 相同输入下完全确定；动量策略的收益率窗口正确（`app.step()` 传入的历史**已包含当前簿**，故 `mids[-1]` 是当下、`mids[-1-lookback]` 是 N 轮之前）；价差/深度/阈值三道闸门均在产生信号之前；`_round()` 保证价格落在 tick 网格上。

**应用与 CLI** — `shutdown()` 在 `finally` 中撤销挂单、关闭录制器与会话；`main()` 的退出码语义清晰（0 正常、1 `PMBotError`、2 回测无数据、3 live 未确认、130 Ctrl+C）；JSON 输出用 `default=str`，`Decimal` 不会序列化失败；`cmd_live` 无 `--yes` 拒绝启动。

**监控** — 滑动窗口剪枝正确（过期事件被丢弃，窗口计数与快照一致）；计数器按类别分类；`on_alert` 回调被隔离，不会因回调抛错而影响主流程。

---

## 7. 建议的修复顺序

| 优先级 | 条目 | 理由 |
| --- | --- | --- |
| 1 | **H1** | live 模式当前无法自持：挂单撤不掉、成交看不见、8 单后自锁 |
| 2 | **H2** | 唯一能限制单笔亏损的机制在真实路径上不生效 |
| 3 | **H3** | 文档承诺的能力完全不存在，且直接阻断 paper→backtest 工作流 |
| 4 | **M1 / M2 / M3** | 风控口径错误（成本基准、空头敞口、碎屑仓位） |
| 5 | **M4 / M5 / M7** | 陈旧数据与异常处理会让机器人在真实故障中做出错误决策或直接下线 |
| 6 | **M6 / M8** | 运维可观测性失真（退出码、告警风暴） |
| 7 | **L1–L13** | 可观测性、指标口径与配置一致性 |

修复 H1–H3 与 M1–M3 后，`scripts/verify.py` 应当能覆盖这些回归路径；建议为每条 High/Medium 补一条针对性测试（当前 110 条测试**没有一条**能捕获它们）。

---

## 8. 本次审查未覆盖的范围

- **真实交易所行为**：真实 `/book` 响应字段与单位、真实下单/撤单返回结构、真实撮合与手续费模型（本机无出网权限）。
- **多线程/多账户并发**：系统当前为单线程循环设计，未做并发压测。
- **策略有效性**：回测收益不是本次审查的对象，也不构成任何有效性结论。
- **依赖库自身缺陷**：`py-clob-client` / `requests` 内部实现未审查，仅核对了被使用的公开 API 签名。

---

## 9. 修复记录（High + Medium）

本节记录针对第 3–5 节所列 **3 个 High（H1–H3）与 8 个 Medium（M1–M8）** 的修复。每条缺陷至少配一条"修复前失败、修复后通过"的回归测试，全部集中在 `tests/test_regressions.py`（新增 18 条）。**13 个 Low 项（L1–L13）已在 9.6 节修复**；**运行期发现的挂单槽位泄漏缺陷在 9.7 节修复**。

验证方式：`git stash push -- src` 暂时回退源码改动运行新测试 → 18 条中 **16 条失败**（另 2 条为守护栏用例，前后均通过）→ `git stash pop` 恢复后 **18/18 通过**；全量套件 **128 passed**（110 原有 + 18 新增）。

| 条目 | 处置 | 主要改动位置 | 回归测试 |
| --- | --- | --- | --- |
| **H1** | LiveBroker 建立 `_exchange_ids` / `_order_meta` 登记表，以交易所返回的 `orderID` 为唯一关联主键；撤单先经 `_exchange_id_for()` 解析（内部映射 → `clientOrderID` 匹配 → `orderID` 直接匹配），解析不到返回 `False` 而非假成功；`get_state` 用交易所 ID 匹配并从 `associate_trades` 构造 `Fill`；CLOB 客户端 `cancel_order` 遇到非空 `not_canceled` 抛 `OrderNotFoundError` | `execution/live.py`、`clients/clob.py` | 3 条 |
| **H2** | `_build_order` 对 `CLOSE` 先定方向与数量，价格改由静态方法 `_close_price(book, side, fallback)` 取**可成交侧**：平多用 `best_bid`、平空用 `best_ask`，无盘口才回退信号价 | `execution/engine.py` | 2 条 |
| **H3** | `TradingApp.__init__` 在 `settings.market_data.record` 为真且未注入 recorder 时构造 `MarketDataRecorder(settings.market_data.db_path)`（新增静态方法 `_build_recorder`，失败仅记 ERROR 不阻塞交易），`setup_collector` 原有接线即生效 | `app.py` | 1 条 |
| **M1** | `apply_fill` 的 BUY 分支补 `position.size > 0 → avg_price = price`，与 SELL 侧对称（修正仓位翻转后的成本基准） | `risk/manager.py` | 1 条 |
| **M2** | 新增 `gross_market_value`（绝对值口径）；`total_exposure` 改用毛敞口/权益；`evaluate()` 的 `projected_exposure_value`：减仓单按 `gross - size*price`（下限 0），其余按 `gross + size*price` | `risk/manager.py` | 2 条 |
| **M3** | `check_size` 对 `order.reduce_only` 豁免 `min_order_size`（`max_order_size` 仍生效）；`_build_order` 对 CLOSE 订单置 `reduce_only=True` | `risk/guards.py`、`execution/engine.py` | 2 条 |
| **M4** | `step()` 先筛出通过 `require_fresh` 的 `fresh` 字典，策略循环、止损 `marks`、止损下单全部只用 fresh 行情；`_mark_positions(fresh)` 不再被陈旧中间价覆写 | `app.py` | 1 条 |
| **M5** | `run()` 对 `poll_once()` 与 `step()` 均捕获 `Exception` → `monitor.record_error("market_data"/"trading_loop")` 后继续下一轮；`cli.main()` 增加兜底 `except Exception` → 打印 `error: ...`、退出码 1（不再抛 traceback） | `app.py`、`cli.py` | 1 条 |
| **M6** | `cmd_doctor` 改为 `return 0 if report["ok"] else 1`；`doctor()` 新增 `skipped` 标记，`--offline` 只把 `clob-api` 记为 `{"ok": true, "skipped": true}`，不改变其余检查的退出语义 | `cli.py`、`app.py` | 1 条 |
| **M7** | `Settings.load()` 对任何来源（显式 path / `PMBOT_CONFIG` / 默认路径）文件缺失一律抛 `ConfigError`；新增 `config_path` 字段（`init=False`），`_merge_env` 的 `top_fields` 排除 `init=False` 字段；doctor 的 config 明细加入 `source=` | `config.py` | 2 条 |
| **M8** | `record_error` 改为**阈值跨越才告警**（新增 `_alerted` 边沿检测，窗口回落或 `record_success()` 即重新武装），被抑制次数记入 `suppressed_alerts`；`_alerts` 列表上限 `max_alerts=200`；`snapshot()` 增加 `suppressed_alerts` | `monitoring.py` | 2 条 |

### 9.1 补充修复：实盘 paper 运行暴露的三处指标/报错口径问题

这三处不在原报告的 H1–H3 / M1–M8 清单内，是在本机用真实行情跑 `pmbot paper` 并回放录制数据时暴露的，属于同一"接线层"主题的延伸。

| 条目 | 现象 | 处置 | 位置 | 回归测试 |
| --- | --- | --- | --- | --- |
| **R1** | `metrics.start_equity` 取 `equity_curve[0]`，而曲线首点是在首轮成交并 mark-to-mid **之后**才追加的 → 若首本即成交，报告把"已含入场价差的权益"当作初始本金，首笔买入的买卖价差损失完全不计入收益（实测 `start_equity=998.54655` 而配置本金为 1000） | 回测开始时以 `self.start_equity` 预置曲线首点，使 `start_equity` 恒等于配置本金，入场价差计入首笔 pnl | `simulation/backtest.py` | 1 条 |
| **R2** | `signals_actionable` 被计算为 `sum(1 for o in orders if o.ok)`，即**成功成交数**；与同一份输出里的 `orders`（execute 调用数）语义冲突，全部被拦时显示 0 | 改为在循环内真正统计 `signal.is_actionable` 的次数，并新增独立字段 `orders_executed` 表示成功成交数，`summary()` 一并输出 | `simulation/backtest.py` | 1 条 |
| **R3** | 单市场额度用满后信号被算子定成 0 手，随后被 `check_size` 以 `min_order_size size 0.00 below 5.0` 拒绝——报错指向错误的规则，`orders_blocked` 看起来虚高（实测 10 轮中 9 条此日志） | `_build_order` 在量化后若 `size <= 0` 就提前抛出真实原因：`max_position_per_market`（附"无可用 headroom"说明）／`no_size`；**顺带**修掉 CLOSE 在无持仓时会提交 0 手订单的漏洞（规则名 `nothing_to_close`） | `execution/engine.py` | 2 条 |

新增 4 条回归测试（`tests/test_regressions.py` 末尾"Reporting regressions found while running a real paper session"分组），`git stash push -- src` 验证**修复前 4 条全部失败**，修复后全绿。

关于 R3 的一处更正：该数值本身并不虚高——每一条被拒信号都是真实的拒绝。问题在于**归因错误**，把"额度已满"说成"手数不足最小单量"。

| 条目 | 现象 | 处置 | 位置 | 回归测试 |
| --- | --- | --- | --- | --- |
| **R4** | `doctor` 用 `except ImportError` 把**任何**导入失败都报成 `py-clob-client: not installed`。实测触发场景：`python -m venv .venv` 用 conda 3.11 覆盖了原本 3.12 的 venv 配置，而 site-packages 仍是 `*.cp312-*.pyd`，于是 `import py_clob_client` 抛 `ImportError: cannot import name 'ArgsKwargs' from 'pydantic_core._pydantic_core'`，而 pip 同时报告"已满足"——操作者会被告知去装一个其实已装好的包 | 区分三种情况：`ModuleNotFoundError` 且 `name` 为 `py_clob_client` → 「not installed」；`ModuleNotFoundError` 指向其它模块 → 「installed but dependency '<name>' is missing」；其余 `ImportError` → 「installed but not importable (<原始错误>)」。三种都保留 `ok: false` 与退出码语义 | `app.py` | 3 条（修复前 2 条失败，第 3 条为守护栏） |

### 9.2 补充修复：CLI 全局选项必须写在子命令之前

同样是在本机实跑 `pmbot paper` 时踩到的易用性缺陷，属于"接线层"主题。

| 条目 | 现象 | 处置 | 位置 | 回归测试 |
| --- | --- | --- | --- | --- |
| **R5** | `--config` / `--mode` / `--bankroll` 只定义在顶层解析器上，写在子命令之后（`pmbot paper --config config.local.yaml`）会被 argparse 判为 `unrecognized arguments` 并以退出码 2 直接失败——而 `pmbot --config ... paper` 是可以用的。操作者第一次跑必然踩到，报错里没有任何提示 | 把这三个选项抽成 `_global_options()` 解析器，同时挂到顶层和**每一个**子命令上（`parents=[...]`）；默认值改为 `argparse.SUPPRESS`，使子解析器不会用默认值覆盖写在子命令前的取值，未给出时该属性干脆不存在（`_settings` / `_bankroll` 改用 `getattr`）| `cli.py` | 10 条（修复前 8 条失败） |
| **R6** | `no tokens to trade: set token_ids or market_ids in the configuration` 不显示加载的是哪个文件。仓库模板 `config/config.yaml` 故意留空 `token_ids`，于是症状被读成"少配了一个设置"而不是"加载了错文件"，操作者会去改自己根本没在用的那个文件（实测：第一次 `pmbot paper` 就撞上这个） | 报错追加配置来源：`_config_source()` 返回 `loaded from <路径>`（`Settings.config_path`），无文件时返回 `settings were built in memory` | `app.py` | 2 条（修复前 2 条失败） |

新增 12 条回归测试（`tests/test_regressions.py` 末尾两组：CLI 全局选项位置 + 配置来源报错），`git stash push -- src` 验证**修复前 8 条 + 2 条失败**，修复后全绿。

实测确认修复后 `pmbot paper --config config\config.local.yaml --iterations 2 --duration 30` 退出码 0、输出 `"mode": "paper"`、`"last_error": ""`，与 `pmbot --config ... paper` 等价。

### 9.3 补充修复：市场结束后的空盘口被静默吞掉，循环像卡死一样空转

本机用真实行情跑 `pmbot paper` 时出现的第三类"接线层"缺陷：用 `py-spy dump --pid <pid> --locals` 抓到的栈是 `SSLSocket.read → HTTPResponse._read_status → PolymarketCLOBClient.get_books → MarketDataCollector.poll_once → TradingApp.run`，进程 CPU 仅 4.3 s、`iterations` 已到 1563 —— **不是死锁，是静默空转**。

根因：`config/config.local.yaml` 里的两个 token 对应的市场已经结束。`GET /book?token_id=…` 返回 `404 {"error":"No orderbook exists for the requested token id"}`，`POST /books` 返回 `200 []`。交易所把"市场没了"表达成**一次成功的空列表**，`poll_once()` 不抛异常、不记错误，于是循环每隔 2 s 轮询一次，永远空转：日志停在启动那一行，磁盘上也没有任何新快照——**看起来完全像卡死**。

| 条目 | 现象 | 处置 | 位置 | 回归测试 |
| --- | --- | --- | --- | --- |
| **R7** | 空盘口既不报错也不记录：`poll_once()` 返回空字典属于正常路径，`run()` 直接进入 `step()`，step 因无新数据而什么都不做——日志零输出、快照零写入、进程静默空转 | 新增 `_check_market_data()`：全空时 warning + `monitor.record_error("market_data", …)` 并累计 `empty_polls`；连续 `EMPTY_POLL_LIMIT`（5）次全空即抛 `PMBotError`，文案为 `no order book for any of the configured token(s) after 5 consecutive polls - the market has probably ended; refresh the token ids in the configuration (loaded from …)`。部分缺失时每个 token **只警告一次**（`_warned_missing_books`），不刷屏 | `app.py` | 4 条（修复前 3 条失败） |
| **R8** | 循环内没有任何进度输出：心跳缺失，长跑与卡死无法区分 | 新增 `_log_heartbeat()`，按**墙钟**每 `HEARTBEAT_INTERVAL_S`（60 s）打印一次 iteration / books / orders / positions / equity / uptime；用墙钟而非迭代次数，避免 `poll_interval_s` 调大时心跳跟着变稀。另：原先 `poll_once()` 抛 `PMBotError` 时**完全静默**（只写 `_last_error`），现补 `logger.warning("market data poll failed: %s", exc)` | `app.py` | 2 条（修复前 2 条失败） |
| **R9** | 换了 token 之后无从判断新 token 是否真的有盘口，只能反复手写 curl 探针 | 新增 `scripts/find_live_tokens.py`：按 24 h 成交量取候选市场 → 批量 `POST /books` → 只保留**盘口确实存在**且满足 `max_spread` / `min_depth` 的 token → 输出可直接粘贴的 `token_ids` 块。纯逻辑（`extract_tokens` / `scan` / `render_yaml`）与网络解耦，可离线单测 | `scripts/find_live_tokens.py` | 3 条 |

新增 9 条回归测试（`tests/test_regressions.py` 末尾三组），`git stash push -- src/pmbot/app.py` 验证**修复前 5 条失败**，修复后全绿。

配套的本地配置修复（`config/config.local.yaml`，gitignored，不入库）：换成 "Will Avengers: Doomsday be the top grossing movie of 2026?" 的 Yes/No 两条腿（spread ≈ 0.006、深度 ≈ 10 万），实测 `pmbot paper --config config\config.local.yaml --iterations 3 --duration 30` → 9.5 s、orders_submitted 3、positions 2、equity 996.99、`last_error` 为空。

### 9.4 补充修复：paper 运行 21 笔全亏的根因

背景：本机用真实行情跑 `pmbot paper`，**21 笔交易 0 胜 21 负**，总收益 −3.93%，最大回撤 4.08%。本节记录用录制的盘口快照（`data/paper.sqlite`，2854 本 / 每 token 1427 条）逐笔回放定位到的根因与对应修复。**这一轮的核心结论不是"策略调参"，而是执行链上的五个机制性缺陷**——它们让每一笔交易都注定亏损，与行情好坏无关。

#### 逐笔证据

先量化被录制行情本身（`tmp_edge.py` 的分析）：

- 两个 token 完全对称：Yes mid `0.5360–0.5535`、No mid `0.4465–0.4640`，**整小时总波动仅 0.0175**；
- **平均价差 0.013127**（≈ 2.5% 价位）；10/20/40/60 个快照后（20/40/80/120 s）的平均绝对 mid 移动仅 **0.000434 / 0.000592 / 0.000801 / 0.000933**——比价差小 15–20 倍；
- 平均 |imbalance| = 0.4555，但反转边际为**负**（h=20 时 −0.00014，命中率 16.4%），动量边际为正但幅度比价差小两个数量级。

也就是说：**这个市场在录制的一小时里，任何策略都赚不到钱**。能做的只有两件事——不交易，或者亏得更少。以下五个根因做的正是后者，加上闸门后者的效果。

#### 根因与修复

| 条目 | 现象 | 处置 | 位置 | 回归测试 |
| --- | --- | --- | --- | --- |
| **P1** | **策略对持仓完全无感**：反向信号被当成新开仓，于是每次"平仓"其实是在触价换手，2 秒后又同向重入。回放中 21/21 笔都由反向信号平掉，且第 `[4]/[5]` 笔平仓后第 `[6]/[7]` 笔立即同向重入 | 策略改为**持仓感知**：同向信号 HOLD（不再重复开仓／重入）、反向信号 CLOSE（平仓而不是翻仓，翻仓会跨两次价差并留下残仓）、并新增止盈（mid 相对入场价移动 ≥ `spread × take_profit_spreads`） | `strategy/strategies.py` | 5 条 |
| **P2** | **止损尺度错配**：止损阈值 = `equity × stop_loss_pct` = 20 USD，而仓位只有 230 USD——要亏 8.6% 才触发。2854 本盘口里**一次都没触发过**，仓位一直在流血 | `stop_loss_pct` 语义改为**相对入场价**（默认 0.03，即入场价的 3%），多空对称；止损距离随仓位大小自动缩放。**注意 sizing 的计划止损距离仍用 `max_price_deviation`**（否则会把仓位放大数倍），两种距离在 `docs/RISK_CONTROLS.md` 第 4 节写明 | `risk/manager.py`、`config.py`、`config.yaml` | 4 条 |
| **P3** | **下单量按"前 3 档深度"算，但限价只能吃到触价档**：500 股的单实际只成交 140.37 股，剩下 390 股被拆成 20 多次小单去平，每次都重新跨价差 | 下单量改按**限价可达档位**计深度：买入只累加 `price <= limit_price` 的 ask 档，卖出只累加 `price >= limit_price` 的 bid 档（`_reachable_depth`） | `execution/engine.py` | 2 条 |
| **P4** | **没有成本闸门**：市场 1 小时波动 0.0175 < 平均价差 0.0131 × N，每次往返都在给价差打工。价差 0.006–0.022，46 s 中位 mid 变动 0.0000 | 入场前要求近期波动足够：新增**成本闸门**（`edge_multiple` / `edge_history`） | `strategy/strategies.py` | 2 条 |
| **P5** | **归因错误**：`size 0.53 below 5.0` 把"仓位上限已用尽"说成"手数不足最小单量"，操作者会去查错的方向 | `size_order_explained()` 返回真正起约束的那一项（`risk_model` / `headroom` / `depth` / `max_order_size` / `cash`），`engine._build_order` 据此报 `insufficient_headroom` / `insufficient_depth` / `insufficient_cash` | `risk/manager.py`、`execution/engine.py` | 2 条 |
| **P6** | **闸门比策略自己的目标还弱**：P4 的闸门只要求近期波动 ≥ 1 个价差，而止盈目标在 3 个价差之外——目标不可达时，仓位只能被止损平掉，每笔必亏；而且历史窗口未满时闸门直接放行，**3 笔亏损入场恰好都发生在回放的最开始**（第 1、2 笔下单） | 闸门要求近期 mid 极差覆盖**止盈目标距离**：`required = spread × max(edge_multiple, take_profit_spreads)`；同时**未测量市场不交易**——`edge_history` 个快照收齐前不产生入场信号（成本闸门在"没有数据"时无法论证市场能覆盖成本） | `strategy/strategies.py` | 3 条 |
| **P7** | **交易统计把部分平仓算成多笔交易**：一笔 500 股的仓位被拆成 4 单平掉，统计器就把 4 个平仓各记一笔"亏损交易"，报告显示 `num_trades=15`（真实只有 3 笔），`avg_loss` 也随之失真 | `_TradeTracker` 在仓位**完全平掉**时才记一笔交易，退出价取成交量加权均价，pnl 取各次平仓之和 | `simulation/backtest.py` | 1 条 |

另修一处安全底线：`check_size()` 对 `reduce_only` 订单**同时豁免** `min_order_size` 与 `max_order_size`（原先只豁免最小值），否则超过 `max_order_size` 的仓位永远平不掉。

#### 修复前后的回放对比

同一份录制数据、同一策略、同一种子（seed=7）：

| 指标 | 修复前 | 修复后（仅 P1–P5） | 修复后（含 P6 闸门） |
| --- | --- | --- | --- |
| final_equity | 960.71 | 974.37 | **1000.00** |
| total_return | −3.93% | −2.56% | **0.00%** |
| max_drawdown | 4.08% | 2.59% | **0.00%** |
| num_trades（修复 P7 后为准） | 21（0 胜） | 3（0 胜） | **0** |
| orders_submitted | 95 | 51 | **0** |
| signals_actionable | 1436 | 332 | 0 |

**最终结果是这个市场上一笔都不做。** 这正是正确的结论：该市场的 mid 在一小时内总共只走了 0.0175，而止盈目标是 3 个价差（0.039），目标在物理上不可达，任何入场都只能以止损收场。机器人现在的行为是"拒绝交易"，而不是"每笔亏一点"。

需要注意：这不是"修好了就能赚钱"。修复的是**机制性缺陷**（策略不知道自己有仓位、止损尺度错配、下单量超过可达流动性、缺成本闸门、报错归因错误）；**能否盈利取决于市场本身有没有边际**，而这一段录制行情没有。

#### 复现方式

```powershell
# 回放录制数据（需要 data/paper.sqlite）
.\.venv\Scripts\python.exe tmp_replay.py        # 打印关键指标
.\.venv\Scripts\python.exe tmp_edge.py          # 行情边际分析（波动 vs 价差）
```

回放脚本属于一次性分析工具，不入库；回归测试 `tests/test_regressions.py` 的 P1–P7 分组即为这五个根因的长期守护。

**测试有效性核验**：本轮新增 **18 条**回归测试（P1–P7，`tests/test_regressions.py` + `tests/test_strategy.py`）。把 `src/pmbot` 切回上一版（`4eb797a`）运行这 18 条，**17 条失败**（唯一通过的是 `test_p1_an_entry_is_allowed_when_the_market_moves`——它是"闸门不能变成永不交易"的守护栏用例，前后都应通过）；切回修复版后 **18/18 通过**，当时全量套件 **174 passed**（9.5 节又新增 10 条，现为 **184 passed**）。

### 9.5 补充修复：feed 故障与"市场安静"混为一谈 + 静默空转 + 告警风暴 + 成交没录下来

背景：9.3 修好了"空盘口静默空转"，9.4 修好了执行链的机制性缺陷。跑通之后做了一次长时 paper 运行并逐条读日志，又暴露出**四个互相纠缠的接线层缺陷**——它们共同的特征是：**机器人不报错、不出声、看起来在正常交易，实际上要么在空转、要么把故障当成了行情、要么把关键证据丢掉了。**

#### 根因与修复

| 条目 | 现象 | 处置 | 位置 | 回归测试 |
| --- | --- | --- | --- | --- |
| **F1** | **feed 故障与"市场安静"被同一个信号表达**：CLOB 的 `timestamp` 是**盘口最后一次变化的时刻**，不是请求时刻。市场没人交易 → 时间戳很旧 → 旧代码把它当"数据坏了"，直接**阻断入场**。于是"今天没人下注"和"接口挂了"这两种完全相反的情况被同一套阈值处理，前者导致机器人无脑拒单，后者（真正该报警的）反而混在行情里 | 拆成两个独立信号：**`poll_failed`**（轮询失败＝feed 故障）与 **`book_age`**（盘口时间戳陈旧＝市场安静）。盘口年龄分三级：**fresh**（≤ `max_staleness_s`，默认 30 s）→ 可 mark、可触发止损；**quiet**（> 软阈值）→ **仅信息性，仍可入场**，但不可触发止损；**broken**（> `max_book_age_s`，默认 3600 s）→ 数据确实坏了，完全不交易。入场数据源改为**上一次成功轮询返回的盘口**（`self._last_received`）——成功轮询即证明 feed 活着，旧时间戳只说明市场没动 | `app.py`、`config.py`、`config.yaml` | F1 3 条 |
| **F2** | **feed 故障本身也不报警**：轮询异常被 catch 后只写 `_last_error`，累计计数从不输出，"接口挂了 3 小时"和"一切正常"在日志里长得一样 | 新增 `_check_feed()`：连续失败达 `max_poll_failures`（默认 5）次即抛 `PMBotError` 中止运行；每次失败记 `monitor.record_error("poll_failed", …)` 并累加 `_poll_failures` / `_poll_failure_streak`，成功一次即清零 streak | `app.py` | F2 2 条 |
| **F3** | **心跳不含"新鲜度"，静默空转换个马甲回归**：心跳只打 `books 2/2`，操作者看不出这 2 本盘口是刚更新还是 10 分钟前的 | 心跳格式改为 `books %d/%d (fresh %d, quiet %d, quiet polls %d), poll failures %d, errors %d, …`；另加 `_log_quiet_market()`，市场安静时每 60 s 一条 **INFO**（不是错误），把"安静"和"坏了"在日志上彻底分开 | `app.py` | F3 2 条 |
| **F4** | **告警只报边沿，累计信息全丢**：同一类错误连续发生时，告警文案只有错误本身，看不出"已经错了几次、持续多久"；而窗口内**被抑制**的错误完全不留痕，于是出现"2400+ 次错误、日志里一条记录都没有" | `ErrorMonitor` 记录 `first_seen`，告警文案带上累计次数与持续时长（`N 'kind' error(s) in total over Xs`，context 含 `total_errors` / `kind` / `duration_s`）；窗口持续超阈值时，每 `report_every`（50）次被抑制错误补打一条 `still failing: …` WARNING；新增 `kind_stats()`（每类总数 + 首见时间 + 持续时长） | `monitoring.py` | F4 2 条 |
| **F5** | **纸面成交根本没进数据库**：`MarketDataRecorder` 只录快照，`fills` 表一直是空的，回放无法复盘"到底成交了什么、什么价" | `ExecutionEngine` 新增 keyword-only `on_fill` 回调，`execute()` 收集到成交后逐笔 `_publish_fill()`（**异常隔离**，回调炸了不影响交易）；`TradingApp` 传入 `on_fill=self._record_fill`，把成交写进 `data/paper.sqlite` 的 `fills` 表 | `execution/engine.py`、`app.py`、`marketdata/recorder.py` | F5 1 条 |

#### 顺带修掉的一个性能问题

接上 `record_fill` 之后，每笔成交都要提交一次事务，于是测出录制器的真实开销：**默认 `PRAGMA synchronous=FULL` 下每次提交约 190 ms**——比轮询间隔（2 s）的 1/10 还大，录制功能本身就是最大的性能瓶颈。改用 WAL + `synchronous=NORMAL` 后降到 **约 0.13 ms/次**（约 1500 倍）。

代价要说清楚：**断电可能丢失最后几笔事务**。WAL 下数据库本身不会损坏，只是丢尾部数据。对"复盘用"的录制器这个取舍是合适的，但如果将来把录制器用在审计留痕上，必须改回 `FULL`。

#### 关键设计取舍

- **为什么"市场安静"仍然允许入场**：安静只说明最近没人改价，不代表数据是坏的。而"允许入场但不允许触发止损"看起来别扭，其实恰好是安全的那一侧——止损**必须**基于新鲜价格，否则会在一个已经过时很久的价位上把仓位砍掉。
- **为什么入场用上一次成功轮询的盘口**：一次成功轮询已经证明 feed 活着；此后时间戳不更新只说明市场没动。没有理由因为"没动"就拒绝交易。
- **为什么 `step()` 保持无参签名**：M5 的既有回归测试 monkeypatch 了零参 `step()`，改成传参会破坏既有契约。改用实例字段 `self._last_received` 传递数据。
- **为什么新增 `max_book_age_s` 而不是收紧 `max_staleness_s`**：硬限放宽到 3600 s（修复前 15 s 即阻断），既落地了"安静不阻断"，又为"市场早已结束 / 盘口冻结"留了安全网。

#### 测试有效性核验

本轮新增 **10 条**回归测试（F1–F5，`tests/test_regressions.py`）。把 `src` 与 `config` 用 `git stash push -- src config` 回退到 `c607b17` 运行这 10 条，**9 条失败**；唯一通过的是 `test_f1_a_quiet_book_does_not_trigger_a_stop_loss`——它是"安静 ≠ 故障"的守护栏用例，语义前后都应通过。`git stash pop` 恢复修复版后全量 **184 passed**。

### 修复后的验证证据

`scripts/verify.py`（退出码 0）：

- 测试套件：**184 passed / 0 failed / 0 errors / 0 skipped**（`tests/test_regressions.py` 73/73 通过，`tests/test_strategy.py` 11/11 通过）；
- 仿真场景（calm / volatile / illiquid / stressed）：四个场景 `exit_code = 0`，指标正常产出。修复前后对比：calm 由 20 笔 / +4.09% / 最大回撤 7.92% 变为 **27 笔 / +1.75% / 最大回撤 1.30%**（Sharpe 0.320 → 0.877）；volatile 由 6 笔 / −6.51% / 最大回撤 32.61% 变为 **9 笔 / −1.56% / 最大回撤 3.72%**；
- 确定性检查：同种子连跑两次输出一致（sha256[:16] = `433ef327e03ee8b1`）；
- 产物：`artifacts/test_report.md`、`artifacts/test_results.json` 已按新测试数重新生成；
- 录制数据回放（`data/paper.sqlite`，2854 本盘口，同一种子）：修复前 final_equity 960.71 / −3.93% / 21 笔全亏，修复后 **1000.00 / 0.00% / 0 笔**——该市场在录制的一小时内 mid 总波动 0.0175 < 止盈目标 0.039，目标不可达，闸门正确地拒绝入场。

### 修复后仍然存在的边界

- **这一轮修的是机制，不是策略的盈利能力**：修复后机器人在被录制的那段行情里选择**不交易**，而不是"找到了 alpha"。换一个真实有边际的市场，这些修复同样生效（持仓感知、止损尺度、可达深度、成本闸门），但能否赚钱仍取决于市场本身。
- **`stop_loss_pct` 的语义变更具有破坏性**：默认值由 `0.02` 改为 `0.03`，且含义由"权益比例"改为"入场价比例"。既有配置文件若显式写死 `stop_loss_pct: 0.02`，行为会与新语义不符（变成"入场价的 2%"），需复核。同时 **sizing 的计划止损距离仍用 `max_price_deviation`**，两种距离的差异已在 `docs/RISK_CONTROLS.md` 第 4 节写明。
- **无出网权限**：修复后的 live 路径仍只能靠桩客户端（`ExchangeDouble` 等）覆盖，**真实交易所响应未经本机验证**。H1 的交易所侧行为（`orderID` 与 `clientOrderID` 的实际形状、`not_canceled` 的确切结构）仍需在有网环境用小额度实盘复核。
- 第 8 节列出的未覆盖范围（真实撮合与手续费模型、真实 `/book` 字段单位、多线程并发）**不在本次修复目标内**，状态不变。
- 13 个 Low 项（L1–L13）在本轮之后已修复，记录见 **9.6 节**。
- **平仓仍会被拆成多单**：限价只能吃到触价档位的流动性，一笔 500 股的仓位需要多次平仓才能清掉（每次都重新跨价差）。这是纸面撮合模型的简化所致，live 侧限价单会挂单等待，实际拆单次数应少于回放。
- **录制器改用 `synchronous=NORMAL`**：写入提速约 1500 倍，但断电可能丢失最后几笔事务（WAL 下数据库不会损坏）。若将来录制器用于审计留痕，需改回 `FULL`。
- **`max_book_age_s` 默认 3600 s 是安全网，不是市场活跃度判据**：市场彻底安静超过一小时后盘口仍会被判为 broken 而停止交易；调低会让"长期无人问津的冷门市场"被误判为坏数据。
- **`quiet` 状态下不触发止损**：如果持仓所在的市场彻底安静，仓位不会被机器人主动平掉，只能等市场重新有价差变化或进程停止。这是"不基于过时价格砍仓"这一原则的直接后果，属有意为之。

### 9.6 修复记录：13 个 Low 项（L1–L13）

本节记录第 5 节所列 **13 个 Low（L1–L13）** 的修复。每条缺陷至少配一条"修复前失败、修复后通过"的回归测试，全部集中在新文件 `tests/test_low_regressions.py`（新增 **30 条**，测试名内含 L 编号，便于逐条定位）。

**验证方式**：`git stash push -- src config` 回退源码与配置 → 运行新测试，30 条中 **多数失败** → `git stash pop` 恢复后 **30/30 通过**；全量套件 **215 passed**（185 原有 + 30 新增）；`scripts/verify.py` 退出码 0。

| 条目 | 处置 | 主要改动位置 | 回归测试 |
| --- | --- | --- | --- |
| **L1** | 零成交不再被报成"部分成交"：按 `result.filled_size` 判定成功，无成交 → `reason="not filled"` / `rule="not_filled"`，部分成交 → `reason="partially filled (x of y)"` / `rule="partially_filled"`。原实现用 `fills[0].size`，多笔成交时会误判 | `execution/engine.py` | 3 条 |
| **L2** | 纸面交易所订单 ID 唯一化：被接受的订单生成 `paper-<n>`，计数器**只在未被拒单时**自增（被拒订单没有交易所 ID，不应消耗 ID） | `execution/paper.py` | 1 条 |
| **L3** | 指标名与口径对齐：`exposure_ratio` 拆为 `time_in_market`（有敞口的步数占比）与 `avg_gross_exposure`（平均毛敞口 / 权益），回测改为统计**有敞口的步数**而非"权益发生变化的步数" | `simulation/metrics.py`、`simulation/backtest.py` | 3 条 |
| **L4** | 反手时的新开仓位不再丢失：卖出超出原仓位的部分以反向开仓语义继续被 `_TradeTracker` 跟踪 | `simulation/backtest.py` | 1 条 |
| **L5** | 密钥掩码不再泄露：`masked()` 只显示**前 4 位**与长度，不显示后缀；长度 < 16 的密钥**完全脱敏**为 `"***"`（13 位密钥曾泄露 61%） | `clients/auth.py` | 2 条 |
| **L6** | 未知策略参数不再被静默吞掉：删除两个策略的 `**_ignored`，`create_strategy()` 用 `inspect.signature` 校验并抛 `ConfigError` | `strategy/strategies.py` | 2 条 |
| **L7** | HTTP 失败计数口径统一：429 / ≥500 / 其它 4xx 三条失败分支**都**自增 `stats["failures"]`；同时在 `status()` 中暴露 `http_requests` / `http_failures`——指标一旦展示就必须是真话 | `http.py`、`app.py` | 5 条 |
| **L8** | CLI 的日志与退避配置真正生效：`main()` 统一按 settings 配置日志（`log_level` / `log_file` / `json_logs`，失败时降级为 INFO + warning），所有命令共用 `_session()` 构造 `ResilientSession` 并传入 backoff / 限速 / 熔断 / UA 参数 | `cli.py` | 2 条 |
| **L9** | 无实现的配置项二选一：`network.data_host` **移除**（全仓库无读取方），`monitoring.heartbeat_interval_s` **保留并实现**（心跳与静默节流实际使用它），并新增 `heartbeat_interval_s > 0` 校验 | `config.py`、`app.py`、`config/config.yaml` | 2 条 |
| **L10** | 状态输出口径修正：`tokens` 取运行时解析出的 token 列表（配置用 `market_ids` 时不再恒为空），`positions` 只统计 `size != 0` 的行（零仓占位行不算持仓） | `app.py` | 2 条 |
| **L11** | `history_window` 强制校验：`Settings.validate()` 要求 `history_window >= 2`，不满足抛 `ConfigError`（而非 `deque` 的 `ValueError`） | `config.py` | 4 条 |
| **L12** | `pmbot book` 的 0 值中间价/价差不再报成 `null`：改用 `is not None` 判定，0 是合法价格 | `cli.py` | 1 条 |
| **L13** | 新鲜度改用**本地接收时间**：快照记录 `received_at_ms`，`age_seconds()` / `require_fresh()` 判定本地接收年龄；交易所 `timestamp` 降级为元数据（"盘口最后变化时刻"），并单独用 `change_age_seconds()` 追踪"本地内容未变化时长"用于"市场安静"判定 | `marketdata/collector.py`、`models.py`、`clients/clob.py` | 3 条 |

#### L13 的关键设计取舍

- **两个时钟永不混用**：新鲜度＝本地接收年龄（"我多久没收到数据了"），市场安静＝本地内容变化年龄（"盘口内容多久没动过了"）。前者回答"数据可不可信"，后者回答"市场有没有在动"，二者判定依据不同，混用就会出现第 5 节描述的耦合故障。
- **交易所时钟偏移只作观测**：偏移量由"观察到内容变化"时的样本估计（`exchange_ts - now_ms`，取最大样本以抑制抖动），偏移绝对值超过 **6 小时**视为坏数据直接拒绝；偏移本身**不参与**新鲜度判定。
- **时间戳单位自动归一**：`< 1e11` 视为秒级并乘 1000，避免秒级 payload 被读成 1970 年。
- **`/book` 的 `timestamp` 语义（最后变化时刻 vs 请求时刻）在本机仍无法联网核实**，因此交易所时间戳只作展示元数据，任何行为都不依赖它的正确性。

#### 修复后的验证证据

`scripts/verify.py`（退出码 0）：

- 测试套件：**215 passed / 0 failed / 0 errors / 0 skipped**（`tests/test_low_regressions.py` 30/30 通过，`tests/test_regressions.py` 73/73 通过）；
- 仿真场景（calm / volatile / illiquid / stressed）：四个场景 `exit_code = 0`，指标正常产出；`time_in_market` / `avg_gross_exposure` 取代了含义错误的 `exposure_ratio`；
- 确定性检查：同种子连跑两次输出一致；
- 产物：`artifacts/test_report.md`、`artifacts/test_results.json` 已按新测试数重新生成。

#### 修复后仍然存在的边界

- **L13 的残余风险**：若本机时钟**大幅超前**交易所，且该市场在采集期间**长期无内容变化**，第一份快照的种子年龄可能被误判为 broken，直到观察到一次内容变化后偏移才被修正。正常运行的机器不存在该条件（时钟偏差通常在秒级）。
- **`network.data_host` 是破坏性移除**：既有配置文件若显式写了 `data_host`，会因"未知键"被 `ConfigError` 拒绝。该键本就无实现，已在 `docs/CONFIGURATION.md` 的 "Removed keys" 中写明迁移方式。
- **`exposure_ratio` → `time_in_market` + `avg_gross_exposure` 是破坏性改名**：任何读取 `artifacts/test_results.json` 中 `metrics.exposure_ratio` 的下游脚本需要同步改名。
- **`masked()` 的新输出格式**（`abcd... (20 chars)`）与旧的 `abcd...wxyz` 不同，日志解析脚本需同步。
- **L6 的报错类型**：通过 `create_strategy()` 构造时抛 `ConfigError`（CLI 可友好提示）；直接实例化策略类时由 Python 原生抛 `TypeError`。
- **无出网权限**：本轮全部改动仍只由桩客户端与单元测试覆盖，**真实交易所的 `/book` 时间戳单位与含义未经联网核实**（L13 已设计为不依赖它，但元数据展示的准确性无法验证）。
- 第 8 节列出的未覆盖范围（真实撮合与手续费模型、多线程并发）**不在本次修复目标内**，状态不变。

---

### 9.7 修复记录：运行期缺陷 —— 部分成交挂单永久占用 `max_open_orders`

本节记录 **2026-12-14 18:02 启动的 paper 运行** 暴露的一个运行期缺陷。它不在第 5 节的静态审查清单里，而是从真实运行日志中发现的，因此单列一节。

#### 现象（来自 `logs/pmbot.log` 的最后一段运行）

| 观测 | 数值 |
| --- | --- |
| 进程 | PID 48244，18:02:53 启动，23:31 仍在运行 |
| 成交 | 仅 **2 笔**（18:50:58）；`fills` 表 10 行，全部集中在 18:50:58–18:51:08 |
| 8 笔半成交 | `20 of 207.58`、`20 of 187.58`、`20 of 167.58`、`20 of 147.58`（两个 token 各 4 笔） |
| 被拒 | `blocked` 8 630 次，**100% 是 `max_open_orders`**；`orders submitted` 停在 10 |
| 止损失效 | `stop-loss not executed (max_open_orders)` 自 **20:01:27** 起持续到 23:31，累计 **3 906 次**——止损被挡了 **3.5 小时** |
| 账户 | equity 1 000.00 → **987.44**，`positions 2`（两个仓位都在，但平不掉） |

#### 根因链

1. 8 笔入场单只成交了 20 股：纸面撮合只吃限价内的档位，**盘口深度不够**，剩余部分挂上去了（`execution/paper.py` 的 `_simulate_fill`）。
2. 部分成交的 ack 状态是 `LIVE` 而不是 `MATCHED`（`paper.py:111`）。
3. `engine.execute()` 只在 `ack.status is MATCHED` 时才 `guards.resolve_open(...)`——**这 8 张单永远留在 `guards._open_orders` 里**。
4. 超时撤单分支要求 `ack.status is LIVE` **且**（`not wait_for_fills` 或已过 deadline）。paper 应用默认 `wait_for_fills=True`，而 `_collect_fills` 的等待循环因为"已经有部分成交"立即退出、deadline 未到——**不撤单**。
5. `PaperBroker` 只在提交那一刻撮合一次，之后不再撮合——**挂单永远不会变成 MATCHED，也不会过期**。
6. `max_open_orders = 8` 被占满 → 此后所有新单（含止损）被 `GuardSet.check_open_orders` 拒绝。

结论：**止损不是被策略或行情挡住的，是被自己的挂单上限挡住的。** 这类故障静默且致命：心跳仍然照常打印，`orders submitted` 还停在 10，唯一的线索是被拒次数在涨。

#### 修复

| # | 处置 | 主要改动位置 |
| --- | --- | --- |
| **R1** | **guard 登记按"订单是否仍在挂单"释放**，不再看 ack 快照：订单进入终态（MATCHED / CANCELED / REJECTED）即释放槽位；仍在挂单则**保留**槽位（否则交易所会持有一笔风控已不知情的订单） | `execution/engine.py` |
| **R2** | **新增挂单清扫器** `engine.sweep_resting_orders()`：挂单超过 `execution.order_timeout_s`（默认 30 s）即撤单并释放槽位；清扫前先读一次交易所状态，交易所已判终态的订单直接释放、不发撤单。应用每轮迭代调用一次 | `execution/engine.py`、`app.py` |
| **R3** | **纸面 venue 用 `wait_for_fills=False`**：纸面撮合是同步的，没有队列可等，剩余部分立刻撤掉，既不阻塞交易循环也不会囤积槽位。实盘仍为 `wait_for_fills=True` | `app.py` |
| **R4** | **reduce-only 订单豁免 `max_open_orders`**：止损属于平仓，一个"不许平仓"的机器人只能抱着亏损仓位不放。与既有的"reduce-only 豁免 size 上下限"同一原则 | `risk/guards.py` |
| **R5** | **可观测性**：心跳新增 `open orders` 字段（`AppStatus.open_orders` 本已存在但从未出现在心跳里——这正是本次故障难以发现的原因） | `app.py` |

#### 回归测试

新增 `tests/test_resting_orders.py`（**13 条**，测试名含 R 编号）：半成交不得永久占用槽位、清扫器按时/超时/晚成交/交易所故障四种路径、reduce-only 豁免、八笔半成交后不再阻塞（复刻本次故障）、纸面应用不留挂单。

**验证**：`scripts/verify.py` 退出码 0，**228 passed / 0 failed / 0 errors / 0 skipped**（215 原有 + 13 新增）；四个仿真场景的指标与修复前**逐项一致**（回测走 `wait_for_fills=False` 路径，行为不变）。

#### 修复后仍然存在的边界

- **清扫依赖 `cancel_on_timeout: true`**：显式关掉它意味着"挂单可以一直留着"，槽位也会一直被占——此时 `max_open_orders` 迟早会打满，属于操作者的显式选择。
- **实盘撤单依赖交易所确认**：撤单未被确认时日志写 `released the stale resting order … (the cancel was not confirmed by the venue)`，槽位仍然释放（否则又是一次静默僵死），但交易所侧可能仍有该挂单。
- **清扫周期是轮询式的**：挂单最多存活 `order_timeout_s + 一次轮询间隔`。
- **本次故障发生在 paper 模式**：实盘路径的同类问题（挂单长期不成交）由 R2 覆盖，但未经真实交易所联调验证（本机无出网权限）。
- **实盘下"零成交"仍会阻塞交易循环**：`wait_for_fills=True` 时，引擎会同步等待最多 `order_timeout_s`（默认 30 s）才放弃一笔完全没成交的订单，这会推迟同循环里的止损检查。该行为是既有设计，本次未改动；纸面模式因 R3 已不再有该阻塞。
- **已运行的 PID 48244 未被本次修复影响**：修复只对新启动的进程生效，旧进程仍持有 8 张挂单，需重启。

---

### 9.8 修复记录：平仓单被 `max_price_deviation` 挡下（只能进、不能出）

本节记录 **2026-12-15 10:10 启动的 paper 运行**（换用活跃 token 后的第一次真实开仓）暴露的缺陷。它与 9.7 节同源：**一个"不许平仓"的护栏，把止损和止盈一起挡在了门外。**

#### 现象（来自 `logs/pmbot.log`）

| 观测 | 数值 |
| --- | --- |
| 启动 | 10:10:47，6 个 token，开局 `equity 1000.00` |
| 开仓 | 10:11:38 `executed: SELL` / `executed: BUY`，`orders submitted 2`，`positions 2` |
| 平仓 | 10:11:52 起 **每一轮迭代都重试平仓，全部被拒** |
| 被拒原因 | `max_price_deviation`：`price 0.010 deviates 71.43% from reference 0.035 (limit 5.00%)`；偏差区间 26 %–71 %，持续上涨 |
| 账户 | `equity 1000.00 → 997.50 → 991.39`，`positions 2`（仓位在，平不掉） |

#### 根因链

1. 平仓单（`Action.CLOSE` → `reduce_only=True`）的价格取**对手价**：`engine._close_price()` 对多头用 bid、对空头用 ask——用中间价会把单挂在价差里，永远不成交（`execution/engine.py:228-232`）。
2. 护栏的参照价却是**中间价**：`engine.execute()` 在 `reference_price is None` 时取 `book.mid`（`execution/engine.py:108-110`）。
3. `GuardSet.check_price_bounds()` 对**所有**订单一律比较 `|price - reference| / reference > max_price_deviation`（`risk/guards.py:126-133`）。
4. 在**便宜的 token** 上，中间价与对手价的**相对**差距天然很大：mid 0.035 / bid 0.010 → 偏差 71 %，远超 5 % 的上限；即便价差只有 0.01，mid 0.035 时偏差也有 14 %。
5. 结论：**止损和止盈在低价 token 上 100 % 被挡**——bot 可以开仓，却没有任何合法路径把仓位平掉。与 9.7 节的 `max_open_orders` 一样，这是一条"只挡平仓"的护栏。

#### 修复

| # | 处置 | 主要改动位置 |
| --- | --- | --- |
| **G1** | **reduce-only 平仓单豁免 `max_price_deviation`**：该带宽的意义是拦截**入场**时的手滑报价，不是把已经持有的仓位锁死。平仓单仍受 `0 < price < 1` 与 tick 检查约束 | `risk/guards.py` |
| **G2** | **碎屑仓位不再每轮重试**：一次部分成交会留下不足最小下单量的残仓（实测 `-0.0063` 股），它在交易所永远平不掉；应用层识别出这种"平不掉"的仓位，只**报一次**，不再每 2 秒刷一条 `nothing_to_close`，也不让 `blocked` 计数被它灌水 | `app.py` |

这与 9.7 节 R4（reduce-only 豁免 `max_open_orders`）是同一条原则：**风控可以有闸门，但闸门不能挡在逃生通道上。**

#### 顺带查清的一件事：paper 进程的"静默死亡"

上一轮记录的三次"启动后无 traceback、无 shutdown 日志地消失"，**不是崩溃**：`pmbot paper` 的 `--duration` 默认值是 **300 秒**（`cli.py:292`），跑满预算后**正常退出**——退出码 0、stdout 打印最终 JSON 状态、且因为没有挂单所以 `shutdown()` 一行日志都不写。第一次运行的 stdout 里就留着证据：`"uptime_s": 303.38`。

已改为显式传 `--duration 86400`，并用一个看门狗脚本负责拉起（连续 3 次在 60 s 内退出则放弃，避免崩溃循环）。相关口径写进了 `docs/OPERATIONS.md` 第 2 节与第 9 节。

#### 回归测试

新增 **7 条**：`tests/test_guards.py` 4 条（reduce-only 豁免偏差带；入场单仍被偏差带拦；reduce-only 仍受价格区间约束；reduce-only 仍受 tick 约束）+ `tests/test_engine.py` 1 条（低价宽价差盘口上的平仓单必须以对手价送达 broker）+ `tests/test_app.py` 2 条（碎屑仓位只报一次且不重试；可平仓位不被误判为碎屑）。

**验证**：`pytest` **235 passed**（228 原有 + 7 新增），`scripts/verify.py` 退出码 0。

#### 修复后的运行验证

带修复重启 paper 会话（2026-12-15 10:16）后：**10:20:34 `stop-loss executed for 409803717413…`** —— 修复前这类单 100% 被拒。账户从 `equity 1000.00` 走到 `1044.71`（`positions 3`，其中 1 个是 G2 记录下来的碎屑）。

#### 修复后仍然存在的边界

- **组合级上限仍然会挡平仓**：`RiskManager.check_limits()`（日内亏损上限、回撤上限、总敞口、每分钟订单数）不区分 reduce-only，一旦触发这些限额，bot 同样平不了仓。**该项已在 9.9 节修复**（G3：组合级上限对 reduce-only 平仓单豁免）。
- **碎屑仓位留在组合里**：G2 只是不再重试，`positions` 里那个不足最小下单量的残仓仍然存在（价值约 0）。要真正清零需要交易所支持"市价全额平仓"或人工干预；本次不做这种记账变更。
- **纸面撮合仍会部分成交**：平仓单在深度不足时只能吃掉一部分（`partially filled (57.06 of 250.00)`），剩余部分重挂；这由 9.7 节的清扫器兜底。
- **本次仍未与真实交易所联调**：本机无出网权限，实盘路径的平仓单只由单元测试覆盖。

---

### 9.9 修复记录：组合级上限挡住止损（`max_total_exposure` 实测拦截）

本节记录 **2026-12-15 10:31 paper 运行**暴露的第三个同类缺陷。9.8 节解决了"单笔价格偏离"这一层，本节解决"组合级上限"这一层：**同一个"不许平仓"的原则，被两套不同的护栏各犯了一次。**

#### 现象（来自 `logs/pmbot.log`）

```
stop-loss not executed (max_total_exposure): total exposure 62.56% exceeds limit 60.00%
```

- 组合总敞口 62.56 % 已超过 `risk.max_total_exposure`（默认 60 %）
- `RiskManager.check_limits()` 在 `evaluate()` 的最前面统一检查五个组合上限（日内亏损、回撤、总敞口、每分钟订单数、每日订单数），**不区分 reduce-only**
- 结果：止损单在到达 broker 之前就被组合级护栏拒掉，bot 继续持有正在亏损的仓位

#### 根因链

1. `check_limits()` 的五个上限语义都是"**不要新增风险**"：亏损、回撤、敞口、订单频率都是对**开仓**方向的约束。
2. 但它们被无差别地施加到**所有**订单上，包括只减仓的平仓单。
3. 于是产生一个自锁：仓位越大 → 敞口越高 → 越接近上限 → 越平不掉 → 敞口降不下来。**护栏越有效，逃生通道越窄。**
4. `check_limits()` 抛 `RiskViolation` → `evaluate()` 直接返回 rejected → `engine.execute()` 记 `blocked` → 止损单从未发出。

#### 修复

| # | 处置 | 主要改动位置 |
| --- | --- | --- |
| **G3** | **组合级上限对 reduce-only 平仓单豁免**：`check_limits(reduce_only=True)` 直接返回；`evaluate()` 内的 `no_equity` / `min_cash_reserve` / `max_position_per_market` / 投影敞口同样跳过 | `risk/manager.py`、`execution/engine.py` |

豁免的边界（有意保留）：

- `size <= 0` 仍然拒绝（`non_positive_size`）——这是坏单，不是风控。
- reduce-only 必须**真的在减仓**：没有反向仓位时拒绝（`nothing_to_close`），否则一条陈旧的平仓信号会被豁免放行。
- "完全停止交易"的语义仍然由 **kill switch** 承担，而不是由组合上限顺带实现。

`reduce_only` 的唯一真源是 `order.reduce_only`，而它由 `engine._build_order()` 根据 `signal.action is Action.CLOSE` 决定——引擎已经判定过的标志，风控层不重新猜测。

#### 回归测试

新增 **15 条**（`tests/test_reduce_only_limits.py`）：

- 五个组合上限各自不拦平仓（总敞口、日内亏损、回撤、每分钟订单数、每日订单数）
- `check_limits(reduce_only=True)` 本身不抛异常
- 覆盖空头（`min_cash_reserve` 不得困住平空）
- 入场单仍被同样的上限拦住（总敞口、日内亏损、回撤、订单频率、现金保留）
- 豁免不放行零数量单、不改写订单计数口径
- 端到端：组合超限时，止损单必须**到达 broker** 且 `reduce_only=True`、方向为 SELL

**验证**：`pytest` **250 passed**（235 原有 + 15 新增），`scripts/verify.py` 退出码 0。

#### 修复后仍然存在的边界

- **碎屑仓位留在组合里**：G2 只是不再重试，残仓仍在 `positions` 里（价值约 0）；要真正清零需要交易所支持市价全额平仓或人工干预。
- **纸面撮合仍会部分成交**：平仓单在深度不足时只能吃掉一部分，剩余部分重挂；由 9.7 节的清扫器兜底。
- **仍未与真实交易所联调**：本机无出网权限，实盘路径的平仓单只由单元测试（桩 broker）覆盖。

---

*报告生成于 commit `861b17f`（tag `v1.0.0`）。审查为只读操作，未修改任何被审查源文件。*
*第 9 节（修复记录）随修复提交一并追加；9.7 节追加于运行期故障修复；9.8 节追加于平仓单被护栏挡下的故障修复；9.9 节追加于组合级上限挡下止损的故障修复。*
