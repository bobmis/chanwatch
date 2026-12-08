# chanwatch

监听 Telegram 公开频道的新消息，实时归档，并可选地：

- 通过 **WxPusher** 或 **Server酱** 推送到微信；
- 对频道里的交易信号做**实时纸面跟单**（正向 + 反向）；
- 用历史消息做**回放统计**，生成胜率、盈亏比、最大回撤、技术面参数报告。

> 本项目只做消息读取、归档和模拟，**不会下真实订单，也不构成投资建议**。
> 请遵守 Telegram ToS、频道版权和当地法律法规，不要用主账号做高风险自动化。

---

## 功能

| 功能 | 说明 |
| --- | --- |
| 实时监听 | Telethon user 会话，`NewMessage` 事件，通常 1–3 秒收到 |
| 断线补漏 | 每 `poll_interval_sec` 秒按 `last_pushed_id` 拉历史，重启后自动补 |
| 去重 | 按「频道 + 消息 ID」去重，实时与补漏可安全重叠 |
| 本地归档 | `data/messages/messages-YYYY-MM-DD.jsonl`，一行一条 JSON |
| 微信推送 | WxPusher（推荐）或 Server酱，失败重试、永久错误自动停用 |
| 实时模拟 | 固定保证金、正向/反向两本账本，币安 1m K 线，JSONL + 定期 Markdown 报告 |
| 历史回放 | 读取频道 JSONL 样本，批量模拟并输出统计报告 |
| 历史导出 | `sim/fetch_history.py` 把频道最近 N 条消息导出为回放样本 |

---

## 环境要求

- Python **3.11+**（代码使用 `asyncio.TaskGroup`，3.10 不支持）
- 一个可正常登录的 Telegram **user 账号**（Bot 读不到普通频道消息）
- 能访问 Telegram 的网络/代理
- 实时模拟/历史回放需要能访问币安 USDT-M 公共行情（不需要币安 API Key）
- 可选：WxPusher 或 Server酱账号

> 本项目**不依赖** gotd/td 或其他 Go 组件；只要 Python 环境和网络即可。

---

## 快速开始

```bash
git clone https://github.com/<your-name>/chanwatch.git
cd chanwatch

python -m pip install -r requirements.txt

# Windows
copy config.example.json config.json
# macOS / Linux
cp config.example.json config.json
```

然后编辑 `config.json`，至少填写：

1. `api_id` / `api_hash`：去 <https://my.telegram.org> 申请（见下文）；
2. `phone`：国际格式手机号，例如 `+8613800000000`；
3. `channels`：要监听的频道用户名，例如 `example_channel_1`；
4. `proxy`：你的代理地址；没有代理就留空。

首次登录：

```bash
python main.py check
python main.py login
```

登录成功后，会话保存在 `data/chanwatch.session`。之后启动：

```bash
# 只监听 + 实时模拟，不推微信
python main.py run --dry-run

# 监听 + 推送 + 实时模拟
python main.py run

# 只监听/推送，不做模拟
python main.py run --no-sim
```

---

## 示例配置（全部是假数据）

`config.example.json` 里是可以直接复制的模板。下面再给一份完整示例，**所有值都是占位符，必须换成你自己的**：

```json
{
  "api_id": 123456,
  "api_hash": "0123456789abcdef0123456789abcdef",
  "phone": "+8613800000000",
  "password": "",
  "proxy": "socks5://127.0.0.1:7897",
  "channels": [
    "example_channel_1",
    "example_channel_2"
  ],
  "poll_interval_sec": 45,
  "initial_backfill": 0,
  "push_edits": false,
  "push_deletes": false,
  "data_dir": "data",
  "wxpusher": {
    "enabled": false,
    "app_token": "AT_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
    "uids": [
      "UID_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
    ],
    "topic_ids": []
  },
  "serverchan": {
    "enabled": false,
    "send_key": "SCT_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
  },
  "simulation": {
    "enabled": true,
    "margin": 100,
    "leverage": 10,
    "max_leverage": 10,
    "modes": ["follow", "fade"],
    "poll_interval_sec": 60,
    "report_every_hours": 24,
    "fill_window_hours": 24,
    "max_hold_hours": 168,
    "fee": 0.0005,
    "slippage": 0.0002,
    "http_proxy": ""
  }
}
```

