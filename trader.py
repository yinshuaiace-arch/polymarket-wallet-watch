"""Polymarket CLOB live trader (py-clob-client-v2).

Supports small-bankroll dynamic sizing with persisted daily/wallet spend so
restarts cannot reset the same-day budget.
"""

from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("trader")


@dataclass
class TradeResult:
    ok: bool
    dry_run: bool
    notional: float
    token_id: str
    price_cap: float
    response: Any = None
    error: str = ""
    wallet_budget: float = 0.0
    wallet_remaining: float = 0.0
    order_id: str = ""
    resting: bool = False


@dataclass
class WalletAllocation:
    wallet: str
    name: str
    copy: str
    weight: float
    budget: float
    spent: float = 0.0

    @property
    def remaining(self) -> float:
        return max(0.0, self.budget - self.spent)


def _utc_now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except Exception:  # noqa: BLE001
        return None


def _utc_day() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")


def _parse_fill_day(ts: str) -> str | None:
    if not ts:
        return None
    # ISO or "YYYY-MM-DD ..."
    try:
        if "T" in ts:
            return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc).strftime(
                "%Y-%m-%d"
            )
        return ts[:10]
    except Exception:  # noqa: BLE001
        return ts[:10] if len(ts) >= 10 else None


# Polygon collateral tokens (CLOB V2)
PUSD_TOKEN = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
USDCE_TOKEN = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
DEFAULT_POLYGON_RPCS = (
    "https://1rpc.io/matic",
    "https://polygon-bor.publicnode.com",
    "https://rpc.ankr.com/polygon",
)


def _funder_address() -> str:
    return (os.getenv("POLY_FUNDER_ADDRESS") or os.getenv("FUNDER") or "").strip()


