# 实盘跟单（VPS）

默认配置已是 **实盘**：`trading.enabled=true` + `dry_run=false`。  
真下单仍需服务器上的 `.env`（**勿提交 git**）含私钥，且 `POLY_LIVE_CONFIRM=YES`。

## 你要改的两个文件

1. **`config.json`** — 策略 / 风控（仓库内已是实盘开关）  
2. **`.env`** — 私钥与资金地址（从 `.env.example` 复制，**绝对不要 push**）

```bash
cp .env.example .env
# 编辑 .env 填 POLY_PRIVATE_KEY / POLY_FUNDER_ADDRESS / POLY_SIGNATURE_TYPE
# POLY_LIVE_CONFIRM=YES 已在 example 中写好
```

### config.json 实盘（当前默认）

```json
"trading": {
  "enabled": true,
  "dry_run": false,
  "bankroll": 100,
  "bankroll_mode": "equity",
  "size_mode": "bankroll",
  "reserve_pct": 0.10,
  "max_notional_pct": 0.10,
  "wallet_budget_cap": true,
  "per_wallet_max_pct": 0.40,
  "dynamic_sizing": true,
  "copy_sells": true,
  "max_slippage_cents": 3,
  "slippage_mode": "limit_below",
  "undercut_cents": 1,
  "limit_ttl_seconds": 300,
  "cancel_unfilled_limits": true,
  "require_live_confirm": true,
  "spend_state_path": "state/spend_state.json",
  "order_type": "FAK",
  "limit_order_type": "GTC"
}
```

| 字段 | 含义 |
|---|---|
| `dry_run` | **`false`=真下单**；演练可临时改 `true` |
| `size_mode` | **`bankroll`**=按你的资金动态开仓；`leader`=按对方金额×`copy_ratio` |
| `bankroll` | 基准资金（默认 100U）；`equity` 按「持仓+/pUSD现金」动态刷新 |
| `bankroll_mode` | `equity`=持仓`/value`+现金（CLOB∪链上pUSD）；`collateral`=只跟现金；`fixed`=写死 |
| `reserve_pct` | 预留现金（默认 10% → 可部署约 90U） |
| `max_notional_pct` | 单笔 ≈ bankroll × 10%（约 $10） |
| `wallet_budget_cap` | 按跟单钱包拆份额 |
| `per_wallet_max_pct` | 单钱包最多占可部署资金 40% |
| `max_slippage_cents` | 买盘相对对方价容差（默认 **3¢**）：ask ≤ 对方价+容差 → FAK 追单 |
| `slippage_mode` | ask 超容差时：`limit_below`（默认）挂低于对方价的 GTC；`skip`=旧行为直接跳过 |
| `undercut_cents` | `limit_below` 时买入限价 = 对方成交价 − N¢（默认 **1**） |
| `limit_ttl_seconds` | 限价单未成交超过该秒数则撤单（默认 **300**=5 分钟；`0`=永不撤） |
| `cancel_unfilled_limits` | 是否启用超时撤单（默认 **true**） |
| `limit_order_type` | 挂单类型（默认 **GTC**） |
| `check_book` | **`true`**=下单前读盘口；超滑点按 `slippage_mode` 处理 |
| `require_book` | `true` 时盘口拉取失败也跳过；默认 `false`（失败则仍用限价尝试） |
| `signal_min_notional` | 对方单笔门槛（默认 **100**） |
| `max_notional_pct` | 单笔 ≈ bankroll × **5%**（约 $5） |
| `reserve_pct` | 预留 **15%** 现金 |

**100U 动态开仓**：对方成交只当信号；买入金额 = `min(单笔上限, 该钱包剩余份额, 总剩余可部署, 账户 USDC)`，与对方下单金额无关。

### 安全门闩（上线必读）

1. `warm_seen` 失败 → **跳过未预热钱包**；live 模式下直接停交易直到全部 warm 成功  
2. `--signals-once` 会先 warm；warm 失败或缺少 `POLY_LIVE_CONFIRM` 时拒绝 live  
3. 只跑 **一个** `polymarket-signal.service`（安装脚本默认禁用 timer）  
4. 订单响应若带 rejected/error → **不记账、不花额度**

### 延迟（秒级轮询）

- 跟单集合钱包 **并行** 拉 `/trades`，周期默认 2s  
- 端到端常见约 **2–6 秒**  
- 要更猛可设 `"signal_poll_seconds": 1`

## 安装与自检

```bash
cd /path/to/polymarket-wallet-watch
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 选人
python3 daily_rotate.py --once

# 验证 CLOB 鉴权 + 余额来源（需已填 .env）
python3 daily_rotate.py --test-auth
python3 daily_rotate.py --check-balance
# 应看到 on-chain pUSD≈账户现金，bankroll 不再被打成 $0

# 先 dry_run 跑守护进程
# 确认 config: enabled=true, dry_run=true
python3 daily_rotate.py --daemon
# 看 out/signals.jsonl / out/fills.jsonl / out/rotate.log

# 确认无误后改 dry_run=false，并在 .env 加：
# POLY_LIVE_CONFIRM=YES
# 然后重启 daemon → 实盘
```

**启动时会自动 warm 历史成交**；warm 失败的钱包会被跳过，live 模式下会停交易直到全部 warm 成功。

## VPS（推荐常驻 daemon）

```bash
./deploy/install.sh /opt/polymarket-wallet-watch ubuntu
# 在服务器填好 /opt/.../.env 与 config.json
sudo systemctl enable --now polymarket-signal.service
journalctl -u polymarket-signal -f
```

`polymarket-signal.service` = 每日换人 + 持续跟单。  
若只用 timer 选人、不跟单，保持 `trading.enabled=false`。

## 风控提醒

- 默认 `size_mode=bankroll`：按 100U 动态份额开仓，不按对方金额  
- EOA(`signature_type=0`) 需先 approve USDC；网页账户多用 `3`  
- 盘口极薄时 FAK 仍可能失败（记在 fills 的 error）  
- `copy_sells=true`：对方卖该 token 时平掉我们对应仓位  
- 非投资建议，自行承担亏损

产出：

- `state/active_wallets.json` — 当前跟单集合（全优先跟，不足 5 用可跟补）  
- `out/signals.jsonl` — 检测到的对方成交  
- `out/fills.jsonl` — 你的跟单结果（含 dry_run / 实盘响应）