字段说明：

| 字段 | 示例 | 说明 |
| --- | --- | --- |
| `api_id` | `123456` | my.telegram.org 申请的数字 ID，不是手机号 |
| `api_hash` | `0123...` | 32 位十六进制字符串 |
| `phone` | `+8613800000000` | 国际格式；也可以留空，`login` 时输入 |
| `password` | `""` | 2FA 密码；没有就留空 |
| `proxy` | `socks5://127.0.0.1:7897` | Clash 混合端口；没有代理留空 |
| `channels` | `["example_channel_1"]` | 频道用户名，可写 `name`、`@name` 或完整链接 |
| `poll_interval_sec` | `45` | 补漏间隔，不建议小于 10 秒 |
| `initial_backfill` | `0` | 首次运行补发最近 N 条；0 = 只建立基线 |
| `push_edits` / `push_deletes` | `false` | 是否推送编辑/删除通知 |
| `data_dir` | `data` | 数据目录，相对 `config.json` |
| `wxpusher.enabled` | `false` | 填好 token/UID 后再改成 `true` |
| `wxpusher.app_token` | `AT_xxx` | WxPusher 应用 token |
| `wxpusher.uids` | `["UID_xxx"]` | 接收消息的微信用户 UID |
| `serverchan.send_key` | `SCT_xxx` | Server酱 SendKey |
| `simulation` | 见上 | 实时模拟参数，`enabled: false` 可关闭 |

也可以用环境变量覆盖敏感字段：

```bash
TG_API_ID=123456
TG_API_HASH=0123456789abcdef0123456789abcdef
TG_PHONE=+8613800000000
TG_PROXY=socks5://127.0.0.1:7897
WXPUSHER_TOKEN=AT_xxx
WXPUSHER_UIDS=UID_xxx
SERVERCHAN_KEY=SCT_xxx
CHANWATCH_DATA_DIR=data
# 关闭实时模拟
CHANWATCH_SIMULATION=0
```

Windows CMD 用 `set NAME=value`，PowerShell 用 `$env:NAME="value"`。

---

## 申请 Telegram api_id / api_hash

1. 打开 <https://my.telegram.org>，输入手机号（国际格式）。
2. 验证码发到 Telegram App 的「Telegram 服务消息」，不是短信。
3. 登录后进入 **API development tools**。
4. 填写任意应用信息：
   - App title：`chanwatch`
   - Short name：`chanwatch`
   - Platform：`Desktop`
   - Description：`channel watcher`
5. 提交后得到 `api_id`（数字）和 `api_hash`（32 位十六进制）。

> `api_id` / `api_hash` 用于标识客户端应用；`phone` + 验证码 + 2FA 才标识你的账号。
> 不要把它们和 `data/chanwatch.session` 一起上传到 GitHub。

---

## 微信推送（可选）

### WxPusher（推荐）

1. 打开 <https://wxpusher.zjiecode.com/>，微信扫码登录。
2. 创建应用，复制 `appToken`（`AT_` 开头）。
3. 微信扫描应用详情页的订阅二维码，关注应用。
4. 在用户管理里复制 `UID`（`UID_` 开头）。
5. 填入 `config.json` 的 `wxpusher` 段，把 `enabled` 改为 `true`。

测试：

```bash
python main.py test-push
```

### Server酱（可选）

<https://sct.ftqq.com/> 微信扫码登录，复制 `SendKey`，填入 `serverchan` 段。
免费版每天只有 5 条额度，不适合逐条实时推送，建议只做测试或每日摘要。

---

## 实时模拟（纸面跟单）

`python main.py run` 默认开启实时模拟：

- 频道出现完整入场信号后，按固定 `margin`（默认 100U）和 `leverage`（默认 10x，最高 `max_leverage`）建立**正向跟单**和**反向跟单**两本账本；
- 行情用币安 USDT-M 永续 1 分钟 K 线，每 `poll_interval_sec` 秒更新；
- 市价单按信号后第一根 1m K 线开盘价成交；
- 限价单进入区间后按区间边界保守成交，`fill_window_hours` 内未触及则未成交；
- 3 个 TP 按 30/30/40，2 个按 50/50，4 个均分；触及 TP1 后止损移到保本；
- 手续费、滑点、同 K 线止损优先、超时平仓均可配置；
- **不会下任何真实订单**。

