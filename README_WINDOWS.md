# Windows VPS 部署（实盘）

Linux 的 `systemd` 脚本不适用；Windows 用本目录脚本 + 任务计划程序常驻。

## 1. 准备环境

1. 安装 **Python 3.11+**（勾选 *Add python.exe to PATH*）  
   https://www.python.org/downloads/windows/
2. 确认有 `curl`（Win10/11 自带 `curl.exe`）
3. 用管理员 **PowerShell** 打开

```powershell
# 可选：允许本机脚本
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
```

## 2. 拉取代码并安装

```powershell
cd C:\apps
git clone https://github.com/yinshuaiace-arch/polymarket-wallet-watch.git
cd polymarket-wallet-watch

# 一键：venv + 依赖 + 目录 + 复制 .env
powershell -ExecutionPolicy Bypass -File .\deploy\windows\install.ps1
```

## 3. 填写密钥（必做）

编辑 `C:\apps\polymarket-wallet-watch\.env`：

```env
POLY_PRIVATE_KEY=0x你的私钥
POLY_FUNDER_ADDRESS=0x你的Polymarket资金地址
POLY_SIGNATURE_TYPE=3
POLY_LIVE_CONFIRM=YES
```

- 网页账户签名类型：币安/MetaMask 等浏览器钱包用 **`3`**（deposit wallet）  
- 若下单报 `maker address not allowed / deposit wallet flow`：改 `POLY_SIGNATURE_TYPE=3`，并先在网页下一笔小单激活  
- `config.json` 已是 `dry_run=false`；没有 `POLY_LIVE_CONFIRM=YES` 仍不会真下单
- **不要**把 `.env` 提交到 Git

## 4. 先校验，再常驻

```powershell
cd C:\apps\polymarket-wallet-watch
.\.venv\Scripts\python.exe daily_rotate.py --once
.\.venv\Scripts\python.exe daily_rotate.py --test-auth
```

`--test-auth` 成功后再启动守护进程：

```powershell
# 前台试跑（看日志）
.\deploy\windows\run-daemon.cmd

# 或注册「登录后自动跑」任务（推荐）
powershell -ExecutionPolicy Bypass -File .\deploy\windows\register-task.ps1
```

查看任务：

```powershell
Get-ScheduledTask -TaskName PolymarketWalletWatch
Start-ScheduledTask -TaskName PolymarketWalletWatch
```

停掉：

```powershell
Stop-ScheduledTask -TaskName PolymarketWalletWatch
Unregister-ScheduledTask -TaskName PolymarketWalletWatch -Confirm:$false
```

## 5. 日志与状态

| 路径 | 含义 |
|---|---|
| `out\rotate.log` | 主日志 |
| `state\active_wallets.json` | 当前跟单钱包 |
| `out\signals.jsonl` | 对方成交信号 |
| `out\fills.jsonl` | 你的跟单结果 |

## 6. 注意

- 只跑 **一个** daemon（`daily_rotate.py --daemon`），不要再开第二个
- 机器需能访问 `data-api.polymarket.com` / `clob.polymarket.com`
- 防火墙放行出站 HTTPS（443）即可
- 若 `--test-auth` 失败：检查私钥、`POLY_FUNDER_ADDRESS`、签名类型是否匹配网页账户
