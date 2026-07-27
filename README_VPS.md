# Polymarket 跟单钱包轮换（VPS）

默认 **每 6 小时**重评日/周/月榜，重建跟单集合：

- **全部「优先跟」**都跟
- 若优先跟不足 **5** 个，从「可跟」按 perf 补齐到 5
- 闲置超过 **12 小时**、做市 / 勿盲跟、周非正或月为负 → 不进跟单集
- 安装默认只开 **signal daemon**（含轮换）；**不要**同时开 timer

> 本程序：选谁跟 + 秒级信号 + **实盘跟单**（`dry_run=false`）。  
> 密钥只放服务器 `.env`，见 [README_LIVE.md](./README_LIVE.md)。私钥**不要**推进 GitHub。

## 本地试跑

```bash
cd /path/to/polymarket-wallet-watch
python3 daily_rotate.py --once
cat state/active_wallets.json
```

守护进程（每 6h 重建跟单集 + 秒级扫活跃钱包大额 BUY）：

```bash
python3 daily_rotate.py --daemon
```

## 切换规则（摘要）

| 情况 | 行为 |
|---|---|
| 每轮重评 | 重建：全量优先跟 + 可跟补齐到 `min_follow_slots` |
| 优先跟 ≥ 5 | 只跟全部优先跟（可多于 5） |
| 优先跟 < 5 | 用可跟补到 5（可跟不够则有多少跟多少） |
| 闲置 > 12h / 做市 / 周≤0 / 月<0 | 不进跟单集 |
| **我们仍持有该钱包跟来的仓位** | **强制保留**（`sticky_open`），不平仓不替换 |

需要 `.env` 里配置 `POLY_FUNDER_ADDRESS`，才能检测未平仓并 sticky 保留。

可调：`config.json` 里 `min_follow_slots`（默认 5）、`rotate_interval_hours`（默认 6）、`max_idle_hours`（默认 12）、`scoring`。


## VPS 部署

```bash
sudo ./deploy/install.sh /opt/polymarket-wallet-watch ubuntu
sudo systemctl enable --now polymarket-signal.service
sudo systemctl start polymarket-rotate.service
cat /opt/polymarket-wallet-watch/state/active_wallets.json
```

- **推荐**：`polymarket-signal.service`（daemon：轮换 + 秒级信号/跟单）
- **可选备份**：`polymarket-rotate.timer` 每 6h 跑一次 `--once`（与 daemon 二选一即可）

## 产出

| 路径 | 含义 |
|---|---|
| `state/active_wallets.json` | 当前跟单集合（权威状态） |
| `state/rotation_history.jsonl` | 每次轮换决策 |
| `out/signals.jsonl` | 大额 BUY 信号 |
| `out/fills.jsonl` | 跟单结果 |
| `out/rotate.log` | 日志 |

运维建议：

1. 读 `state/active_wallets.json` 的 `active`  
2. 对照 `out/fills.jsonl` 看 dry_run / 实盘是否正常