输出：

| 文件 | 说明 |
| --- | --- |
| `data/live/signals.jsonl` | 进入模拟的完整信号 |
| `data/live/trades.jsonl` | 全部模拟单快照（含持仓中/已平仓/未成交/跳过） |
| `data/live/events.jsonl` | 成交、平仓、未成交、跳过事件流 |
| `data/live/market.db` | 币安 1m K 线缓存 |
| `reports/live-*.md` | 定期报告；默认每 24 小时和正常退出时生成 |
| `reports/live-latest.md` | 最新报告（每次覆盖） |

`simulation` 常用调整：

```json
"simulation": {
  "enabled": true,
  "margin": 100,
  "leverage": 10,
  "max_leverage": 10,
  "modes": ["follow"],
  "report_every_hours": 24
}
```

- `modes` 只留 `["follow"]` 或 `["fade"]` 可以只看一个方向。
- `http_proxy` 留空时，程序会把 `proxy` 的 socks5 地址自动转成 HTTP 代理给币安行情。
- 币安不可达或代理断开时只写日志，不影响 Telegram 监听和微信推送。

---

## 历史回放

### 1. 导出频道历史样本

先完成 `python main.py login`，然后：

```bash
python -m sim.fetch_history --limit 2000
```

默认导出 `config.json` 里 `channels[0]` 的最近 2000 条消息到：

```text
data/samples/<channel>.jsonl
```

也可以指定频道和输出文件：

```bash
python -m sim.fetch_history --channel example_channel_1 --limit 5000 --out data/samples/my.jsonl
```

> 仓库不附带真实频道样本（涉及频道版权和隐私）。请用你自己的频道或用本工具导出。

### 2. 运行回放

```bash
python sim_replay.py --samples data/samples/my.jsonl --fill-window-hours 72 --max-leverage 10
```

常用参数：

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--samples` | `data/samples/sample.jsonl` | 输入 JSONL |
| `--channel` | `channel` | 报告里显示的频道名 |
| `--limit` | `0` | 只回放最近 N 条 |
| `--margin` | `100` | 每单保证金 U |
| `--default-leverage` | `10` | 信号没写杠杆时使用 |
| `--max-leverage` | `0` | 杠杆上限；0 = 完全按信号 |
| `--fee` | `0.0005` | 单边手续费率 |
| `--slippage` | `0.0002` | 单边滑点率 |
| `--fill-window-hours` | `24` | 限价成交窗口 |
| `--max-hold-hours` | `168` | 最长持仓 |
| `--modes` | `follow,fade` | 正向、反向或两者 |
| `--symbols` | 空 | 只回放指定币种，如 `BTC,ETH` |

输出：

- `reports/sim-*.md`：总览、技术面参数、分币种、按月表现、成交明细、未成交列表、结论
- `data/sim/trades.jsonl`：每笔模拟单明细
- `data/sim/parsed_signals.jsonl`：解析后的信号

---

## 目录结构

```text
chanwatch/
├── main.py                 # CLI: check / login / test-push / run
├── config.py               # 配置加载、环境变量、代理、校验
├── tgwatch.py              # Telethon 登录、频道监听、补漏、归档
├── notify.py               # WxPusher / Server酱、重试队列
├── textfmt.py              # 消息 → 微信文案
├── store.py                # state.json + JSONL 归档
├── sim_replay.py           # 历史回放 CLI
├── sim/
│   ├── parser.py           # 频道信号解析
│   ├── market.py           # 币安行情 + SQLite 缓存
│   ├── engine.py           # 正向/反向模拟引擎
│   ├── report.py           # 统计与 Markdown 报告
│   ├── live.py             # 实时纸面跟单
│   └── fetch_history.py    # 导出频道历史
├── test_offline.py         # 配置/推送/存储离线测试
├── test_sim.py             # 解析器/引擎/实时模拟离线测试
├── requirements.txt
├── config.example.json
├── config.minimal.example.json
├── run.bat
└── data/                   # 运行时生成，已 gitignore
```

---

## 常用命令

```bash
python main.py check                 # 配置 + 代理 + 会话 + 频道检查
python main.py login                 # 首次登录并加入频道
python main.py test-push             # 发一条微信测试消息
python main.py run --dry-run         # 监听 + 模拟，不推送
python main.py run                   # 监听 + 推送 + 模拟
python main.py run --no-sim          # 只监听/推送
python -m sim.fetch_history          # 导出历史样本
python sim_replay.py --samples ...   # 回放
python -m unittest test_offline.py test_sim.py   # 离线测试
```

---

## 安全与隐私

**绝对不要提交到 GitHub：**

- `config.json`：含 `api_hash`、WxPusher token、UID 等；
- `data/chanwatch.session`：等同于你的 Telegram 账号登录凭证；
- `data/messages/`、`data/samples/`：频道原始消息，涉及版权/ToS；
- `data/live/`、`data/sim/`、`reports/`：你的模拟交易和统计结果；
- 日志文件。

仓库里的 `.gitignore` 已默认排除：

```text
data/
config.json
reports/
.venv/
venv/
__pycache__/
*.pyc
.env
```

上传前建议检查：

```bash
git status --short
git ls-files | grep -Ei 'config\.json|session|^data/|^reports/'
```

如果没有输出，说明敏感文件没有进入仓库。

> 如果误传了 session：立即在 Telegram「设置 → 设备」终止该会话，并重新登录。
> 如果误传了 token：在对应平台重置 token。

---

## 常见问题

**1. `check` 连不上 Telegram**

- 确认代理已开启，`config.json` 的 `proxy` 正确；
- 测试：`curl -x socks5h://127.0.0.1:7897 https://t.me`；
- 报 `Missing dependencies for proxy support` 时安装：
  `python -m pip install "python-socks[asyncio]"`。

