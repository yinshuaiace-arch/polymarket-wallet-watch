# Polymarket 钱包自动刷新推荐

结合 **日榜 / 周榜 / 月榜** 动态候选（无写死钱包名单），筛方向型、排除明显做市。

## 本地一次性推荐

```bash
python3 watch_wallets.py
python3 watch_wallets.py --loop 300
```

## VPS 跟单集合轮换 + 实盘跟单

- Linux：见 [README_VPS.md](./README_VPS.md) 与 [README_LIVE.md](./README_LIVE.md)  
- **Windows VPS**：见 **[README_WINDOWS.md](./README_WINDOWS.md)**

```bash
python3 daily_rotate.py --once          # 立即重建跟单集合（全优先跟，不足5用可跟补）
cp .env.example .env                    # 填私钥；勿提交 .env
python3 daily_rotate.py --test-auth     # 校验 CLOB 登录
python3 daily_rotate.py --daemon        # 每6h重评 + 秒级实盘跟单（config 已 dry_run=false）
./deploy/install.sh /opt/polymarket-wallet-watch ubuntu
```

**GitHub**：只推代码；`.env` / `state/` / `out/` 已在 `.gitignore`。服务器上单独建 `.env` 并设 `POLY_LIVE_CONFIRM=YES`。

当前跟单集合：`state/active_wallets.json`；成交结果：`out/fills.jsonl`。

默认：跟全部「优先跟」；不足 `min_follow_slots=5` 时从「可跟」补齐。`rotate_interval_hours=6`，`max_idle_hours=12`。

## 建议字段含义

| copy | 含义 |
|---|---|
| 优先跟 | 近期活跃 + 偏方向 |
| 可跟 | 可复制，风格略杂或信号稍弱 |
| 观察 | 活跃但偏短周期加密等，慎跟 |
| 休眠 | 月榜上但仍长时间无成交 |
| 勿盲跟 | 做市/高频特征 |

跟单仍建议：只跟大额 BUY，滑点过大放弃。