def _rpc_eth_call(to: str, data: str, rpcs: list[str] | None = None) -> str | None:
    """JSON-RPC eth_call; returns hex result or None."""
    import subprocess
    import urllib.error
    import urllib.request

    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_call",
            "params": [{"to": to, "data": data}, "latest"],
        }
    ).encode()
    for rpc in rpcs or list(DEFAULT_POLYGON_RPCS):
        try:
            req = urllib.request.Request(
                rpc,
                data=payload,
                headers={"content-type": "application/json", "user-agent": "polymarket-wallet-watch/1.0"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode())
            result = body.get("result")
            if isinstance(result, str) and result.startswith("0x"):
                return result
        except Exception:  # noqa: BLE001
            # fallback: curl (Windows VPS usually has curl.exe)
            try:
                out = subprocess.check_output(
                    [
                        "curl",
                        "-sS",
                        "-X",
                        "POST",
                        rpc,
                        "-H",
                        "content-type: application/json",
                        "--max-time",
                        "15",
                        "-d",
                        payload.decode(),
                    ],
                    text=True,
                )
                body = json.loads(out)
                result = body.get("result")
                if isinstance(result, str) and result.startswith("0x"):
                    return result
            except Exception:
                continue
    return None


def _erc20_balance(token: str, holder: str) -> float | None:
    """Read ERC-20 balanceOf (assume 6 decimals for USDC/pUSD)."""
    if not token or not holder or not holder.startswith("0x") or len(holder) < 42:
        return None
    data = "0x70a08231" + holder[2:].lower().rjust(64, "0")
    rpcs = []
    env_rpc = (os.getenv("POLYGON_RPC_URL") or os.getenv("POLYGON_RPC") or "").strip()
    if env_rpc:
        rpcs.append(env_rpc)
    rpcs.extend(DEFAULT_POLYGON_RPCS)
    hex_bal = _rpc_eth_call(token, data, rpcs)
    if not hex_bal:
        return None
    try:
        return int(hex_bal, 16) / 1_000_000.0
    except ValueError:
        return None


class LiveTrader:
    """Place copy market buys on Polymarket CLOB."""

    def __init__(self, trading_cfg: dict[str, Any], root: Path):
        self.cfg = trading_cfg
        self.root = root
        self.dry_run = bool(trading_cfg.get("dry_run", True))
        self.enabled = bool(trading_cfg.get("enabled", False))
        self.copy_ratio = float(trading_cfg.get("copy_ratio", 1.0))
        # bankroll = size from our 100U allocation; leader = mirror opponent $ × copy_ratio
        self.size_mode = str(trading_cfg.get("size_mode") or "bankroll").lower()
        self.max_notional = float(trading_cfg.get("max_notional_per_trade") or 0)
        self.min_notional = float(trading_cfg.get("min_notional_per_trade", 1))
        self.max_slippage = float(trading_cfg.get("max_slippage_cents", 3)) / 100.0
        self.order_type_name = str(trading_cfg.get("order_type", "FAK")).upper()
        self.limit_order_type_name = str(
            trading_cfg.get("limit_order_type") or "GTC"
        ).upper()
        # When ask > leader+slip: "limit_below"=GTC under leader; "skip"=old behavior
        self.slippage_mode = str(
            trading_cfg.get("slippage_mode") or "limit_below"
        ).lower()
        # Bid this many cents below leader fill when resting a limit BUY
        self.undercut = float(trading_cfg.get("undercut_cents", 1)) / 100.0
        # Cancel resting limit buys after this many seconds (0=never)
        self.limit_ttl_seconds = float(trading_cfg.get("limit_ttl_seconds", 300))
        self.cancel_unfilled_limits = bool(trading_cfg.get("cancel_unfilled_limits", True))
        self.daily_max_notional = float(trading_cfg.get("daily_max_notional") or 0)
        self.require_live_confirm = bool(trading_cfg.get("require_live_confirm", True))
        # Read book: within slip → FAK; above slip → limit_below (or skip)
        self.check_book = bool(trading_cfg.get("check_book", True))
        # If book fetch fails: False=still allow order (price_cap only); True=skip
        self.require_book = bool(trading_cfg.get("require_book", False))

        # Bankroll + compound sizing
        self.bankroll_base = float(trading_cfg.get("bankroll", 100))
        self.bankroll = self.bankroll_base
        self.bankroll_mode = str(trading_cfg.get("bankroll_mode") or "equity").lower()
        self.bankroll_min = float(trading_cfg.get("bankroll_min", 0))
        self.bankroll_max = float(trading_cfg.get("bankroll_max") or 0)
        # bankroll mode defaults: ~10% per trade of bankroll
        self.max_notional_pct = float(
            trading_cfg["max_notional_pct"]
            if trading_cfg.get("max_notional_pct") is not None
            else (0.10 if self.size_mode == "bankroll" else 0)
        )
        # High-frequency / large desks: smaller per-trade clip so we can follow many adds
        self.whale_max_notional_pct = float(
            trading_cfg["whale_max_notional_pct"]
            if trading_cfg.get("whale_max_notional_pct") is not None
            else 0.03
        )
        self.whale_leader_notional = float(trading_cfg.get("whale_leader_notional") or 300)
        self.whale_med_notional = float(trading_cfg.get("whale_med_notional") or 200)
        self.whale_avg_notional = float(trading_cfg.get("whale_avg_notional") or 400)
        self._wallet_meta: dict[str, dict[str, Any]] = {}
        self.daily_max_pct = float(trading_cfg.get("daily_max_pct") or 0)
        self.compound_refresh_seconds = float(trading_cfg.get("compound_refresh_seconds", 300))
        self._last_equity_refresh = 0.0
        self._last_equity: float | None = None
        self._equity_source = "config"
        self._cash_cache: float | None = None
        self._cash_cache_src = ""
        self._cash_cache_at = 0.0
        self._cash_cache_ttl = float(trading_cfg.get("cash_cache_seconds", 60))

        self.reserve_pct = float(
            trading_cfg["reserve_pct"]
            if trading_cfg.get("reserve_pct") is not None
            else (0.10 if self.size_mode == "bankroll" else 0)
        )
        self.dynamic_sizing = bool(trading_cfg.get("dynamic_sizing", True))
        # Split 100U across follow wallets when size_mode=bankroll
        self.wallet_budget_cap = bool(
            trading_cfg["wallet_budget_cap"]
            if "wallet_budget_cap" in trading_cfg
            else (self.size_mode == "bankroll")
        )
        self.primary_weight = float(trading_cfg.get("primary_weight", 1.6))
        self.fill_weight = float(trading_cfg.get("fill_weight", 1.0))
        self.per_wallet_max_pct = float(
            trading_cfg["per_wallet_max_pct"]
            if trading_cfg.get("per_wallet_max_pct") is not None
            else (0.40 if self.size_mode == "bankroll" else 0)
        )
        self.weight_by_perf = bool(trading_cfg.get("weight_by_perf", True))

        self.spend_path = root / str(
            trading_cfg.get("spend_state_path") or "state/spend_state.json"
        )
        self.fills_path = root / str(trading_cfg.get("fills_path") or "out/fills.jsonl")
        self.open_orders_path = root / str(
            trading_cfg.get("open_orders_path") or "state/open_orders.json"
        )

        self._spent_day = 0.0
        self._spent_day_key = _utc_day()
        self._wallet_spent: dict[str, float] = {}
        self._sim_spent_day = 0.0  # dry-run only; never persisted
        self._client = None
        self._alloc: dict[str, WalletAllocation] = {}
        self._plan: dict[str, Any] = {}
        self._open_orders: list[dict[str, Any]] = []

        env_file = trading_cfg.get("env_file") or ".env"
        load_dotenv(root / env_file)
        self._load_or_rebuild_spend()
        self._load_open_orders()
        # Restore last known equity if present, then try live refresh
        loaded = self._read_spend_file() or {}
        if loaded.get("equity") is not None:
            try:
                self._last_equity = float(loaded["equity"])
            except (TypeError, ValueError):
                pass
        self.refresh_bankroll(force=True)

    @property
    def deployable(self) -> float:
        return max(0.0, self.bankroll * (1.0 - self.reserve_pct))

    def allocation_plan(self) -> dict[str, Any]:
        return dict(self._plan)

    def live_armed(self) -> bool:
        """True only when live orders are allowed by config + env confirm."""
        if self.dry_run or not self.enabled:
            return False
        if not self.require_live_confirm:
            return True
        flag = (os.getenv("POLY_LIVE_CONFIRM") or "").strip().upper()
        return flag in ("YES", "1", "TRUE")

    def _apply_bankroll_limits(self) -> None:
        """Derive per-trade / daily caps from bankroll percentages when set."""
        floor_trade = float(self.cfg.get("min_notional_per_trade", 1))
        if self.max_notional_pct > 0:
            self.max_notional = max(floor_trade, round(self.bankroll * self.max_notional_pct, 2))
        else:
            self.max_notional = float(self.cfg.get("max_notional_per_trade") or 0)
        if self.daily_max_pct > 0:
            base = self.max_notional if self.max_notional > 0 else floor_trade
            self.daily_max_notional = max(base, round(self.bankroll * self.daily_max_pct, 2))
        else:
            self.daily_max_notional = float(self.cfg.get("daily_max_notional") or 0)

    def _pool_remaining(self) -> float:
        """Capital left for new BUYs = min(bankroll budget left, live USDC if known)."""
        self._roll_day_if_needed()
        used = self._spent_day + (self._sim_spent_day if self.dry_run else 0.0)
        budget_left = max(0.0, self.deployable - used)
        if not self.dry_run and self.enabled:
            # Use cached cash — never block the signal loop on RPC every trade
            cash = self._fetch_collateral_balance(use_cache=True)
            if cash is not None:
                reserve = self.bankroll * self.reserve_pct if self.reserve_pct > 0 else 0.0
                cash_left = max(0.0, float(cash) - reserve)
                return min(budget_left, cash_left)
        return budget_left

    def _our_token_size(self, token_id: str) -> float:
        """Conditional-token shares we currently hold (Data API positions)."""
        funder = os.getenv("POLY_FUNDER_ADDRESS") or os.getenv("FUNDER") or ""
        if not funder or not token_id:
            return 0.0
        try:
            import subprocess

            url = (
                f"https://data-api.polymarket.com/positions"
                f"?user={funder}&sizeThreshold=0.01&limit=500"
            )
            out = subprocess.check_output(
                [
                    "curl",
                    "-sS",
                    "-A",
                    "Mozilla/5.0 polymarket-wallet-watch/1.0",
                    "--max-time",
                    "20",
                    url,
                ],
                text=True,
            )
            rows = json.loads(out)
            if not isinstance(rows, list):
                return 0.0
            want = str(token_id)
            for p in rows:
                if str(p.get("asset") or "") == want:
                    return max(0.0, float(p.get("size") or 0))
        except Exception as e:  # noqa: BLE001
            log.warning("position size fetch failed: %s", e)
        return 0.0

    def _fetch_portfolio_equity(self) -> float | None:
        """Open-position mark via public Data API (/value = positions only)."""
        funder = _funder_address()
        if not funder:
            return None
        try:
            import subprocess

            url = f"https://data-api.polymarket.com/value?user={funder}"
            out = subprocess.check_output(
                [
                    "curl",
                    "-sS",
                    "-A",
                    "Mozilla/5.0 polymarket-wallet-watch/1.0",
                    "--max-time",
                    "20",
                    url,
                ],
                text=True,
            )
            data = json.loads(out)
            if isinstance(data, list) and data:
                return float(data[0].get("value") or 0)
            if isinstance(data, dict) and "value" in data:
                return float(data["value"])
        except Exception as e:  # noqa: BLE001
            log.warning("equity fetch failed: %s", e)
        return None

    def _fetch_clob_collateral(self) -> float | None:
        """Authenticated CLOB pUSD balance (may lag on-chain; refresh cache first)."""
        try:
            client = self._client or (self.build_client() if self.enabled else None)
            if client is None:
                return None
            from py_clob_client_v2 import AssetType, BalanceAllowanceParams

            sig = int(os.getenv("POLY_SIGNATURE_TYPE", "3"))
            params = BalanceAllowanceParams(
                asset_type=AssetType.COLLATERAL,
                signature_type=sig,
            )
            try:
                client.update_balance_allowance(params)
            except Exception as e:  # noqa: BLE001
                log.warning("update_balance_allowance failed: %s", e)

            resp = client.get_balance_allowance(params)
            if isinstance(resp, dict):
                bal = resp.get("balance")
                if bal is None:
                    bal = resp.get("balanceAllowance") or resp.get("available")
                if bal is not None:
                    raw = float(bal)
                    usdc = raw / 1_000_000.0 if raw >= 1000 else raw
                    log.info("CLOB collateral raw=%s -> $%.4f", bal, usdc)
                    return usdc
            log.warning("unexpected CLOB balance response: %r", resp)
        except Exception as e:  # noqa: BLE001
            log.warning("CLOB collateral fetch failed: %s", e)
        return None

    def _fetch_onchain_cash(self) -> tuple[float | None, float | None]:
        """Return (pUSD, USDC.e) balances for POLY_FUNDER_ADDRESS."""
        funder = _funder_address()
        if not funder:
            return None, None
        pusd = _erc20_balance(PUSD_TOKEN, funder)
        usdce = _erc20_balance(USDCE_TOKEN, funder)
        if pusd is not None or usdce is not None:
            log.info(
                "on-chain funder=%s.. pUSD=$%s USDC.e=$%s",
                funder[:10],
                f"{pusd:.4f}" if pusd is not None else "?",
                f"{usdce:.4f}" if usdce is not None else "?",
            )
        return pusd, usdce

    def _fetch_cash_balance(self, *, use_cache: bool = False) -> tuple[float | None, str]:
        """Best-effort tradable cash: max(CLOB pUSD, on-chain pUSD).

        CLOB V2 collateral is pUSD. Public /value ignores cash. CLOB
        balance-allowance can stay at $0 after deposit even when on-chain
        pUSD is correct — prefer the larger reliable reading.
        """
        import time as _time

        now = _time.time()
        if (
            use_cache
            and self._cash_cache is not None
            and now - self._cash_cache_at < self._cash_cache_ttl
        ):
            return self._cash_cache, self._cash_cache_src or "cache"

        clob = self._fetch_clob_collateral()
        pusd, usdce = self._fetch_onchain_cash()

        if usdce is not None and usdce >= 1.0 and (pusd is None or pusd < 0.5):
            log.warning(
                "USDC.e=$%.2f on funder but pUSD≈0 — CLOB V2 needs pUSD; "
                "deposit via Polymarket UI (auto-wrap) or wrap via CollateralOnramp",
                usdce,
            )

        candidates: list[tuple[float, str]] = []
        if clob is not None:
            candidates.append((float(clob), "clob"))
        if pusd is not None:
            candidates.append((float(pusd), "onchain_pusd"))

        if not candidates:
            return None, "none"

        best_val, best_src = max(candidates, key=lambda x: x[0])
        if len(candidates) > 1:
            other = [f"{s}=${v:.2f}" for v, s in candidates]
            log.info("cash sources %s -> using %s=$%.2f", ", ".join(other), best_src, best_val)
        self._cash_cache = best_val
        self._cash_cache_src = best_src
        self._cash_cache_at = now
        return best_val, best_src

    def diagnose_balances(self) -> dict[str, Any]:
        """Print/return all balance sources for debugging."""
        funder = _funder_address()
        pos = self._fetch_portfolio_equity()
        clob = self._fetch_clob_collateral() if self.enabled else None
        pusd, usdce = self._fetch_onchain_cash()
        cash, cash_src = self._fetch_cash_balance() if self.enabled else (pusd, "onchain_only")
        report = {
            "funder": funder,
            "positions_value": pos,
            "clob_collateral": clob,
            "onchain_pusd": pusd,
            "onchain_usdce": usdce,
            "cash_used": cash,
            "cash_source": cash_src,
            "bankroll_mode": self.bankroll_mode,
            "bankroll_base": self.bankroll_base,
            "implied_equity": (float(pos or 0) + float(cash or 0))
            if pos is not None or cash is not None
            else None,
        }
        log.info("balance diagnose: %s", json.dumps(report, ensure_ascii=False))
        return report

    def _fetch_collateral_balance(self, use_cache: bool = False) -> float | None:
        """Compat alias: resolved cash (CLOB and/or on-chain pUSD)."""
        cash, _src = self._fetch_cash_balance(use_cache=use_cache)
        return cash

    def refresh_bankroll(self, force: bool = False) -> float:
        """Update bankroll from equity/collateral for compounding; scale trade caps."""
        import time as _time

        now = _time.time()
        if (
            not force
            and self._last_equity_refresh
            and now - self._last_equity_refresh < self.compound_refresh_seconds
        ):
            return self.bankroll

        mode = self.bankroll_mode
        equity: float | None = None
        source = "config"

        if mode == "fixed":
            equity = self.bankroll_base
            source = "fixed"
        elif mode == "collateral":
            cash, cash_src = self._fetch_cash_balance()
            if cash is not None:
                equity = cash
                source = f"collateral:{cash_src}"
            else:
                equity = self._last_equity if self._last_equity is not None else self.bankroll_base
                source = "cached_or_base"
        else:
            # equity = open positions (/value) + cash (CLOB pUSD ∪ on-chain pUSD)
            pos = self._fetch_portfolio_equity()
            cash, cash_src = self._fetch_cash_balance()
            if pos is None and cash is None:
                equity = (
                    self._last_equity
                    if self._last_equity is not None
                    else self.bankroll_base
                )
                source = "cached_or_base"
            else:
                pos_f = float(pos or 0.0)
                cash_f = float(cash or 0.0)
                equity = pos_f + cash_f
                source = f"positions_plus_{cash_src}"
                if equity <= 0 and self.bankroll_base > 0:
                    log.warning(
                        "resolved equity=$0 (pos=$%.2f cash=$%.2f) — using bankroll_base=$%.2f",
                        pos_f,
                        cash_f,
                        self.bankroll_base,
                    )
                    equity = self.bankroll_base
                    source = "base_while_resolved_zero"

        equity_f = float(equity)
        clipped = max(self.bankroll_min, equity_f)
        if self.bankroll_max > 0:
            clipped = min(clipped, self.bankroll_max)
        prev = self.bankroll
        self.bankroll = round(clipped, 2)
        self._last_equity = float(equity)
        self._equity_source = source
        self._last_equity_refresh = now
        self._apply_bankroll_limits()

        if abs(self.bankroll - prev) >= 0.5 or force:
            log.info(
                "bankroll $%.2f -> $%.2f (mode=%s src=%s) max_trade=$%.2f daily_max=$%.2f deployable=$%.2f",
                prev,
                self.bankroll,
                mode,
                source,
                self.max_notional,
                self.daily_max_notional,
                self.deployable,
            )
            # Persist equity snapshot alongside spend
            self._save_spend_state()
            # Rescale per-wallet budgets to new deployable (keep spent)
            if self._alloc and self.dynamic_sizing:
                self._rescale_allocations()
        return self.bankroll

    def _rescale_allocations(self) -> None:
        """After bankroll up/down, stretch wallet budgets by existing weights."""
        if not self._alloc:
            return
        deployable = self.deployable
        if deployable <= 0:
            return
        total_w = sum(a.weight for a in self._alloc.values()) or 1.0
        raw: list[tuple[WalletAllocation, float]] = []
        for a in self._alloc.values():
            share = deployable * (a.weight / total_w)
            if self.wallet_budget_cap and self.per_wallet_max_pct > 0:
                share = min(share, deployable * self.per_wallet_max_pct)
            raw.append((a, share))
        used = sum(b for _, b in raw)
        if (
            self.wallet_budget_cap
            and self.per_wallet_max_pct > 0
            and used > 0
            and used < deployable * 0.999
        ):
            scale = deployable / used
            cap = deployable * self.per_wallet_max_pct
            raw = [(a, min(b * scale, cap)) for a, b in raw]
        plan_rows = []
        for a, budget in raw:
            key = a.wallet.lower()
            a.budget = round(budget, 2)
            a.spent = min(a.budget, float(self._wallet_spent.get(key, 0.0)))
            plan_rows.append(
                {
                    "wallet": a.wallet,
                    "name": a.name,
                    "copy": a.copy,
                    "weight": round(a.weight, 4),
                    "budget": a.budget,
                    "spent": round(a.spent, 2),
                    "remaining": round(a.remaining, 2),
                }
            )
        self._plan = {
            **(self._plan or {}),
            "bankroll": self.bankroll,
            "deployable": round(deployable, 2),
            "spent_day": self._spent_day,
            "wallets": plan_rows,
            "rescaled": True,
        }

    def _load_or_rebuild_spend(self) -> None:
        day = _utc_day()
        loaded = self._read_spend_file()
        if loaded and loaded.get("day") == day:
            self._spent_day_key = day
            self._spent_day = float(loaded.get("spent_day") or 0)
            raw = loaded.get("wallets") or {}
            self._wallet_spent = {str(k).lower(): float(v or 0) for k, v in raw.items()}
            log.info(
                "loaded spend_state day=%s spent_day=$%.2f wallets=%d",
                day,
                self._spent_day,
                len(self._wallet_spent),
            )
            return

        # Missing/stale file → rebuild live spends from fills.jsonl for today
        rebuilt_day, spent, by_w = self._rebuild_spend_from_fills(day)
        self._spent_day_key = rebuilt_day
        self._spent_day = spent
        self._wallet_spent = by_w
        self._save_spend_state()
        log.info(
            "rebuilt spend_state from fills day=%s spent_day=$%.2f wallets=%d",
            rebuilt_day,
            spent,
            len(by_w),
        )

    def _read_spend_file(self) -> dict[str, Any] | None:
        if not self.spend_path.exists():
            return None
        try:
            return json.loads(self.spend_path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001
            log.warning("failed reading spend_state: %s", e)
            return None

    def _rebuild_spend_from_fills(self, day: str) -> tuple[str, float, dict[str, float]]:
        spent = 0.0
        by_w: dict[str, float] = {}
        if not self.fills_path.exists():
            return day, 0.0, {}
        try:
            lines = self.fills_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return day, 0.0, {}
        for line in lines[-5000:]:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not row.get("copy_ok"):
                continue
            if row.get("copy_dry_run"):
                continue  # only live fills count toward real budget
            d = _parse_fill_day(str(row.get("ts") or ""))
            if d != day:
                continue
            n = float(row.get("copy_notional") or 0)
            if n <= 0:
                continue
            side = str(row.get("side") or "BUY").upper()
            if side == "SELL":
                spent = max(0.0, spent - n)
                w = str(row.get("wallet") or "").lower()
                if w:
                    by_w[w] = max(0.0, by_w.get(w, 0.0) - n)
                continue
            spent += n
            w = str(row.get("wallet") or "").lower()
            if w:
                by_w[w] = by_w.get(w, 0.0) + n
        return day, round(spent, 2), {k: round(v, 2) for k, v in by_w.items()}

    def _save_spend_state(self) -> None:
        self.spend_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "day": self._spent_day_key or _utc_day(),
            "spent_day": round(self._spent_day, 2),
            "wallets": {k: round(v, 2) for k, v in self._wallet_spent.items()},
            "updated_at": datetime.now(tz=timezone.utc).isoformat(),
            "bankroll": self.bankroll,
            "bankroll_base": self.bankroll_base,
            "bankroll_mode": self.bankroll_mode,
            "equity": self._last_equity,
            "equity_source": self._equity_source,
            "max_notional_per_trade": self.max_notional,
            "daily_max_notional": self.daily_max_notional,
        }
        tmp = self.spend_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.spend_path)

    def set_follow_set(self, active: list[dict[str, Any]]) -> dict[str, Any]:
        """Rebuild per-wallet budgets from current follow set; keep persisted spent."""
        self.refresh_bankroll(force=False)
        self._roll_day_if_needed()
        rows = list(active or [])
        self._wallet_meta = {}
        for row in rows:
            w = str(row.get("wallet") or "").lower()
            if not w:
                continue
            self._wallet_meta[w] = {
                "med_notional": float(row.get("med_notional") or 0),
                "avg_notional": float(row.get("avg_notional") or 0),
                "name": row.get("name"),
            }
        deployable = self.deployable
        if not rows or not self.dynamic_sizing or deployable <= 0:
            self._alloc = {}
            self._plan = {
                "bankroll": self.bankroll,
                "deployable": round(deployable, 2),
                "dynamic_sizing": self.dynamic_sizing,
                "spent_day": self._spent_day,
                "wallets": [],
            }
            return self._plan

        weighted: list[tuple[dict[str, Any], float]] = []
        for row in rows:
            copy = str(row.get("copy") or "")
            base = self.primary_weight if copy == "优先跟" else self.fill_weight
            if self.weight_by_perf:
                perf = float(row.get("perf") or row.get("score") or 1.0)
                # Negative / near-zero perf gets a tiny floor so we don't starve,
                # but also don't let one whale dominate via raw PnL magnitude alone.
                # Use soft positive weight: max(1, perf) if perf>0 else 1.
                if perf > 0:
                    base *= max(perf, 1.0)
                else:
                    base *= 1.0
            else:
                score = float(row.get("score") or 1.0)
                base *= max(score, 1.0)
            weighted.append((row, base))

        total_w = sum(w for _, w in weighted) or 1.0
        # Cap relative weight span so a $0-rounded share can't happen for valid wallets
        # (e.g. one wallet weight=1.6 vs others ~2e5). Soft-normalize via log when skewed.
        weights_only = [w for _, w in weighted]
        if max(weights_only) / max(min(weights_only), 1e-9) > 100:
            weighted = [
                (
                    row,
                    (1.0 + math.log10(max(w, 1.0)))
                    * (
                        self.primary_weight
                        if str(row.get("copy") or "") == "优先跟"
                        else self.fill_weight
                    ),
                )
                for row, w in weighted
            ]
            total_w = sum(w for _, w in weighted) or 1.0

        raw_budgets = []
        for row, w in weighted:
            if (not self.wallet_budget_cap) or self.per_wallet_max_pct <= 0:
                raw_budgets.append((row, w, deployable))
            else:
                share = deployable * (w / total_w)
                cap = deployable * self.per_wallet_max_pct
                raw_budgets.append((row, w, min(share, cap)))

        if self.wallet_budget_cap and self.per_wallet_max_pct > 0:
            used = sum(b for _, _, b in raw_budgets)
            if used > 0 and used < deployable * 0.999:
                scale = deployable / used
                cap = deployable * self.per_wallet_max_pct
                raw_budgets = [(r, w, min(b * scale, cap)) for r, w, b in raw_budgets]

        # Ensure every followed wallet gets at least min_notional budget when deployable allows
        floor = max(self.min_notional, 1.0)
        if self.wallet_budget_cap and len(raw_budgets) > 0 and deployable >= floor * len(raw_budgets):
            raw_budgets = [
                (r, w, max(b, floor) if b < floor else b) for r, w, b in raw_budgets
            ]
            used = sum(b for _, _, b in raw_budgets)
            if used > deployable:
                scale = deployable / used
                raw_budgets = [(r, w, max(floor, b * scale)) for r, w, b in raw_budgets]

        alloc: dict[str, WalletAllocation] = {}
        plan_rows = []
        for row, w, budget in sorted(raw_budgets, key=lambda x: -x[2]):
            key = str(row.get("wallet") or "").lower()
            if not key:
                continue
            spent = float(self._wallet_spent.get(key, 0.0))
            a = WalletAllocation(
                wallet=str(row.get("wallet")),
                name=str(row.get("name") or ""),
                copy=str(row.get("copy") or ""),
                weight=round(w, 4),
                budget=round(budget, 2),
                spent=round(min(spent, budget), 2),
            )
            alloc[key] = a
            plan_rows.append(
                {
                    "name": a.name,
                    "wallet": a.wallet,
                    "copy": a.copy,
                    "weight": a.weight,
                    "budget": a.budget,
                    "spent": a.spent,
                    "pct_of_deployable": round(100.0 * a.budget / deployable, 1)
                    if deployable
                    else 0.0,
                    "remaining": round(a.remaining, 2),
                }
            )

        self._alloc = alloc
        self._plan = {
            "bankroll": self.bankroll,
            "bankroll_base": self.bankroll_base,
            "bankroll_mode": self.bankroll_mode,
            "equity": self._last_equity,
            "equity_source": self._equity_source,
            "reserve_pct": self.reserve_pct,
            "deployable": round(deployable, 2),
            "dynamic_sizing": True,
            "spent_day": round(self._spent_day, 2),
            "daily_remaining": round(self.remaining_daily_budget(), 2),
            "n_wallets": len(alloc),
            "max_notional_per_trade": self.max_notional,
            "daily_max_notional": self.daily_max_notional,
            "wallets": plan_rows,
        }
        log.info(
            "allocation bankroll=$%.0f (src=%s) deployable=$%.0f spent_day=$%.0f "
            "max_trade=$%.0f daily_max=$%.0f wallets=%d | %s",
            self.bankroll,
            self._equity_source,
            deployable,
            self._spent_day,
            self.max_notional,
            self.daily_max_notional,
            len(alloc),
            ", ".join(
                f"{p['name']}=${p['budget']:.0f}(left${p['remaining']:.0f})"
                for p in plan_rows[:8]
            ),
        )
        return self._plan

    def _day_key(self) -> str:
        return _utc_day()

    def _roll_day_if_needed(self) -> None:
        key = self._day_key()
        if key == self._spent_day_key:
            return
        log.info("UTC day rolled %s -> %s; resetting spend counters", self._spent_day_key, key)
        self._spent_day_key = key
        self._spent_day = 0.0
        self._sim_spent_day = 0.0
        self._wallet_spent = {}
        for a in self._alloc.values():
            a.spent = 0.0
        self._save_spend_state()

    def remaining_daily_budget(self) -> float:
        self._roll_day_if_needed()
        if self.daily_max_notional <= 0:
            return 1e18  # no daily cap
        used = self._spent_day + (self._sim_spent_day if self.dry_run else 0.0)
        return max(0.0, self.daily_max_notional - used)

    def build_client(self):
        if self._client is not None:
            return self._client
        if not self.enabled:
            raise RuntimeError("trading.enabled=false")

        from py_clob_client_v2 import ApiCreds, ClobClient

        pk = os.getenv("POLY_PRIVATE_KEY") or os.getenv("PK") or ""
        if not pk:
            raise RuntimeError("缺少 POLY_PRIVATE_KEY（写在 .env）")
        if not pk.startswith("0x"):
            pk = "0x" + pk

        funder = _funder_address()
        # Browser-wallet / Binance / MetaMask 新账户：官方要求 deposit wallet + POLY_1271(=3)
        # 旧 Magic/Safe 账户才是 1/2。默认 3；若你确认是 Safe 再改回 2。
        sig_type = int(os.getenv("POLY_SIGNATURE_TYPE", "3"))
        host = os.getenv("CLOB_HOST", "https://clob.polymarket.com")
        chain_id = int(os.getenv("CHAIN_ID", "137"))

        if not funder:
            raise RuntimeError(
                "缺少 POLY_FUNDER_ADDRESS（网页 Profile 的 proxy/deposit 钱包地址）"
            )

        api_key = os.getenv("POLY_API_KEY") or os.getenv("CLOB_API_KEY")
        api_secret = os.getenv("POLY_API_SECRET") or os.getenv("CLOB_SECRET")
        api_pass = os.getenv("POLY_API_PASSPHRASE") or os.getenv("CLOB_PASS_PHRASE")

        # Critical: derive L2 API key with a bare EOA client first, then attach
        # signature_type+funder. Deriving while already typed breaks browser wallets.
        if api_key and api_secret and api_pass:
            creds = ApiCreds(api_key=api_key, api_secret=api_secret, api_passphrase=api_pass)
            log.info("using CLOB API creds from .env")
        else:
            bare = ClobClient(host=host, key=pk, chain_id=chain_id)
            creds = bare.create_or_derive_api_key()
            log.info("derived CLOB API creds from EOA (two-step auth)")

        client = ClobClient(
            host=host,
            key=pk,
            chain_id=chain_id,
            creds=creds,
            signature_type=sig_type,
            funder=funder,
        )
        client.set_api_creds(creds)

        self._client = client
        log.info(
            "CLOB client ready dry_run=%s live_armed=%s sig_type=%s funder=%s bankroll=$%.0f",
            self.dry_run,
            self.live_armed(),
            sig_type,
            (funder[:10] + "...") if funder else "(none)",
            self.bankroll,
        )
        if sig_type in (0, 1, 2):
            log.warning(
                "sig_type=%s: if orders fail with 'maker address not allowed / deposit wallet flow', "
                "set POLY_SIGNATURE_TYPE=3 and place one small trade on the Polymarket website first",
                sig_type,
            )
        return client

    @staticmethod
    def _format_order_error(exc: BaseException) -> str:
        msg = str(exc)
        low = msg.lower()
        if "deposit wallet flow" in low or "maker address not allowed" in low:
            return (
                "maker_not_allowed_use_deposit_wallet: "
                "改 .env 为 POLY_SIGNATURE_TYPE=3（币安/浏览器钱包），"
                "POLY_FUNDER_ADDRESS=Profile地址；先在网页下一笔小单激活钱包；然后重启 daemon"
            )
        if "signer address has to be the address of the api key" in low:
            return (
                "signer_api_key_mismatch: 删掉 .env 里 POLY_API_* 让程序重新 derive；"
                "并确认 POLY_SIGNATURE_TYPE=3 + 正确 funder；必要时先网页下一笔小单"
            )
        if "not enough balance" in low or "allowance" in low:
            return (
                "insufficient_balance_or_allowance: CLOB 仍看不到 pUSD/授权；"
                "网页确认可交易现金，并调用过余额刷新"
            )
        return msg[:300]
    def _is_whale_clip(
        self,
        leader_notional: float,
        wallet: str | None = None,
    ) -> bool:
        """True → use smaller per-trade size (follow many adds from large/HF desks)."""
        if self.whale_max_notional_pct <= 0:
            return False
        if self.whale_leader_notional > 0 and float(leader_notional) >= self.whale_leader_notional:
            return True
        if wallet:
            meta = self._wallet_meta.get(wallet.lower()) or {}
            med = float(meta.get("med_notional") or 0)
            avg = float(meta.get("avg_notional") or 0)
            if self.whale_med_notional > 0 and med >= self.whale_med_notional:
                return True
            if self.whale_avg_notional > 0 and avg >= self.whale_avg_notional:
                return True
        return False

    def calc_copy_notional(
        self,
        leader_notional: float,
        wallet: str | None = None,
    ) -> tuple[float, float, float]:
        """Return (notional, wallet_budget, wallet_remaining).

        size_mode=bankroll (default): ignore leader $, use our allocation /
        per-trade cap. size_mode=leader: leader_notional × copy_ratio.
        Large/HF desks use whale_max_notional_pct for a smaller clip.
        """
        daily_left = self.remaining_daily_budget()
        pool_left = self._pool_remaining()
        wallet_budget = self.deployable
        wallet_left = pool_left

        if self.dynamic_sizing and self.wallet_budget_cap and wallet:
            a = self._alloc.get(wallet.lower())
            if a is not None:
                wallet_budget = a.budget
                wallet_left = min(a.remaining, pool_left)
            elif self._alloc:
                return 0.0, 0.0, 0.0

        whale = self._is_whale_clip(leader_notional, wallet)
        if self.size_mode == "leader":
            raw = float(leader_notional) * self.copy_ratio
            if whale and self.whale_max_notional_pct > 0:
                raw = min(raw, max(self.min_notional, round(self.bankroll * self.whale_max_notional_pct, 2)))
        else:
            # Our capital only: one trade = per-trade max (or remaining budget)
            if whale and self.whale_max_notional_pct > 0:
                raw = max(self.min_notional, round(self.bankroll * self.whale_max_notional_pct, 2))
            elif self.max_notional > 0:
                raw = self.max_notional
            else:
                raw = wallet_left

        caps = [raw, daily_left, wallet_left]
        if self.max_notional > 0 and self.size_mode == "leader":
            caps.append(self.max_notional)
        capped = min(caps)
        if capped < self.min_notional:
            return 0.0, wallet_budget, wallet_left
        return round(capped, 2), wallet_budget, wallet_left

    def _price_cap(self, leader_price: float) -> float:
        """BUY FAK price cap: willing to pay up to leader + slippage."""
        slip = self.max_slippage if self.max_slippage > 0 else 0.03
        cap = min(0.99, max(0.01, leader_price + slip))
        return round(cap, 4)

    def _price_below_leader(self, leader_price: float) -> float:
        """BUY resting limit: strictly below leader fill (default −1¢)."""
        under = self.undercut if self.undercut > 0 else 0.01
        return round(max(0.01, min(0.99, float(leader_price) - under)), 4)

    def _price_floor(self, leader_price: float) -> float:
        """SELL limit price."""
        slip = self.max_slippage if self.max_slippage > 0 else 0.03
        floor = max(0.01, min(0.99, leader_price - slip))
        return round(floor, 4)

    def _resolve_order_type(self, name: str, default: str = "FAK"):
        from py_clob_client_v2 import OrderType

        key = (name or default).upper()
        return getattr(OrderType, key, getattr(OrderType, default))

    def _best_ask(self, token_id: str, client: Any | None = None) -> float | None:
        """Lowest ask we would pay to BUY. None if unavailable."""
        try:
            c = client
            if c is None:
                # Public book works with a throwaway client
                from py_clob_client_v2 import ClobClient

                c = ClobClient(
                    host=os.getenv("CLOB_HOST", "https://clob.polymarket.com"),
                    chain_id=int(os.getenv("CHAIN_ID", "137")),
                    key="0x" + "11" * 32,
                )
            book = c.get_order_book(str(token_id))
            asks = None
            if isinstance(book, dict):
                asks = book.get("asks")
            else:
                asks = getattr(book, "asks", None)
            if asks:
                prices = []
                for a in asks:
                    try:
                        prices.append(float(a["price"] if isinstance(a, dict) else a.price))
                    except Exception:
                        continue
                if prices:
                    return min(prices)
            # Fallback: get_price(SELL) == best ask on this API
            px = c.get_price(str(token_id), "SELL")
            if isinstance(px, dict) and px.get("price") is not None:
                return float(px["price"])
            if px is not None:
                return float(px)
        except Exception as e:  # noqa: BLE001
            log.warning("best_ask fetch failed: %s", e)
        return None

    def _best_bid(self, token_id: str, client: Any | None = None) -> float | None:
        """Highest bid we would hit to SELL. None if unavailable."""
        try:
            c = client
            if c is None:
                from py_clob_client_v2 import ClobClient

                c = ClobClient(
                    host=os.getenv("CLOB_HOST", "https://clob.polymarket.com"),
                    chain_id=int(os.getenv("CHAIN_ID", "137")),
                    key="0x" + "11" * 32,
                )
            book = c.get_order_book(str(token_id))
            bids = None
            if isinstance(book, dict):
                bids = book.get("bids")
            else:
                bids = getattr(book, "bids", None)
            if bids:
                prices = []
                for b in bids:
                    try:
                        prices.append(float(b["price"] if isinstance(b, dict) else b.price))
                    except Exception:
                        continue
                if prices:
                    return max(prices)
            px = c.get_price(str(token_id), "BUY")
            if isinstance(px, dict) and px.get("price") is not None:
                return float(px["price"])
            if px is not None:
                return float(px)
        except Exception as e:  # noqa: BLE001
            log.warning("best_bid fetch failed: %s", e)
        return None

    def _ask_ok(self, token_id: str, leader_price: float, client: Any | None = None) -> tuple[bool, str, float | None]:
        """Return (ok, error, ask). ok=False means skip this BUY."""
        if not self.check_book:
            return True, "", None
        ask = self._best_ask(token_id, client)
        if ask is None:
            if self.require_book:
                return False, "book_unavailable", None
            return True, "", None
        slip = self.max_slippage if self.max_slippage > 0 else 0.03
        limit = float(leader_price) + slip
        if ask > limit + 1e-9:
            return False, f"ask_above_slippage ask={ask:.4f} limit={limit:.4f}", ask
        return True, "", ask

    def _bid_ok(self, token_id: str, leader_price: float, client: Any | None = None) -> tuple[bool, str, float | None]:
        """Return (ok, error, bid). ok=False means skip this SELL."""
        if not self.check_book:
            return True, "", None
        bid = self._best_bid(token_id, client)
        if bid is None:
            if self.require_book:
                return False, "book_unavailable", None
            return True, "", None
        slip = self.max_slippage if self.max_slippage > 0 else 0.03
        floor = float(leader_price) - slip
        if bid < floor - 1e-9:
            return False, f"bid_below_slippage bid={bid:.4f} floor={floor:.4f}", bid
        return True, "", bid

    def _commit_spend(self, notional: float, wallet: str | None, *, persist: bool) -> None:
        """Adjust spend counters. Pass negative notional to credit sells."""
        self._roll_day_if_needed()
        if persist:
            # Live fill → durable counters
            self._spent_day = max(0.0, self._spent_day + notional)
            if wallet:
                key = wallet.lower()
                self._wallet_spent[key] = max(
                    0.0, self._wallet_spent.get(key, 0.0) + notional
                )
                if key in self._alloc:
                    self._alloc[key].spent = min(
                        self._alloc[key].budget,
                        self._wallet_spent[key],
                    )
            self._save_spend_state()
        else:
            # Dry-run simulation only (session memory)
            self._sim_spent_day = max(0.0, self._sim_spent_day + notional)
            if wallet and wallet.lower() in self._alloc:
                self._alloc[wallet.lower()].spent = max(
                    0.0, self._alloc[wallet.lower()].spent + notional
                )

    @staticmethod
    def _extract_order_id(resp: Any) -> str:
        if isinstance(resp, dict):
            for k in ("orderID", "orderId", "id", "order_id"):
                v = resp.get(k)
                if v:
                    return str(v)
        if isinstance(resp, str) and len(resp.strip()) >= 8:
            return resp.strip()
        return ""

    @staticmethod
    def _response_is_resting(resp: Any) -> bool:
        if not isinstance(resp, dict):
            # Opaque id string from post → treat as resting for GTC tracking
            return bool(resp)
        status = str(resp.get("status") or resp.get("orderStatus") or resp.get("state") or "").lower()
        if status in ("matched", "filled", "confirmed", "mined"):
            return False
        if status in ("rejected", "canceled", "cancelled", "failed", "unmatched"):
            return False
        if status in ("live", "open", "resting", "accepted", "pending", "untriggered", ""):
            # empty status + order id usually means accepted/resting on CLOB
            return True
        # Unknown status with an id: assume resting so TTL can clean up
        return bool(LiveTrader._extract_order_id(resp))

    def _load_open_orders(self) -> None:
        self._open_orders = []
        if not self.open_orders_path.exists():
            return
        try:
            data = json.loads(self.open_orders_path.read_text(encoding="utf-8"))
            rows = data.get("orders") if isinstance(data, dict) else data
            if isinstance(rows, list):
                self._open_orders = [r for r in rows if isinstance(r, dict) and r.get("order_id")]
            log.info("loaded %d open limit orders", len(self._open_orders))
        except Exception as e:  # noqa: BLE001
            log.warning("failed reading open_orders: %s", e)
            self._open_orders = []

    def _save_open_orders(self) -> None:
        self.open_orders_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at": _utc_now_iso(),
            "orders": self._open_orders,
        }
        tmp = self.open_orders_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.open_orders_path)

    def _track_open_order(
        self,
        *,
        order_id: str,
        token_id: str,
        wallet: str | None,
        notional: float,
        price: float,
        size: float,
        title: str = "",
        dry_run: bool = False,
        side: str = "BUY",
    ) -> None:
        if not order_id or notional <= 0:
            return
        # Replace duplicate id if re-posted
        self._open_orders = [o for o in self._open_orders if o.get("order_id") != order_id]
        self._open_orders.append(
            {
                "order_id": order_id,
                "token_id": token_id,
                "wallet": (wallet or "").lower(),
                "notional": round(float(notional), 2),
                "price": float(price),
                "size": float(size),
                "side": side,
                "title": (title or "")[:120],
                "posted_at": _utc_now_iso(),
                "dry_run": bool(dry_run),
            }
        )
        self._save_open_orders()
        log.info(
            "track open %s order %s.. $%.2f @%.4f ttl=%.0fs",
            "DRY" if dry_run else "LIVE",
            order_id[:12],
            notional,
            price,
            self.limit_ttl_seconds,
        )

    def _append_cancel_fill(self, row: dict[str, Any]) -> None:
        try:
            self.fills_path.parent.mkdir(parents=True, exist_ok=True)
            with self.fills_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError as e:
            log.warning("failed writing cancel fill: %s", e)

    def _order_unfilled_notional(self, tracked: dict[str, Any], live: Any | None) -> float:
        """USDC still outstanding on a tracked limit (for budget release)."""
        reserved = float(tracked.get("notional") or 0)
        price = float(tracked.get("price") or 0)
        size = float(tracked.get("size") or 0)
        if not isinstance(live, dict):
            return reserved
        matched = None
        for k in ("size_matched", "sizeMatched", "filled_size", "matched"):
            if live.get(k) is not None:
                try:
                    matched = float(live[k])
                    break
                except (TypeError, ValueError):
                    pass
        if matched is None:
            # Some APIs report remaining size
            for k in ("original_size", "originalSize", "size"):
                if live.get(k) is not None and live.get("size_matched") is None:
                    break
            return reserved
        if price <= 0:
            return reserved
        filled_n = max(0.0, matched * price)
        # If matched looks like atomic, scale
        if filled_n > reserved * 50:
            filled_n = filled_n / 1_000_000.0
        return max(0.0, round(reserved - filled_n, 2))

    def _is_order_still_open(self, live: Any) -> bool:
        if live is None:
            return True  # assume open if we can't fetch (will retry cancel)
        if isinstance(live, dict):
            status = str(live.get("status") or live.get("orderStatus") or live.get("state") or "").lower()
            if status in (
                "matched",
                "filled",
                "confirmed",
                "mined",
                "canceled",
                "cancelled",
                "rejected",
                "failed",
            ):
                return False
            if status in ("live", "open", "resting", "accepted", "pending"):
                return True
            # fallback: remaining size
            try:
                orig = float(live.get("original_size") or live.get("originalSize") or live.get("size") or 0)
                matched = float(live.get("size_matched") or live.get("sizeMatched") or 0)
                if orig > 0 and matched + 1e-9 >= orig:
                    return False
            except (TypeError, ValueError):
                pass
        return True

    def cancel_stale_orders(self) -> int:
        """Cancel resting limit buys older than limit_ttl_seconds; release budget."""
        if not self.cancel_unfilled_limits or self.limit_ttl_seconds <= 0:
            return 0
        if not self._open_orders:
            return 0

        import time as _time

        now = _time.time()
        kept: list[dict[str, Any]] = []
        cancelled_n = 0

        for row in list(self._open_orders):
            posted = _parse_iso_ts(str(row.get("posted_at") or ""))
            age = (now - posted) if posted is not None else self.limit_ttl_seconds + 1
            if age < self.limit_ttl_seconds:
                kept.append(row)
                continue

            order_id = str(row.get("order_id") or "")
            dry = bool(row.get("dry_run"))
            wallet = str(row.get("wallet") or "") or None
            title = str(row.get("title") or "")

            live_info: Any = None
            still_open = True
            if not dry and self.enabled:
                try:
                    client = self._client or self.build_client()
                    live_info = client.get_order(order_id)
                    still_open = self._is_order_still_open(live_info)
                except Exception as e:  # noqa: BLE001
                    log.warning("get_order %s failed: %s — will try cancel", order_id[:12], e)
                    still_open = True

            release = self._order_unfilled_notional(row, live_info)

            if dry:
                # Simulated cancel
                if release > 0:
                    self._commit_spend(-release, wallet, persist=False)
                cancelled_n += 1
                log.info(
                    "DRY_RUN CANCEL stale limit %s.. age=%.0fs release=$%.2f | %s",
                    order_id[:12],
                    age,
                    release,
                    title[:50],
                )
                self._append_cancel_fill(
                    {
                        "ts": _utc_now_iso(),
                        "side": "CANCEL",
                        "copy_ok": True,
                        "copy_dry_run": True,
                        "copy_notional": release,
                        "order_id": order_id,
                        "token_id": row.get("token_id"),
                        "wallet": wallet,
                        "title": title,
                        "copy_error": "",
                        "reason": "limit_ttl",
                        "age_seconds": round(age, 1),
                    }
                )
                continue

            if not still_open:
                # Already filled/cancelled elsewhere — drop tracking; if cancelled
                # remotely, release remaining reserved budget.
                status = ""
                if isinstance(live_info, dict):
                    status = str(
                        live_info.get("status")
                        or live_info.get("orderStatus")
                        or live_info.get("state")
                        or ""
                    ).lower()
                if status in ("canceled", "cancelled", "rejected", "failed") and release > 0:
                    self._commit_spend(-release, wallet, persist=True)
                log.info(
                    "drop tracked order %s.. status=%s (no cancel needed)",
                    order_id[:12],
                    status or "closed",
                )
                continue

            # Still open and past TTL → cancel on CLOB
            try:
                from py_clob_client_v2 import OrderPayload

                client = self._client or self.build_client()
                resp = client.cancel_order(OrderPayload(orderID=order_id))
                if release > 0:
                    self._commit_spend(-release, wallet, persist=True)
                cancelled_n += 1
                log.info(
                    "CANCEL stale limit %s.. age=%.0fs release=$%.2f resp=%s | %s",
                    order_id[:12],
                    age,
                    release,
                    resp if not isinstance(resp, dict) else resp.get("status") or "ok",
                    title[:50],
                )
                self._append_cancel_fill(
                    {
                        "ts": _utc_now_iso(),
                        "side": "CANCEL",
                        "copy_ok": True,
                        "copy_dry_run": False,
                        "copy_notional": release,
                        "order_id": order_id,
                        "token_id": row.get("token_id"),
                        "wallet": wallet,
                        "title": title,
                        "copy_error": "",
                        "reason": "limit_ttl",
                        "age_seconds": round(age, 1),
                        "copy_response": resp
                        if isinstance(resp, (dict, str, int, float, bool, type(None)))
                        else str(resp),
                    }
                )
            except Exception as e:  # noqa: BLE001
                log.warning("cancel %s failed: %s — keep tracking", order_id[:12], e)
                kept.append(row)

        if len(kept) != len(self._open_orders) or cancelled_n:
            self._open_orders = kept
            self._save_open_orders()
        return cancelled_n

    @staticmethod
    def _interpret_order_response(resp: Any, requested: float) -> tuple[bool, str, float]:
        """Return (ok, error, filled_notional). Prefer explicit fill evidence."""
        if resp is None:
            return False, "empty_order_response", 0.0
        if isinstance(resp, str):
            low = resp.lower()
            if any(k in low for k in ("error", "reject", "fail", "insufficient")):
                return False, resp[:200], 0.0
            # Bare string without error — treat as opaque success only if non-empty id-like
            if len(resp) >= 8:
                return True, "", requested
            return False, f"opaque_response:{resp[:80]}", 0.0
        if not isinstance(resp, dict):
            return False, f"unexpected_response_type={type(resp).__name__}", 0.0

        err = resp.get("error") or resp.get("errorMsg") or resp.get("message")
        if resp.get("success") is False or str(resp.get("success")).lower() in ("false", "0"):
            return False, str(err or "success=false")[:200], 0.0
        if err and str(resp.get("success")).lower() not in ("true", "1"):
            # error field present without explicit success
            low = str(err).lower()
            if any(k in low for k in ("error", "reject", "fail", "insufficient", "invalid")):
                return False, str(err)[:200], 0.0

        status = str(resp.get("status") or resp.get("orderStatus") or resp.get("state") or "").lower()
        if status in ("rejected", "canceled", "cancelled", "failed", "unmatched"):
            return False, f"order_status={status}", 0.0
        # Resting GTC / open limit is accepted (capital reserved until fill/cancel)
        if status in ("live", "open", "resting", "accepted", "pending", "untriggered"):
            return True, "", requested

        def _as_units(raw: float) -> float:
            # Some CLOB fields are 6-decimal atomic; if absurdly large vs request, scale down.
            if raw > max(requested * 50, 1000):
                return raw / 1_000_000.0
            return raw

        for k in ("takingAmount", "makingAmount", "filledAmount", "size_matched", "matched"):
            if resp.get(k) is not None:
                try:
                    filled = _as_units(float(resp[k]))
                    if filled <= 0:
                        return False, f"zero_fill_{k}", 0.0
                    if k in ("takingAmount", "filledAmount", "makingAmount"):
                        return True, "", round(min(filled, requested * 1.25), 2)
                except (TypeError, ValueError):
                    pass

        if status in ("matched", "filled", "confirmed", "mined"):
            return True, "", requested
        # Accept order id / hash as likely accepted FAK without detailed fill breakdown
        if resp.get("orderID") or resp.get("orderId") or resp.get("id") or resp.get("transactionHash"):
            return True, "", requested
        return False, "no_fill_evidence", 0.0

    def copy_buy(
        self,
        *,
        token_id: str,
        leader_price: float,
        leader_notional: float,
        title: str = "",
        wallet: str | None = None,
    ) -> TradeResult:
        self.refresh_bankroll(force=False)
        whale = self._is_whale_clip(leader_notional, wallet)
        notional, w_budget, w_left = self.calc_copy_notional(leader_notional, wallet)
        price_cap = self._price_cap(leader_price)
        if whale and notional > 0:
            log.info(
                "whale_clip size=$%.2f (pct=%.0f%%) leader=$%.0f | %s",
                notional,
                self.whale_max_notional_pct * 100,
                leader_notional,
                (title or "")[:40],
            )
        if notional <= 0:
            return TradeResult(
                ok=False,
                dry_run=self.dry_run,
                notional=0,
                token_id=token_id,
                price_cap=price_cap,
                error="notional_below_min_or_budget_cap",
                wallet_budget=w_budget,
                wallet_remaining=w_left,
            )
        if not token_id:
            return TradeResult(
                ok=False,
                dry_run=self.dry_run,
                notional=notional,
                token_id="",
                price_cap=price_cap,
                error="missing_token_id",
                wallet_budget=w_budget,
                wallet_remaining=w_left,
            )

        book_ok, book_err, ask = self._ask_ok(token_id, leader_price)
        use_limit_below = False
        if not book_ok:
            if book_err == "book_unavailable":
                return TradeResult(
                    ok=False,
                    dry_run=self.dry_run,
                    notional=notional,
                    token_id=token_id,
                    price_cap=price_cap,
                    error=book_err,
                    response={"ask": ask, "leader_price": leader_price},
                    wallet_budget=w_budget,
                    wallet_remaining=w_left,
                )
            # ask_above_slippage (or similar): rest below leader instead of skipping
            if self.slippage_mode == "limit_below" and str(book_err).startswith(
                "ask_above_slippage"
            ):
                use_limit_below = True
                price_cap = self._price_below_leader(leader_price)
                log.info(
                    "ASK high → LIMIT BELOW %.4f (leader=%.4f ask=%s) | %s",
                    price_cap,
                    leader_price,
                    f"{ask:.4f}" if ask is not None else "?",
                    title[:50],
                )
            else:
                log.info(
                    "SKIP BUY %s | %s | %s",
                    book_err,
                    token_id[:12],
                    title[:50],
                )
                return TradeResult(
                    ok=False,
                    dry_run=self.dry_run,
                    notional=notional,
                    token_id=token_id,
                    price_cap=price_cap,
                    error=book_err,
                    response={"ask": ask, "leader_price": leader_price},
                    wallet_budget=w_budget,
                    wallet_remaining=w_left,
                )

        if self.dry_run or not self.enabled:
            # Simulate caps (wallet + daily) without persisting live spend
            self._commit_spend(notional, wallet, persist=False)
            mode = "LIMIT_BELOW" if use_limit_below else "FAK"
            order_id = ""
            resting = False
            if use_limit_below and self.cancel_unfilled_limits and self.limit_ttl_seconds > 0:
                import uuid

                order_id = f"dry-{uuid.uuid4().hex[:16]}"
                resting = True
                shares = (
                    round(float(notional) / float(price_cap), 4) if price_cap > 0 else 0.0
                )
                self._track_open_order(
                    order_id=order_id,
                    token_id=token_id,
                    wallet=wallet,
                    notional=notional,
                    price=float(price_cap),
                    size=shares,
                    title=title,
                    dry_run=True,
                )
            log.info(
                "DRY_RUN BUY %s $%.2f @%.4f (wallet_bud=$%.0f left=$%.0f day_left=$%.0f) "
                "token=%s.. | %s",
                mode,
                notional,
                price_cap,
                w_budget,
                max(0.0, w_left - notional),
                self.remaining_daily_budget(),
                token_id[:12],
                title[:50],
            )
            return TradeResult(
                ok=True,
                dry_run=True,
                notional=notional,
                token_id=token_id,
                price_cap=price_cap,
                response={
                    "dry_run": True,
                    "wallet_budget": w_budget,
                    "order_style": "limit_below" if use_limit_below else "market_fak",
                    "ask": ask,
                    "leader_price": leader_price,
                    "order_id": order_id,
                },
                wallet_budget=w_budget,
                wallet_remaining=max(0.0, w_left - notional),
                order_id=order_id,
                resting=resting,
            )

        if not self.live_armed():
            return TradeResult(
                ok=False,
                dry_run=False,
                notional=notional,
                token_id=token_id,
                price_cap=price_cap,
                error="live_blocked_set_POLY_LIVE_CONFIRM=YES_and_dry_run=false",
                wallet_budget=w_budget,
                wallet_remaining=w_left,
            )

        try:
            from py_clob_client_v2 import (
                MarketOrderArgs,
                OrderArgs,
                OrderType,
                PartialCreateOrderOptions,
                Side,
            )

            client = self.build_client()
            # Re-check book immediately before posting (signal may have aged)
            book_ok2, book_err2, ask2 = self._ask_ok(token_id, leader_price, client)
            if ask2 is not None:
                ask = ask2
            if not book_ok2:
                if book_err2 == "book_unavailable" and self.require_book:
                    log.info("SKIP LIVE BUY %s | %s", book_err2, title[:50])
                    return TradeResult(
                        ok=False,
                        dry_run=False,
                        notional=notional,
                        token_id=token_id,
                        price_cap=price_cap,
                        error=book_err2,
                        response={"ask": ask, "leader_price": leader_price},
                        wallet_budget=w_budget,
                        wallet_remaining=w_left,
                    )
                if self.slippage_mode == "limit_below" and str(book_err2).startswith(
                    "ask_above_slippage"
                ):
                    use_limit_below = True
                    price_cap = self._price_below_leader(leader_price)
                elif not book_ok2 and self.slippage_mode != "limit_below":
                    log.info("SKIP LIVE BUY %s | %s", book_err2, title[:50])
                    return TradeResult(
                        ok=False,
                        dry_run=False,
                        notional=notional,
                        token_id=token_id,
                        price_cap=price_cap,
                        error=book_err2,
                        response={"ask": ask, "leader_price": leader_price},
                        wallet_budget=w_budget,
                        wallet_remaining=w_left,
                    )
            else:
                # Book improved — prefer immediate FAK at leader+slip
                use_limit_below = False
                price_cap = self._price_cap(leader_price)

            try:
                tick = client.get_tick_size(token_id)
            except Exception:
                tick = "0.01"
            try:
                neg_risk = bool(client.get_neg_risk(token_id))
            except Exception:
                neg_risk = False
            options = PartialCreateOrderOptions(tick_size=str(tick), neg_risk=neg_risk)

            if use_limit_below:
                # Resting GTC buy below leader fill — wait for better price
                limit_px = float(price_cap)
                shares = round(float(notional) / limit_px, 4) if limit_px > 0 else 0.0
                if shares < 0.01:
                    return TradeResult(
                        ok=False,
                        dry_run=False,
                        notional=notional,
                        token_id=token_id,
                        price_cap=limit_px,
                        error="limit_size_too_small",
                        wallet_budget=w_budget,
                        wallet_remaining=w_left,
                    )
                ot = self._resolve_order_type(self.limit_order_type_name, "GTC")
                args = OrderArgs(
                    token_id=str(token_id),
                    price=limit_px,
                    size=float(shares),
                    side=Side.BUY,
                )
                resp = client.create_and_post_order(
                    order_args=args,
                    options=options,
                    order_type=ot,
                )
                ok, err, filled = self._interpret_order_response(resp, notional)
                if not ok:
                    log.warning("LIVE LIMIT BUY rejected: %s resp=%s", err, resp)
                    return TradeResult(
                        ok=False,
                        dry_run=False,
                        notional=notional,
                        token_id=token_id,
                        price_cap=limit_px,
                        response=resp,
                        error=err,
                        wallet_budget=w_budget,
                        wallet_remaining=w_left,
                    )
                self._commit_spend(filled, wallet, persist=True)
                order_id = self._extract_order_id(resp)
                resting = self._response_is_resting(resp)
                if (
                    resting
                    and order_id
                    and self.cancel_unfilled_limits
                    and self.limit_ttl_seconds > 0
                ):
                    self._track_open_order(
                        order_id=order_id,
                        token_id=token_id,
                        wallet=wallet,
                        notional=filled,
                        price=limit_px,
                        size=shares,
                        title=title,
                        dry_run=False,
                    )
                log.info(
                    "LIVE LIMIT BUY $%.2f @%.4f (below leader %.4f) resting=%s day_spent=$%.0f | %s",
                    filled,
                    limit_px,
                    leader_price,
                    resting,
                    self._spent_day,
                    title[:50],
                )
                out_resp = resp if isinstance(resp, dict) else {"raw": resp}
                if isinstance(out_resp, dict):
                    out_resp = {**out_resp, "order_style": "limit_below", "resting": resting}
                return TradeResult(
                    ok=True,
                    dry_run=False,
                    notional=filled,
                    token_id=token_id,
                    price_cap=limit_px,
                    response=out_resp,
                    wallet_budget=w_budget,
                    wallet_remaining=max(0.0, w_left - filled),
                    order_id=order_id,
                    resting=resting,
                )

            ot = OrderType.FAK if self.order_type_name == "FAK" else OrderType.FOK
            if self.order_type_name not in ("FAK", "FOK"):
                ot = self._resolve_order_type(self.order_type_name, "FAK")
            args = MarketOrderArgs(
                token_id=str(token_id),
                amount=float(notional),
                side=Side.BUY,
                price=float(price_cap),
                order_type=ot,
            )
            resp = client.create_and_post_market_order(
                order_args=args,
                options=options,
                order_type=ot,
            )
            ok, err, filled = self._interpret_order_response(resp, notional)
            if not ok:
                log.warning("LIVE order rejected: %s resp=%s", err, resp)
                return TradeResult(
                    ok=False,
                    dry_run=False,
                    notional=notional,
                    token_id=token_id,
                    price_cap=price_cap,
                    response=resp,
                    error=err,
                    wallet_budget=w_budget,
                    wallet_remaining=w_left,
                )

            self._commit_spend(filled, wallet, persist=True)
            log.info(
                "LIVE BUY $%.2f (wallet_bud=$%.0f day_spent=$%.0f) cap=%.3f | %s",
                filled,
                w_budget,
                self._spent_day,
                price_cap,
                title[:50],
            )
            return TradeResult(
                ok=True,
                dry_run=False,
                notional=filled,
                token_id=token_id,
                price_cap=price_cap,
                response=resp,
                wallet_budget=w_budget,
                wallet_remaining=max(0.0, w_left - filled),
            )
        except Exception as e:  # noqa: BLE001
            log.exception("order failed: %s", e)
            return TradeResult(
                ok=False,
                dry_run=False,
                notional=notional,
                token_id=token_id,
                price_cap=price_cap,
                error=self._format_order_error(e),
                wallet_budget=w_budget,
                wallet_remaining=w_left,
            )

    def copy_sell(
        self,
        *,
        token_id: str,
        leader_price: float,
        leader_size: float,
        title: str = "",
        wallet: str | None = None,
    ) -> TradeResult:
        """Mirror a leader SELL: sell min(our shares, leader_size * copy_ratio)."""
        price_floor = self._price_floor(leader_price)
        if not token_id:
            return TradeResult(
                ok=False,
                dry_run=self.dry_run,
                notional=0,
                token_id="",
                price_cap=price_floor,
                error="missing_token_id",
            )
        want = max(0.0, float(leader_size) * self.copy_ratio)
        # Always cap by what we hold; never force full exit on a partial leader sell.
        if self.dry_run or not self.enabled:
            shares = want
            our_size = want
        else:
            our_size = self._our_token_size(token_id)
            shares = min(our_size, want)
        if shares < 0.01:
            return TradeResult(
                ok=False,
                dry_run=self.dry_run,
                notional=0,
                token_id=token_id,
                price_cap=price_floor,
                error="no_position_or_dust",
                wallet_remaining=our_size,
            )
        notional_est = round(shares * float(leader_price), 2)

        book_ok, book_err, bid = self._bid_ok(token_id, leader_price)
        if not book_ok:
            log.info("SKIP SELL %s | %s | %s", book_err, token_id[:12], title[:50])
            return TradeResult(
                ok=False,
                dry_run=self.dry_run,
                notional=notional_est,
                token_id=token_id,
                price_cap=price_floor,
                error=book_err,
                response={"bid": bid, "leader_price": leader_price},
                wallet_remaining=our_size,
            )

        if self.dry_run or not self.enabled:
            # Credit simulated spend so subsequent dry buys see freed capital
            self._commit_spend(-notional_est, wallet, persist=False)
            log.info(
                "DRY_RUN SELL %.4f sh ~$%.2f floor=%.3f token=%s.. | %s",
                shares,
                notional_est,
                price_floor,
                token_id[:12],
                title[:50],
            )
            return TradeResult(
                ok=True,
                dry_run=True,
                notional=notional_est,
                token_id=token_id,
                price_cap=price_floor,
                response={"dry_run": True, "shares": shares, "side": "SELL"},
                wallet_remaining=max(0.0, our_size - shares),
            )

        if not self.live_armed():
            return TradeResult(
                ok=False,
                dry_run=False,
                notional=notional_est,
                token_id=token_id,
                price_cap=price_floor,
                error="live_blocked_set_POLY_LIVE_CONFIRM=YES_and_dry_run=false",
                wallet_remaining=our_size,
            )

        try:
            from py_clob_client_v2 import (
                MarketOrderArgs,
                OrderType,
                PartialCreateOrderOptions,
                Side,
            )

            client = self.build_client()
            book_ok, book_err, bid = self._bid_ok(token_id, leader_price, client)
            if not book_ok:
                log.info("SKIP LIVE SELL %s | %s", book_err, title[:50])
                return TradeResult(
                    ok=False,
                    dry_run=False,
                    notional=notional_est,
                    token_id=token_id,
                    price_cap=price_floor,
                    error=book_err,
                    response={"bid": bid, "leader_price": leader_price},
                    wallet_remaining=our_size,
                )
            try:
                tick = client.get_tick_size(token_id)
            except Exception:
                tick = "0.01"
            try:
                neg_risk = bool(client.get_neg_risk(token_id))
            except Exception:
                neg_risk = False

            ot = OrderType.FAK if self.order_type_name == "FAK" else OrderType.FOK
            args = MarketOrderArgs(
                token_id=str(token_id),
                amount=float(shares),  # SELL: shares
                side=Side.SELL,
                price=float(price_floor),
                order_type=ot,
            )
            options = PartialCreateOrderOptions(tick_size=str(tick), neg_risk=neg_risk)
            resp = client.create_and_post_market_order(
                order_args=args,
                options=options,
                order_type=ot,
            )
            ok, err, filled = self._interpret_order_response(resp, notional_est)
            if not ok:
                log.warning("LIVE SELL rejected: %s resp=%s", err, resp)
                return TradeResult(
                    ok=False,
                    dry_run=False,
                    notional=notional_est,
                    token_id=token_id,
                    price_cap=price_floor,
                    response=resp,
                    error=err,
                    wallet_remaining=our_size,
                )

            # Credit spend so accounting stays coherent if not using live cash pool
            self._commit_spend(-filled, wallet, persist=True)
            log.info(
                "LIVE SELL ~$%.2f (%.4f sh) floor=%.3f | %s",
                filled,
                shares,
                price_floor,
                title[:50],
            )
            return TradeResult(
                ok=True,
                dry_run=False,
                notional=filled,
                token_id=token_id,
                price_cap=price_floor,
                response=resp,
                wallet_remaining=max(0.0, our_size - shares),
            )
        except Exception as e:  # noqa: BLE001
            log.exception("sell failed: %s", e)
            return TradeResult(
                ok=False,
                dry_run=False,
                notional=notional_est,
                token_id=token_id,
                price_cap=price_floor,
                error=self._format_order_error(e),
                wallet_remaining=our_size,
            )


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    try:
        from dotenv import load_dotenv as _load

        _load(path, override=False)
    except ImportError:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