**2. 登录收不到验证码**

- 验证码在 Telegram App 的「Telegram 服务消息」，不是短信；
- 手机号必须国际格式，如 `+8613800000000`；
- 频繁请求会触发 `FLOOD_WAIT`，程序会自动等待。

**3. `ChannelPrivateError` / `UsernameNotOccupiedError`**

- 用户名拼写错误，或频道已私有/需要邀请；
- 先用浏览器确认 `https://t.me/<channel>` 能打开。

**4. 微信收不到消息**

- 先跑 `python main.py test-push`；
- WxPusher：确认 appToken 正确、微信已关注应用、UID 属于该应用；
- Server酱免费额度每天 5 条，超限会失败。

**5. `database is locked`**

- 同一份 session 只能被一个进程使用；关闭重复的 chanwatch 进程。

**6. 电脑休眠/断网会丢消息吗？**

不会。重启后按 `last_pushed_id` 自动补拉；除非消息已在服务器端删除。

**7. 实时模拟没有成交/没有报告**

- 确认 `simulation.enabled` 为 `true`；
- 确认能访问 `fapi.binance.com`；
- 报告默认 24 小时或正常退出时生成，按 `Ctrl+C` 可立即生成最终报告。

**8. Telegram 账号有风险吗？**

工具只读取公开频道，请求频率较低，但仍建议使用小号；不要用主号做高频自动化。

---

## 已知限制

- 只解析**文本信号**；图片、VIP 群、人工管理消息（减仓/移动止损/出局）暂未纳入模拟；
- 只模拟币安 USDT-M 永续有合约的币种；股票、黄金、外汇等会标记跳过；
- 限价按区间边界保守成交，未计入盘口深度、资金费率和真实滑点；
- 历史回放的统计显著性依赖样本量，不能直接把回测收益当成未来收益；
- 反向跟单按同一成交价镜像计算，不代表实盘能成交在同一价格。

---

## 免责声明

本项目仅用于学习、研究和消息归档，不构成任何投资建议。频道内容由频道运营者负责；交易有风险，决策请自行判断。使用本工具产生的任何后果由使用者自行承担。

---

## License

本项目使用 [MIT License](LICENSE)。你可以自由使用、修改、分发和商用，但需保留版权声明；软件按“现状”提供，不附带任何担保。
