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
        self.daily_max_notional = float(trading_cfg.get("daily_max_notional") or 0)
        self.require_live_confirm = bool(trading_cfg.get("require_live_confirm", True))
        # Skip BUY if best ask > leader_price + slippage (stale signal protection)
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
        self.daily_max_pct = float(trading_cfg.get("daily_max_pct") or 0)
        self.compound_refresh_seconds = float(trading_cfg.get("compound_refresh_seconds", 300))
        self._last_equity_refresh = 0.0
        self._last_equity: float | None = None
        self._equity_source = "config"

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

        self._spent_day = 0.0
        self._spent_day_key = _utc_day()
        self._wallet_spent: dict[str, float] = {}
        self._sim_spent_day = 0.0  # dry-run only; never persisted
        self._client = None
        self._alloc: dict[str, WalletAllocation] = {}
        self._plan: dict[str, Any] = {}

        env_file = trading_cfg.get("env_file") or ".env"
        load_dotenv(root / env_file)
        self._load_or_rebuild_spend()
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
            cash = self._fetch_collateral_balance()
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
        """Portfolio mark (cash + positions) via public Data API."""
        funder = os.getenv("POLY_FUNDER_ADDRESS") or os.getenv("FUNDER") or ""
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

    def _fetch_collateral_balance(self) -> float | None:
        """CLOB USDC collateral (requires authenticated client)."""
        try:
            client = self._client or (self.build_client() if self.enabled else None)
            if client is None:
                return None
            from py_clob_client_v2 import AssetType, BalanceAllowanceParams

            resp = client.get_balance_allowance(
                BalanceAllowanceParams(asset_type=AssetType.COLLATERAL)
            )
            if isinstance(resp, dict):
                bal = resp.get("balance")
                if bal is None:
                    bal = resp.get("balanceAllowance") or resp.get("available")
                if bal is not None:
                    # CLOB returns USDC in 6-decimal atomic units
                    return float(bal) / 1_000_000.0
        except Exception as e:  # noqa: BLE001
            log.warning("collateral fetch failed: %s", e)
        return None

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
            equity = self._fetch_collateral_balance()
            source = "collateral"
            if equity is None:
                equity = self._last_equity if self._last_equity is not None else self.bankroll_base
                source = "cached_or_base"
        else:
            # default: equity (portfolio value) — best for 复利 with open positions
            equity = self._fetch_portfolio_equity()
            source = "equity"
            if equity is None:
                # fallback collateral then cache/base
                equity = self._fetch_collateral_balance()
                source = "collateral_fallback" if equity is not None else "cached_or_base"
                if equity is None:
                    equity = self._last_equity if self._last_equity is not None else self.bankroll_base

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

        funder = os.getenv("POLY_FUNDER_ADDRESS") or os.getenv("FUNDER") or ""
        sig_type = int(os.getenv("POLY_SIGNATURE_TYPE", "3"))
        host = os.getenv("CLOB_HOST", "https://clob.polymarket.com")
        chain_id = int(os.getenv("CHAIN_ID", "137"))

        kwargs: dict[str, Any] = {
            "host": host,
            "key": pk,
            "chain_id": chain_id,
            "signature_type": sig_type,
        }
        if funder:
            kwargs["funder"] = funder

        client = ClobClient(**kwargs)

        api_key = os.getenv("POLY_API_KEY") or os.getenv("CLOB_API_KEY")
        api_secret = os.getenv("POLY_API_SECRET") or os.getenv("CLOB_SECRET")
        api_pass = os.getenv("POLY_API_PASSPHRASE") or os.getenv("CLOB_PASS_PHRASE")

        if api_key and api_secret and api_pass:
            client.set_api_creds(
                ApiCreds(api_key=api_key, api_secret=api_secret, api_passphrase=api_pass)
            )
        else:
            creds = client.create_or_derive_api_key()
            client.set_api_creds(creds)
            log.info("derived CLOB API creds from private key")

        self._client = client
        log.info(
            "CLOB client ready dry_run=%s live_armed=%s sig_type=%s funder=%s bankroll=$%.0f",
            self.dry_run,
            self.live_armed(),
            sig_type,
            (funder[:10] + "...") if funder else "(none)",
            self.bankroll,
        )
        return client

    def calc_copy_notional(
        self,
        leader_notional: float,
        wallet: str | None = None,
    ) -> tuple[float, float, float]:
        """Return (notional, wallet_budget, wallet_remaining).

        size_mode=bankroll (default): ignore leader $, use our allocation /
        per-trade cap. size_mode=leader: leader_notional × copy_ratio.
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

        if self.size_mode == "leader":
            raw = float(leader_notional) * self.copy_ratio
        else:
            # Our capital only: one trade = per-trade max (or remaining budget)
            if self.max_notional > 0:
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
        """BUY limit price. Uses leader + slippage (cents); floor 1¢ slip if unset."""
        slip = self.max_slippage if self.max_slippage > 0 else 0.03
        cap = min(0.99, max(0.01, leader_price + slip))
        return round(cap, 4)

    def _price_floor(self, leader_price: float) -> float:
        """SELL limit price."""
        slip = self.max_slippage if self.max_slippage > 0 else 0.03
        floor = max(0.01, min(0.99, leader_price - slip))
        return round(floor, 4)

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
        notional, w_budget, w_left = self.calc_copy_notional(leader_notional, wallet)
        price_cap = self._price_cap(leader_price)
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
        if not book_ok:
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
            log.info(
                "DRY_RUN BUY $%.2f (wallet_bud=$%.0f left=$%.0f day_left=$%.0f) token=%s.. | %s",
                notional,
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
                response={"dry_run": True, "wallet_budget": w_budget},
                wallet_budget=w_budget,
                wallet_remaining=max(0.0, w_left - notional),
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
                OrderType,
                PartialCreateOrderOptions,
                Side,
            )

            client = self.build_client()
            # Re-check book immediately before posting (signal may have aged)
            book_ok, book_err, ask = self._ask_ok(token_id, leader_price, client)
            if not book_ok:
                log.info("SKIP LIVE BUY %s | %s", book_err, title[:50])
                return TradeResult(
                    ok=False,
                    dry_run=False,
                    notional=notional,
                    token_id=token_id,
                    price_cap=price_cap,
                    error=book_err,
                    response={"ask": ask, "leader_price": leader_price},
                    wallet_budget=w_budget,
                    wallet_remaining=w_left,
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
                amount=float(notional),
                side=Side.BUY,
                price=float(price_cap),
                order_type=ot,
            )
            options = PartialCreateOrderOptions(tick_size=str(tick), neg_risk=neg_risk)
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
                error=str(e),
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
                error=str(e),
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
