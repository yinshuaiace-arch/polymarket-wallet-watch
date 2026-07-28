#!/usr/bin/env python3
"""Follow-set rotator for Polymarket copy wallets (VPS-ready).

- Polls DAY / WEEK / MONTH leaderboards
- Scores candidates (reuses watch_wallets.py)
- Follows ALL wallets labeled 优先跟; if fewer than min_follow_slots,
  fills from 可跟 (best perf first)
- Keeps incumbents that still have open copy exposure (our unclosed positions)
- Optional: poll active wallets for large BUY signals / live copy

Usage:
  python3 daily_rotate.py --once
  python3 daily_rotate.py --daemon
  python3 daily_rotate.py --once --config config.json
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from watch_wallets import (  # noqa: E402
    WalletScore,
    analyze_trades,
    collect_candidates,
    http_get_json,
    score_wallet,
    DATA_API,
)
from trader import LiveTrader  # noqa: E402

log = logging.getLogger("daily_rotate")


DEFAULT_CONFIG: dict[str, Any] = {
    # Follow all 优先跟; if fewer than this, top up from 可跟
    "min_follow_slots": 5,
    # Legacy alias (ignored if min_follow_slots set)
    "slots": 5,
    # Force drop if idle longer than this (hours) — sports desks go cold fast
    "max_idle_hours": 12,
    # How often to re-score day/week/month boards and rebuild follow set
    "rotate_interval_hours": 6,
    # Force drop if style is market-making
    "drop_mm": True,
    "day_n": 30,
    "week_n": 50,
    "month_n": 30,
    # Primary / fill labels for the follow set
    "primary_copy": "优先跟",
    "fill_copy": "可跟",
    # Also allow 观察 if day/week pnl strong enough (legacy; unused by default rotator)
    "eligible_copy": ["优先跟", "可跟"],
    "observe_min_week_pnl": 25000,
    # Keep previous follow wallets that still have open copy positions on our funder
    "keep_open_position_wallets": True,
    "open_position_min_value": 0.5,
    "open_position_min_size": 0.01,
    # Legacy: only used if rotate_interval_hours <= 0 (align to this UTC hour daily)
    "run_hour_utc": 1,
    "signal_poll_seconds": 2,
    "signal_trade_limit": 25,
    "signal_min_notional": 100,
    # Same leader wallet + market: copy BUY at most N times (scale-in protection)
    "max_copies_per_market": 3,
    "state_path": "state/active_wallets.json",
    "history_path": "state/rotation_history.jsonl",
    "signals_path": "out/signals.jsonl",
    "fills_path": "out/fills.jsonl",
    "seen_path": "state/seen_trades.json",
    "snapshot_path": "out/last_rotation.json",
    "log_path": "out/rotate.log",
    "data_api_base": "https://data-api.polymarket.com",
    # P0 scoring: prefer copyability (ROI/style/activity) over raw PnL
    "scoring": {
        "w_day_pnl": 0.35,
        "w_week_pnl": 0.25,
        "w_day_roi": 1800,
        "w_week_roi": 3200,
        "w_style_dir": 25000,
        "w_style_mix": 8000,
        "w_activity_hot": 20000,
        "w_activity_warm": 8000,
        "w_med_notional": 80,
        "w_focus": 12000,
        "w_base_score": 2500,
        "pnl_soft_cap": 80000,
        "feedback_min_samples": 5,
        "feedback_fail_penalty": 160000,
        "feedback_success_bonus": 12000,
    },
    "trading": {
        "enabled": False,
        "dry_run": True,
        "env_file": ".env",
        # 100U bankroll dynamic sizing (leader trade = signal only)
        "bankroll": 100,
        "bankroll_mode": "equity",
        "bankroll_min": 0,
        "bankroll_max": 0,
        "size_mode": "bankroll",
        "max_notional_pct": 0.05,
        "daily_max_pct": 0,
        "compound_refresh_seconds": 300,
        "reserve_pct": 0.15,
        "dynamic_sizing": True,
        "wallet_budget_cap": True,
        "primary_weight": 1.6,
        "fill_weight": 1.0,
        "per_wallet_max_pct": 0.40,
        "weight_by_perf": True,
        "require_live_confirm": True,
        "spend_state_path": "state/spend_state.json",
        "fills_path": "out/fills.jsonl",
        "copy_ratio": 1.0,
        "min_notional_per_trade": 1,
        "max_notional_per_trade": 0,
        "daily_max_notional": 0,
        "max_slippage_cents": 3,
        "slippage_mode": "limit_below",
        "undercut_cents": 1,
        "limit_ttl_seconds": 300,
        "cancel_unfilled_limits": True,
        "open_orders_path": "state/open_orders.json",
        "check_book": True,
        "require_book": False,
        "order_type": "FAK",
        "limit_order_type": "GTC",
        "copy_sells": True,
    },
}


def load_config(path: Path | None) -> dict[str, Any]:
    cfg = deepcopy(DEFAULT_CONFIG)
    if path and path.exists():
        user = json.loads(path.read_text(encoding="utf-8"))
        cfg.update(user)
    return cfg


def setup_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(log_path, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
        force=True,
    )


def soft_cap(x: float, cap: float) -> float:
    """Diminishing returns above cap (keeps whales from dominating)."""
    if x <= 0:
        return x
    if x <= cap:
        return x
    return cap + (x - cap) ** 0.5 * (cap ** 0.5) * 0.25


def load_copy_feedback(path: Path, lookback: int = 400) -> dict[str, dict[str, Any]]:
    """Aggregate recent copy attempts from fills.jsonl keyed by wallet lower."""
    if not path.exists():
        return {}
    rows: list[dict[str, Any]] = []
    try:
        with path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    except OSError:
        return {}

    rows = rows[-lookback:]
    agg: dict[str, dict[str, Any]] = {}
    for r in rows:
        w = str(r.get("wallet") or "").lower()
        if not w:
            continue
        a = agg.setdefault(
            w,
            {
                "attempts": 0,
                "ok": 0,
                "fail": 0,
                "dry_run_ok": 0,
                "live_ok": 0,
                "errors": {},
            },
        )
        # Only live fills drive rotation feedback (dry_run success is not real edge)
        if r.get("copy_dry_run"):
            if r.get("copy_ok"):
                a["dry_run_ok"] += 1
            continue
        a["attempts"] += 1
        if r.get("copy_ok"):
            a["ok"] += 1
            a["live_ok"] += 1
        else:
            a["fail"] += 1
            err = str(r.get("copy_error") or "unknown")[:80]
            a["errors"][err] = a["errors"].get(err, 0) + 1

    for a in agg.values():
        n = a["attempts"] or 1
        a["success_rate"] = a["ok"] / n
        a["fail_rate"] = a["fail"] / n
    return agg


def performance_key(
    s: WalletScore,
    cfg: dict[str, Any],
    feedback: dict[str, dict[str, Any]] | None = None,
) -> float:
    """Higher = more worth keeping / following (P0: ROI + copyability > raw PnL)."""
    sc = dict(DEFAULT_CONFIG.get("scoring") or {})
    sc.update(cfg.get("scoring") or {})

    week = float(s.week_pnl or 0)
    day = float(s.day_pnl or 0)
    base = float(s.score or 0)
    hours = s.hours_since_trade
    med = float(s.med_notional or 0)
    markets = int(s.markets or 0)
    pnl_cap = float(sc.get("pnl_soft_cap", 80000))

    # 1) Efficiency first — require week>0 and month>=0 for rotation worth
    key = 0.0
    month = float(s.month_pnl or 0)
    if week <= 0:
        key -= 180000  # never prefer wallets without confirmed positive week PnL
    if month < 0:
        key -= 180000  # never prefer wallets with negative month PnL
    if s.week_roi is not None and s.week_roi > 0:
        # sweet spot ~5–40%; extreme ROI often fluke / vol=0 artifacts
        wr = min(max(s.week_roi, 0), 50)
        key += wr * float(sc["w_week_roi"])
        if s.week_roi > 80:
            key -= (s.week_roi - 80) * 200  # reject absurd ROI
    if s.day_roi is not None and s.day_roi > 0:
        dr = min(max(s.day_roi, 0), 60)
        key += dr * float(sc["w_day_roi"])
        if s.day_roi > 120:
            key -= (s.day_roi - 120) * 150

    # 2) Soft-capped PnL (still matters, but whales don't auto-win)
    key += soft_cap(max(day, 0), pnl_cap) * float(sc["w_day_pnl"])
    key += soft_cap(max(week, 0), pnl_cap * 1.5) * float(sc["w_week_pnl"])
    if day < 0:
        key -= min(abs(day), 50000) * 0.2

    # 3) Style / concentration (copyability)
    if s.style == "偏方向":
        key += float(sc["w_style_dir"])
    elif s.style == "混合":
        key += float(sc["w_style_mix"])
    elif s.style == "做市/高频":
        key -= 150000

    if med >= 40:
        key += min(med, 500) * float(sc["w_med_notional"])
    elif 0 < med < 15:
        key -= 15000  # micro-fills hard to copy

    large_pct = float(getattr(s, "large_fill_pct", 0) or 0)
    key += min(large_pct, 0.7) * 35000
    if large_pct < 0.08 and med < 30:
        key -= 12000

    buy_ratio = float(getattr(s, "buy_ratio", 0) or 0)
    if buy_ratio >= 0.85:
        key += 6000
    elif 0 < buy_ratio < 0.55:
        key -= 8000

    if markets and markets <= 6:
        key += float(sc["w_focus"])
    elif markets >= 15:
        key -= 10000

    # Month-only less actionable for live copy
    if "month" in (s.source or "") and "day" not in s.source and "week" not in s.source:
        key -= 18000

    # 4) Recency
    if hours is None:
        key -= 25000
    else:
        max_idle = float(cfg["max_idle_hours"])
        soft = max(2.0, max_idle * 0.5)
        if hours <= 3:
            key += float(sc["w_activity_hot"])
        elif hours <= 8:
            key += float(sc["w_activity_warm"])
        if hours > soft:
            key -= (hours - soft) * 600
        if hours > max_idle:
            key -= 80000

    # 5) Label gates
    if s.copy == "勿盲跟":
        key -= 200000
    elif s.copy == "休眠":
        key -= 100000
    elif s.copy == "观察":
        key -= 8000
    elif s.copy == "优先跟":
        key += 10000

    # 6) Upstream composite (smaller weight than before)
    key += base * float(sc["w_base_score"])

    # 7) Copy-feedback loop from fills.jsonl
    fb = (feedback or {}).get(s.wallet.lower())
    if fb and fb.get("attempts", 0) >= int(sc.get("feedback_min_samples", 5)):
        sr = float(fb.get("success_rate") or 0)
        fr = float(fb.get("fail_rate") or 0)
        # Strong penalty when most copy attempts fail (slippage / thin book)
        if fr >= 0.5:
            key -= float(sc["feedback_fail_penalty"]) * fr
            key -= 25000  # flat kick when majority fails
        elif sr >= 0.7:
            key += float(sc["feedback_success_bonus"]) * sr
        key += (sr - 0.5) * 25000

    return key


def is_force_drop(s: WalletScore | None, cfg: dict[str, Any]) -> bool:
    if s is None:
        return True
    if cfg.get("drop_mm") and s.style == "做市/高频":
        return True
    if s.copy == "勿盲跟":
        return True
    hours = s.hours_since_trade
    if hours is not None and hours > float(cfg["max_idle_hours"]):
        return True
    return False


def is_eligible_new(s: WalletScore, cfg: dict[str, Any]) -> bool:
    # Absolute floor: week > 0 and month not negative
    if (s.week_pnl or 0) <= 0:
        return False
    if s.month_pnl is None or s.month_pnl < 0:
        return False
    if s.copy in cfg["eligible_copy"]:
        return True
    if s.copy == "观察" and (s.week_pnl or 0) >= float(cfg["observe_min_week_pnl"]):
        if s.style != "做市/高频":
            return True
    return False


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "updated_at": None,
            "active": [],
            "last_candidates": [],
        }
    return json.loads(path.read_text(encoding="utf-8"))


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def score_map(scores: list[WalletScore]) -> dict[str, WalletScore]:
    return {s.wallet.lower(): s for s in scores}


def ensure_scored(
    wallet: str,
    name: str,
    scored: dict[str, WalletScore],
    day_ix: dict[str, Any],
    week_ix: dict[str, Any],
    month_ix: dict[str, Any],
) -> WalletScore | None:
    w = wallet.lower()
    if w in scored:
        return scored[w]
    # Active wallet may have fallen off boards — still analyze
    try:
        trades = analyze_trades(wallet)
        s = score_wallet(
            name=name or wallet[:12],
            wallet=wallet,
            note="incumbent",
            sources={"incumbent"},
            day=day_ix.get(w),
            week=week_ix.get(w),
            month=month_ix.get(w),
            trades=trades,
            on_month=w in month_ix,
        )
        scored[w] = s
        return s
    except Exception as e:  # noqa: BLE001
        log.warning("failed to score incumbent %s: %s", wallet, e)
        return None


def _min_follow_slots(cfg: dict[str, Any]) -> int:
    if cfg.get("min_follow_slots") is not None:
        return max(1, int(cfg["min_follow_slots"]))
    return max(1, int(cfg.get("slots") or 5))


def _funder_address(cfg: dict[str, Any]) -> str:
    from trader import load_dotenv
    import os

    env_file = ((cfg.get("trading") or {}).get("env_file")) or ".env"
    load_dotenv(ROOT / env_file)
    return (os.getenv("POLY_FUNDER_ADDRESS") or os.getenv("FUNDER") or "").strip()


def fetch_our_open_tokens(
    funder: str,
    *,
    min_value: float = 0.5,
    min_size: float = 0.01,
) -> dict[str, dict[str, Any]]:
    """token_id -> position meta for our funder wallet."""
    if not funder:
        return {}
    try:
        rows = http_get_json(
            f"{DATA_API}/positions?user={funder}&sizeThreshold={min_size}&limit=500"
        )
    except Exception as e:  # noqa: BLE001
        log.warning("fetch our positions failed: %s", e)
        return {}
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for p in rows:
        token = str(p.get("asset") or "")
        if not token:
            continue
        size = float(p.get("size") or 0)
        value = float(p.get("currentValue") or 0)
        if size <= 0:
            continue
        if value < min_value and size < min_size:
            continue
        out[token] = {
            "size": size,
            "current_value": value,
            "title": p.get("title") or "",
            "outcome": p.get("outcome") or "",
        }
    return out


def load_copy_token_map(
    fills_path: Path,
    *,
    include_dry_run: bool = True,
    lookback: int = 8000,
) -> dict[str, set[str]]:
    """leader_wallet -> set(token_id) still open from copy fills (BUY add / SELL remove)."""
    if not fills_path.exists():
        return {}
    try:
        lines = fills_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    mapping: dict[str, set[str]] = {}
    for line in lines[-lookback:]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not row.get("copy_ok"):
            continue
        if row.get("copy_dry_run") and not include_dry_run:
            continue
        w = str(row.get("wallet") or "").lower()
        token = str(row.get("token_id") or row.get("asset") or "")
        if not w or not token:
            continue
        side = str(row.get("side") or "BUY").upper()
        if side == "BUY":
            mapping.setdefault(w, set()).add(token)
        elif side == "SELL":
            s = mapping.get(w)
            if s and token in s:
                s.discard(token)
                if not s:
                    mapping.pop(w, None)
    return mapping


def wallets_with_open_copy_exposure(
    cfg: dict[str, Any],
    current_active: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Incumbents that still have open positions we opened by copying them."""
    if not cfg.get("keep_open_position_wallets", True):
        return {}
    funder = _funder_address(cfg)
    if not funder:
        log.info("keep_open_position_wallets: no POLY_FUNDER_ADDRESS — skip sticky keep")
        return {}

    min_value = float(cfg.get("open_position_min_value", 0.5))
    min_size = float(cfg.get("open_position_min_size", 0.01))
    open_tokens = fetch_our_open_tokens(funder, min_value=min_value, min_size=min_size)
    if not open_tokens:
        return {}

    fills_path = ROOT / cfg.get("fills_path", "out/fills.jsonl")
    copy_map = load_copy_token_map(fills_path, include_dry_run=True)
    active_w = {str(r.get("wallet") or "").lower() for r in current_active if r.get("wallet")}

    sticky: dict[str, dict[str, Any]] = {}
    for w in active_w:
        tokens = copy_map.get(w) or set()
        held = [t for t in tokens if t in open_tokens]
        if not held:
            continue
        value = sum(float(open_tokens[t]["current_value"]) for t in held)
        titles = [str(open_tokens[t].get("title") or "")[:40] for t in held[:3]]
        sticky[w] = {
            "tokens": held,
            "n_tokens": len(held),
            "open_value": round(value, 2),
            "titles": titles,
        }
    if sticky:
        log.info(
            "sticky open-exposure wallets=%d total_value~$%.2f | %s",
            len(sticky),
            sum(v["open_value"] for v in sticky.values()),
            ", ".join(f"{k[:8]}…${v['open_value']:.0f}" for k, v in list(sticky.items())[:6]),
        )
    return sticky


def rotate_wallets(
    scores: list[WalletScore],
    state: dict[str, Any],
    cfg: dict[str, Any],
    day_ix: dict[str, Any],
    week_ix: dict[str, Any],
    month_ix: dict[str, Any],
    feedback: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Rebuild follow set: all 优先跟, top up from 可跟 to min_follow_slots."""
    min_n = _min_follow_slots(cfg)
    primary_label = str(cfg.get("primary_copy") or "优先跟")
    fill_label = str(cfg.get("fill_copy") or "可跟")
    scored = score_map(scores)
    fb = feedback or {}
    current_raw: list[dict[str, Any]] = list(state.get("active") or [])
    sticky = wallets_with_open_copy_exposure(cfg, current_raw)

    def perf(s: WalletScore) -> float:
        return performance_key(s, cfg, fb)

    def ok_floor(s: WalletScore) -> bool:
        if (s.week_pnl or 0) <= 0:
            return False
        if s.month_pnl is None or s.month_pnl < 0:
            return False
        return not is_force_drop(s, cfg)

    primary = sorted(
        [s for s in scores if s.copy == primary_label and ok_floor(s) and perf(s) > 0],
        key=perf,
        reverse=True,
    )
    fillers = sorted(
        [s for s in scores if s.copy == fill_label and ok_floor(s) and perf(s) > 0],
        key=perf,
        reverse=True,
    )

    decisions: list[dict[str, Any]] = []
    result: list[WalletScore] = []
    used: set[str] = set()
    sticky_flags: dict[str, dict[str, Any]] = {}

    for s in primary:
        w = s.wallet.lower()
        if w in used:
            continue
        result.append(s)
        used.add(w)
        decisions.append(
            {
                "action": "take_primary",
                "wallet": s.wallet,
                "name": s.name,
                "copy": s.copy,
                "reason": f"all_{primary_label}",
                "perf": perf(s),
            }
        )

    if len(result) < min_n:
        for s in fillers:
            if len(result) >= min_n:
                break
            w = s.wallet.lower()
            if w in used:
                continue
            result.append(s)
            used.add(w)
            decisions.append(
                {
                    "action": "fill_from_secondary",
                    "wallet": s.wallet,
                    "name": s.name,
                    "copy": s.copy,
                    "reason": f"top_up_to_{min_n}_from_{fill_label}",
                    "perf": perf(s),
                }
            )

    # Keep incumbents with unclosed copy positions even if off the new shortlist
    for row in current_raw:
        w = str(row.get("wallet") or "").lower()
        if not w:
            continue
        if w in used:
            if w in sticky:
                sticky_flags[w] = sticky[w]
            continue
        if w not in sticky:
            continue
        s = ensure_scored(
            row["wallet"],
            row.get("name") or "",
            scored,
            day_ix,
            week_ix,
            month_ix,
        )
        if s is None:
            s = WalletScore(
                name=str(row.get("name") or w[:12]),
                wallet=str(row["wallet"]),
                source=str(row.get("source") or "sticky"),
                copy=str(row.get("copy") or "观察"),
                score=float(row.get("score") or 0),
                style=str(row.get("style") or "未知"),
                profile=str(
                    row.get("profile")
                    or f"https://polymarket.com/profile/{row['wallet']}"
                ),
                week_pnl=float(row.get("week_pnl") or 0),
                month_pnl=float(row.get("month_pnl") or 0),
                day_pnl=float(row.get("day_pnl") or 0),
                hours_since_trade=row.get("hours_since_trade"),
                last_trade_utc=str(row.get("last_trade_utc") or ""),
                top_titles=list(row.get("top_titles") or []),
            )
            scored[w] = s
        result.append(s)
        used.add(w)
        sticky_flags[w] = sticky[w]
        decisions.append(
            {
                "action": "keep_sticky_open",
                "wallet": s.wallet,
                "name": s.name,
                "reason": "unclosed_copy_positions",
                "open_value": sticky[w]["open_value"],
                "n_tokens": sticky[w]["n_tokens"],
                "titles": sticky[w]["titles"],
            }
        )

    # Dropped previous actives that are no longer in the set
    now_set = {r.wallet.lower() for r in result}
    for row in current_raw:
        w = str(row.get("wallet") or "").lower()
        if w and w not in now_set:
            decisions.append(
                {
                    "action": "drop_previous",
                    "wallet": row.get("wallet"),
                    "name": row.get("name"),
                    "reason": "not_in_rebuilt_follow_set",
                }
            )

    result.sort(key=perf, reverse=True)

    active_rows = []
    for s in result:
        w = s.wallet.lower()
        row_out: dict[str, Any] = {
            "name": s.name,
            "wallet": s.wallet,
            "profile": s.profile,
            "copy": s.copy,
            "style": s.style,
            "score": s.score,
            "perf": round(perf(s), 2),
            "day_pnl": s.day_pnl,
            "week_pnl": s.week_pnl,
            "month_pnl": s.month_pnl,
            "day_roi": s.day_roi,
            "week_roi": s.week_roi,
            "hours_since_trade": s.hours_since_trade,
            "last_trade_utc": s.last_trade_utc,
            "day_rank": s.day_rank,
            "week_rank": s.week_rank,
            "month_rank": s.month_rank,
            "top_titles": s.top_titles[:3],
            "selected_at": datetime.now(tz=timezone.utc).isoformat(),
            "copy_feedback": (
                {
                    "attempts": fb.get(w, {}).get("attempts", 0),
                    "success_rate": fb.get(w, {}).get("success_rate"),
                }
                if w in fb
                else None
            ),
        }
        if w in sticky_flags:
            row_out["sticky_open"] = True
            row_out["sticky_open_value"] = sticky_flags[w]["open_value"]
            row_out["sticky_tokens"] = sticky_flags[w]["n_tokens"]
            row_out["sticky_titles"] = sticky_flags[w]["titles"]
        active_rows.append(row_out)

    prev = [r["wallet"].lower() for r in current_raw]
    now = [r["wallet"].lower() for r in active_rows]
    changed = prev != now

    if not changed:
        decisions.append(
            {
                "action": "keep_all",
                "reason": "follow_set_unchanged",
                "active": now,
                "n_primary": sum(1 for s in result if s.copy == primary_label),
                "n_fill": sum(1 for s in result if s.copy == fill_label),
                "n_sticky": len(sticky_flags),
            }
        )
    else:
        decisions.append(
            {
                "action": "rebuild_summary",
                "reason": f"follow_all_{primary_label}_fill_{fill_label}_to_{min_n}",
                "n_primary": sum(1 for s in result if s.copy == primary_label),
                "n_fill": sum(1 for s in result if s.copy == fill_label),
                "n_sticky": len(sticky_flags),
                "n_total": len(result),
                "active": now,
            }
        )

    return active_rows, decisions, changed


def run_rotation(cfg: dict[str, Any]) -> dict[str, Any]:
    state_path = ROOT / cfg["state_path"]
    history_path = ROOT / cfg["history_path"]
    snapshot_path = ROOT / cfg["snapshot_path"]

    log.info("collecting candidates from day/week/month boards ...")
    scores, meta = collect_candidates(
        day_n=int(cfg["day_n"]),
        week_n=int(cfg["week_n"]),
        month_n=int(cfg["month_n"]),
    )
    day_ix = meta.pop("day_ix", {})
    week_ix = meta.pop("week_ix", {})
    month_ix = meta.pop("month_ix", {})

    state = load_state(state_path)
    feedback = load_copy_feedback(ROOT / cfg.get("fills_path", "out/fills.jsonl"))
    if feedback:
        log.info("copy feedback wallets=%s", len(feedback))
    active, decisions, changed = rotate_wallets(
        scores, state, cfg, day_ix, week_ix, month_ix, feedback=feedback
    )

    now = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    new_state = {
        "updated_at": now,
        "changed": changed,
        "active": active,
        "decisions": decisions,
        "last_candidates": [
            {
                "name": s.name,
                "wallet": s.wallet,
                "score": s.score,
                "copy": s.copy,
                "style": s.style,
                "day_pnl": s.day_pnl,
                "week_pnl": s.week_pnl,
                "day_roi": s.day_roi,
                "week_roi": s.week_roi,
                "perf": round(performance_key(s, cfg, feedback), 2),
            }
            for s in sorted(scores, key=lambda x: performance_key(x, cfg, feedback), reverse=True)[:15]
        ],
        "board_meta": meta,
    }
    new_state = apply_allocation_to_state(cfg, new_state)
    save_state(state_path, new_state)
    snapshot_path.parent.mkdir(parents=True, exist_ok=True)
    snapshot_path.write_text(
        json.dumps(new_state, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    append_jsonl(
        history_path,
        {
            "ts": now,
            "changed": changed,
            "active": [{"name": a["name"], "wallet": a["wallet"], "perf": a["perf"]} for a in active],
            "decisions": decisions,
        },
    )

    log.info("changed=%s", changed)
    alloc = new_state.get("allocation") or {}
    if alloc.get("wallets"):
        log.info(
            "bankroll=$%.0f deployable=$%.0f across %s wallets",
            float(alloc.get("bankroll") or 0),
            float(alloc.get("deployable") or 0),
            alloc.get("n_wallets"),
        )
    for i, a in enumerate(active, 1):
        log.info(
            "ACTIVE #%d %s %s perf=%.0f alloc=$%.0f day=%.0f week=%.0f copy=%s",
            i,
            a["name"],
            a["wallet"],
            a["perf"],
            float(a.get("alloc_budget") or 0),
            a["day_pnl"],
            a["week_pnl"],
            a["copy"],
        )
    for d in decisions:
        log.info("decision: %s", d)

    return new_state


def load_seen(path: Path) -> dict[str, None]:
    """Ordered seen keys (dict as ordered set)."""
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        keys = data.get("keys") or []
        return {str(k): None for k in keys}
    except Exception:  # noqa: BLE001
        return {}


def save_seen(path: Path, seen: dict[str, None] | set[str], keep: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(seen, dict):
        keys = list(seen.keys())
    else:
        keys = list(seen)
    if len(keys) > keep:
        keys = keys[-keep:]  # drop oldest when ordered
    path.write_text(
        json.dumps({"keys": keys, "n": len(keys)}, ensure_ascii=False),
        encoding="utf-8",
    )


def trade_key(wallet: str, t: dict[str, Any]) -> str:
    tx = t.get("transactionHash") or ""
    asset = t.get("asset") or ""
    ts = t.get("timestamp") or ""
    side = t.get("side") or ""
    size = t.get("size") or ""
    price = t.get("price") or ""
    return f"{wallet}:{tx}:{asset}:{ts}:{side}:{size}:{price}"


def market_key_from_trade(t: dict[str, Any]) -> str:
    """Stable market id for per-market copy caps (prefer conditionId)."""
    return str(
        t.get("conditionId")
        or t.get("eventSlug")
        or t.get("title")
        or t.get("token_id")
        or t.get("asset")
        or ""
    )


def load_market_copy_counts(
    fills_path: Path,
    *,
    lookback: int = 8000,
) -> dict[tuple[str, str], int]:
    """Count successful live BUY copies per (leader_wallet, market)."""
    counts: dict[tuple[str, str], int] = {}
    if not fills_path.exists():
        return counts
    try:
        lines = fills_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return counts
    for line in lines[-lookback:]:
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
            continue
        if str(row.get("side") or "BUY").upper() != "BUY":
            continue
        w = str(row.get("wallet") or "").lower()
        mkey = market_key_from_trade(row)
        if not w or not mkey:
            continue
        key = (w, mkey)
        counts[key] = counts.get(key, 0) + 1
    return counts


def warm_seen_from_active(
    cfg: dict[str, Any],
    seen: dict[str, None],
) -> tuple[int, list[str], set[str]]:
    """Mark current tape as seen. Returns (n_keys, failed_wallets, warmed_wallets)."""
    state = load_state(ROOT / cfg["state_path"])
    active = state.get("active") or []
    n = 0
    failed: list[str] = []
    warmed: set[str] = set()
    for row in active:
        wallet = row["wallet"]
        try:
            trades = http_get_json(
                f"{DATA_API}/trades?user={wallet}&limit=80&takerOnly=false"
            )
        except Exception as e:  # noqa: BLE001
            log.warning("warm seen failed %s: %s", wallet, e)
            failed.append(wallet)
            continue
        if not isinstance(trades, list):
            log.warning("warm seen bad payload %s", wallet)
            failed.append(wallet)
            continue
        for t in trades:
            seen[trade_key(wallet, t)] = None
            n += 1
        warmed.add(wallet.lower())
        time.sleep(0.2)
    save_seen(ROOT / cfg["seen_path"], seen)
    log.info(
        "warmed %s historical trade keys ok=%d fail=%d",
        n,
        len(warmed),
        len(failed),
    )
    return n, failed, warmed


def apply_allocation_to_state(cfg: dict[str, Any], state: dict[str, Any]) -> dict[str, Any]:
    """Stamp bankroll share onto active wallets (even if trading disabled)."""
    trading = dict(DEFAULT_CONFIG.get("trading") or {})
    trading.update(cfg.get("trading") or {})
    trading.setdefault("fills_path", cfg.get("fills_path", "out/fills.jsonl"))
    if not trading.get("dynamic_sizing", True):
        state.pop("allocation", None)
        return state
    probe = LiveTrader(trading, ROOT)
    plan = probe.set_follow_set(state.get("active") or [])
    state["allocation"] = plan
    by_w = {str(w["wallet"]).lower(): w for w in (plan.get("wallets") or [])}
    for row in state.get("active") or []:
        info = by_w.get(str(row.get("wallet") or "").lower())
        if info:
            row["alloc_budget"] = info["budget"]
            row["alloc_pct"] = info["pct_of_deployable"]
            row["alloc_remaining"] = info["remaining"]
            row["alloc_spent"] = info.get("spent", 0)
    return state


def get_trader(cfg: dict[str, Any]) -> LiveTrader | None:
    trading = dict(DEFAULT_CONFIG.get("trading") or {})
    trading.update(cfg.get("trading") or {})
    if not trading.get("enabled"):
        return None
    trading.setdefault("fills_path", cfg.get("fills_path", "out/fills.jsonl"))
    trader = LiveTrader(trading, ROOT)
    state = load_state(ROOT / cfg["state_path"])
    trader.set_follow_set(state.get("active") or [])
    return trader


def poll_signals_once(
    cfg: dict[str, Any],
    seen: dict[str, None],
    trader: Any | None = None,
    warmed_wallets: set[str] | None = None,
) -> int:
    """Poll fills for active wallets; optionally live-copy BUY.

    Wallets not in warmed_wallets are skipped (prevents copying history after warm fail).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    state = load_state(ROOT / cfg["state_path"])
    active = state.get("active") or []
    if not active:
        return 0
    if warmed_wallets is not None:
        skipped = [r for r in active if r["wallet"].lower() not in warmed_wallets]
        if skipped:
            log.warning(
                "skip %d unwarmed wallets: %s",
                len(skipped),
                ", ".join(r.get("name") or r["wallet"][:10] for r in skipped[:6]),
            )
        active = [r for r in active if r["wallet"].lower() in warmed_wallets]
        if not active:
            return 0
    min_notional = float(cfg["signal_min_notional"])
    max_copies_mkt = int(cfg.get("max_copies_per_market") or 0)
    signals_path = ROOT / cfg["signals_path"]
    fills_path = ROOT / cfg.get("fills_path", "out/fills.jsonl")
    copy_sells = bool((cfg.get("trading") or {}).get("copy_sells", False))
    market_copy_counts = load_market_copy_counts(fills_path) if max_copies_mkt > 0 else {}
    n_new = 0
    trade_limit = int(cfg.get("signal_trade_limit", 25))

    def fetch_one(row: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        wallet = row["wallet"]
        trades = http_get_json(
            f"{DATA_API}/trades?user={wallet}&limit={trade_limit}&takerOnly=false"
        )
        if not isinstance(trades, list):
            return row, []
        return row, trades

    fetched: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(active)))) as pool:
        futs = [pool.submit(fetch_one, row) for row in active]
        for fut in as_completed(futs):
            try:
                fetched.append(fut.result())
            except Exception as e:  # noqa: BLE001
                log.warning("signal poll failed: %s", e)

    by_wallet = {row["wallet"].lower(): trades for row, trades in fetched}
    # Live with trader disabled (warm/confirm fail): do NOT consume seen keys
    # or we permanently miss those fills after recovery.
    trading_on = bool((cfg.get("trading") or {}).get("enabled"))
    defer_seen = trading_on and trader is None
    pending_seen: list[str] = []

    for row in active:
        trades = by_wallet.get(row["wallet"].lower()) or []
        wallet = row["wallet"]
        for t in reversed(trades):
            side = t.get("side")
            if side == "SELL" and not copy_sells:
                continue
            if side not in ("BUY", "SELL"):
                continue
            size = float(t.get("size") or 0)
            price = float(t.get("price") or 0)
            notional = size * price
            if notional < min_notional:
                continue
            key = trade_key(wallet, t)
            if key in seen:
                continue
            token_id = str(t.get("asset") or "")
            mkey = market_key_from_trade(t)
            sig = {
                "ts": datetime.now(tz=timezone.utc).isoformat(),
                "wallet": wallet,
                "name": row.get("name"),
                "side": side,
                "title": t.get("title"),
                "outcome": t.get("outcome"),
                "price": price,
                "size": size,
                "notional": round(notional, 2),
                "token_id": token_id,
                "conditionId": t.get("conditionId"),
                "timestamp": t.get("timestamp"),
                "tx": t.get("transactionHash"),
                "eventSlug": t.get("eventSlug"),
                "profile": row.get("profile"),
            }
            append_jsonl(signals_path, sig)
            n_new += 1
            log.info(
                "SIGNAL %s %s $%.0f @ %.3f | %s | %s",
                row.get("name"),
                side,
                notional,
                price,
                t.get("outcome"),
                (t.get("title") or "")[:60],
            )

            copy_done = False
            copy_ok = False
            if trader is not None and side == "BUY":
                mk = (wallet.lower(), mkey)
                already = market_copy_counts.get(mk, 0)
                if max_copies_mkt > 0 and mkey and already >= max_copies_mkt:
                    log.info(
                        "SKIP BUY market_copy_cap %s already=%d/%d | %s",
                        row.get("name"),
                        already,
                        max_copies_mkt,
                        (t.get("title") or "")[:50],
                    )
                    fill = {
                        **sig,
                        "copy_ok": False,
                        "copy_dry_run": False,
                        "copy_notional": 0,
                        "copy_error": "market_copy_cap",
                        "market_copies": already,
                        "max_copies_per_market": max_copies_mkt,
                    }
                    append_jsonl(fills_path, fill)
                    copy_done = True
                    copy_ok = True  # permanent skip — consume seen
                else:
                    result = trader.copy_buy(
                        token_id=token_id,
                        leader_price=price,
                        leader_notional=notional,
                        title=str(t.get("title") or ""),
                        wallet=wallet,
                    )
                    copy_done = True
                    err = str(result.error or "")
                    # permanent skips should consume seen; transient (network/reject) retry
                    copy_ok = bool(result.ok) or err.startswith("ask_above_slippage") or err in (
                        "notional_below_min_or_budget_cap",
                        "missing_token_id",
                    )
                    fill = {
                        **sig,
                        "copy_ok": result.ok,
                        "copy_dry_run": result.dry_run,
                        "copy_notional": result.notional,
                        "copy_price_cap": result.price_cap,
                        "copy_error": result.error,
                        "wallet_budget": result.wallet_budget,
                        "wallet_remaining": result.wallet_remaining,
                        "market_copies": already,
                        "max_copies_per_market": max_copies_mkt,
                        "copy_response": result.response
                        if isinstance(result.response, (dict, str, int, float, bool, type(None)))
                        else str(result.response),
                    }
                    append_jsonl(fills_path, fill)
                    if result.ok and not result.dry_run and mkey:
                        market_copy_counts[mk] = already + 1
                    if not result.ok:
                        log.warning("copy failed: %s", result.error)
            elif trader is not None and side == "SELL" and copy_sells:
                result = trader.copy_sell(
                    token_id=token_id,
                    leader_price=price,
                    leader_size=size,
                    title=str(t.get("title") or ""),
                    wallet=wallet,
                )
                copy_done = True
                err = str(result.error or "")
                copy_ok = bool(result.ok) or err.startswith("bid_below_slippage") or err in (
                    "no_position_or_dust",
                    "missing_token_id",
                )
                fill = {
                    **sig,
                    "copy_ok": result.ok,
                    "copy_dry_run": result.dry_run,
                    "copy_notional": result.notional,
                    "copy_price_cap": result.price_cap,
                    "copy_error": result.error,
                    "wallet_budget": result.wallet_budget,
                    "wallet_remaining": result.wallet_remaining,
                    "copy_response": result.response
                    if isinstance(result.response, (dict, str, int, float, bool, type(None)))
                    else str(result.response),
                }
                append_jsonl(fills_path, fill)
                if not result.ok:
                    log.warning("copy sell failed: %s", result.error)

            if defer_seen:
                log.warning("defer seen (trader offline): %s %s", row.get("name"), side)
                continue
            if copy_done and not copy_ok:
                log.warning("defer seen after failed copy: %s", key[:48])
                continue
            # signal-only, or copy settled (ok / permanent skip)
            seen[key] = None
            pending_seen.append(key)

    if pending_seen:
        save_seen(ROOT / cfg["seen_path"], seen)
    return n_new


def seconds_until_hour_utc(hour: int) -> float:
    now = datetime.now(tz=timezone.utc)
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def parse_updated_at(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        # "2026-07-27 12:23:29 UTC"
        if raw.endswith(" UTC"):
            return datetime.strptime(raw, "%Y-%m-%d %H:%M:%S UTC").replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None


def next_rotation_ts(cfg: dict[str, Any], state: dict[str, Any]) -> float:
    """Unix time of next wallet re-eval."""
    interval_h = float(cfg.get("rotate_interval_hours") or 0)
    now = time.time()
    if interval_h > 0:
        interval_s = interval_h * 3600.0
        last = parse_updated_at(state.get("updated_at"))
        if last is None:
            return now  # rotate immediately if never run / unparsable
        due = last.timestamp() + interval_s
        return due if due > now else now
    # legacy daily align
    return now + seconds_until_hour_utc(int(cfg.get("run_hour_utc", 1)))


def run_daemon(cfg: dict[str, Any]) -> None:
    seen = load_seen(ROOT / cfg.get("seen_path", "state/seen_trades.json"))
    state = load_state(ROOT / cfg["state_path"])
    if not state.get("active"):
        log.info("no active wallets yet — running initial rotation")
        run_rotation(cfg)
        state = load_state(ROOT / cfg["state_path"])

    trading = cfg.get("trading") or {}
    want_live = bool(trading.get("enabled")) and not bool(trading.get("dry_run", True))

    # Critical: never copy the backlog already on the tape
    _, warm_failed, warmed = warm_seen_from_active(cfg, seen)
    if warm_failed and want_live:
        log.error(
            "LIVE blocked: warm_seen failed for %s — refusing orders until all wallets warm",
            warm_failed,
        )
    elif warm_failed:
        log.warning("warm_seen partial fail %s — those wallets skipped until re-warm", warm_failed)

    trader = None
    if trading.get("enabled"):
        trader = get_trader(cfg)
        mode = "DRY_RUN" if trading.get("dry_run", True) else "LIVE"
        armed = bool(trader and trader.live_armed())
        log.info(
            "trading enabled mode=%s live_armed=%s bankroll=$%s max=$%s daily=$%s spent_state=%s",
            mode,
            armed,
            trading.get("bankroll"),
            trading.get("max_notional_per_trade"),
            trading.get("daily_max_notional"),
            trading.get("spend_state_path", "state/spend_state.json"),
        )
        if trader is not None:
            plan = trader.allocation_plan()
            log.info(
                "spend_day=$%.2f daily_left=$%.2f",
                float(plan.get("spent_day") or 0),
                float(plan.get("daily_remaining") or 0),
            )
            for w in plan.get("wallets") or []:
                log.info(
                    "ALLOC %s [%s] $%.0f left=$%.0f (%.0f%%)",
                    w.get("name"),
                    w.get("copy"),
                    float(w.get("budget") or 0),
                    float(w.get("remaining") or 0),
                    float(w.get("pct_of_deployable") or 0),
                )
        if want_live:
            if warm_failed:
                log.error("disabling trader until warm succeeds for all active wallets")
                trader = None
            else:
                assert trader is not None
                if not trader.live_armed():
                    log.error(
                        "LIVE requested but POLY_LIVE_CONFIRM missing — set POLY_LIVE_CONFIRM=YES in .env"
                    )
                    trader = None
                else:
                    trader.build_client()
                    log.warning("LIVE TRADING ON — real orders will be sent")
    else:
        log.info("trading.disabled — signal only")

    poll_s = float(cfg.get("signal_poll_seconds", 2))
    poll_s = max(0.5, poll_s)
    interval_h = float(cfg.get("rotate_interval_hours") or 0)
    next_rot = next_rotation_ts(cfg, state)
    next_warm_retry = time.time() + 120.0
    updated = state.get("updated_at")
    if updated:
        log.info("last rotation at %s", updated)

    if interval_h > 0:
        log.info(
            "daemon started: re-eval every %.1fh (idle kick >%.0fh), poll every %.1fs",
            interval_h,
            float(cfg.get("max_idle_hours", 12)),
            poll_s,
        )
    else:
        log.info(
            "daemon started: daily rotate %02d:00 UTC, poll every %.1fs",
            int(cfg.get("run_hour_utc", 1)),
            poll_s,
        )

    while True:
        loop_start = time.time()
        if loop_start >= next_rot:
            try:
                run_rotation(cfg)
                state = load_state(ROOT / cfg["state_path"])
                if trader is not None:
                    trader.set_follow_set(state.get("active") or [])
            except Exception as e:  # noqa: BLE001
                log.exception("rotation failed: %s", e)
            next_rot = next_rotation_ts(cfg, state)
            if next_rot <= time.time() + 1:
                next_rot = time.time() + max(interval_h, 1) * 3600.0
            _, warm_failed, warmed = warm_seen_from_active(cfg, seen)
            if warm_failed and want_live:
                log.error("post-rotate warm failed %s — pausing live trader", warm_failed)
                trader = None
            elif want_live and trader is None and not warm_failed:
                # try re-arm after warm recovers
                trader = get_trader(cfg)
                if trader and trader.live_armed():
                    trader.build_client()
                    log.warning("LIVE trader re-armed after successful warm")
                else:
                    trader = None
            log.info("next wallet re-eval in %.1fh", (next_rot - time.time()) / 3600.0)

        # Retry warm for failed wallets periodically
        if warm_failed and loop_start >= next_warm_retry:
            _, warm_failed, warmed = warm_seen_from_active(cfg, seen)
            next_warm_retry = time.time() + 120.0
            if want_live and not warm_failed and trader is None:
                trader = get_trader(cfg)
                if trader and trader.live_armed():
                    trader.build_client()
                    log.warning("LIVE trader re-armed after warm retry")
                else:
                    trader = None

        try:
            # Refresh compound bankroll periodically
            if trader is not None:
                trader.refresh_bankroll(force=False)
                try:
                    n_cancel = trader.cancel_stale_orders()
                    if n_cancel:
                        log.info("cancelled %d stale limit orders", n_cancel)
                except Exception as e:  # noqa: BLE001
                    log.warning("cancel_stale_orders failed: %s", e)
            # If any warm failed, only poll successfully warmed wallets
            poll_signals_once(
                cfg,
                seen,
                trader=trader,
                warmed_wallets=warmed if warm_failed else None,
            )
        except Exception as e:  # noqa: BLE001
            log.exception("signal poll failed: %s", e)

        elapsed = time.time() - loop_start
        time.sleep(max(0.0, poll_s - elapsed))



def main() -> int:
    ap = argparse.ArgumentParser(description="Polymarket follow-set rotator + live copy")
    ap.add_argument("--config", type=str, default=str(ROOT / "config.json"))
    ap.add_argument("--once", action="store_true", help="Run one rotation and exit")
    ap.add_argument("--daemon", action="store_true", help="Interval rotate + signal/live-copy loop")
    ap.add_argument("--signals-once", action="store_true", help="Poll signals once for active wallets")
    ap.add_argument("--test-auth", action="store_true", help="Build CLOB client and exit")
    ap.add_argument(
        "--check-balance",
        action="store_true",
        help="Print CLOB / on-chain pUSD / positions balances and exit",
    )
    args = ap.parse_args()

    cfg_path = Path(args.config)
    if not cfg_path.exists():
        example = ROOT / "config.example.json"
        if example.exists():
            cfg_path.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
            logging.basicConfig(level=logging.INFO)
            logging.getLogger("bootstrap").info("created %s from example", cfg_path)

    cfg = load_config(cfg_path if cfg_path.exists() else None)
    # deep-merge nested defaults
    merged_trading = dict(DEFAULT_CONFIG.get("trading") or {})
    merged_trading.update(cfg.get("trading") or {})
    cfg["trading"] = merged_trading
    merged_scoring = dict(DEFAULT_CONFIG.get("scoring") or {})
    merged_scoring.update(cfg.get("scoring") or {})
    cfg["scoring"] = merged_scoring

    setup_logging(ROOT / cfg["log_path"])

    if args.test_auth or args.check_balance:
        cfg["trading"]["enabled"] = True
        t = get_trader(cfg)
        assert t is not None
        t.dry_run = True
        client = t.build_client()
        log.info("auth ok server_time=%s", getattr(client, "get_server_time", lambda: "?")())
        report = t.diagnose_balances()
        t.refresh_bankroll(force=True)
        log.info(
            "resolved bankroll=$%.2f deployable=$%.2f src=%s",
            t.bankroll,
            t.deployable,
            t._equity_source,
        )
        if args.check_balance:
            cash = report.get("cash_used")
            if cash is None or float(cash) <= 0:
                log.error("cash still $0 — check POLY_FUNDER_ADDRESS / deposit")
                return 2
            log.info("check-balance OK cash=$%.2f", float(cash))
        return 0

    if args.daemon:
        run_daemon(cfg)
        return 0
    if args.signals_once:
        seen = load_seen(ROOT / cfg.get("seen_path", "state/seen_trades.json"))
        trading = cfg.get("trading") or {}
        want_live = bool(trading.get("enabled")) and not bool(trading.get("dry_run", True))
        _, warm_failed, warmed = warm_seen_from_active(cfg, seen)
        if warm_failed:
            log.error("warm_seen failed for %s — refusing --signals-once", warm_failed)
            return 2
        trader = None
        if trading.get("enabled"):
            trader = get_trader(cfg)
            if want_live:
                if trader is None or not trader.live_armed():
                    log.error(
                        "LIVE --signals-once blocked: need dry_run=false AND POLY_LIVE_CONFIRM=YES"
                    )
                    return 2
                trader.build_client()
                log.warning("LIVE --signals-once armed after successful warm")
        n = poll_signals_once(cfg, seen, trader=trader, warmed_wallets=warmed)
        save_seen(ROOT / cfg.get("seen_path", "state/seen_trades.json"), seen)
        log.info("new signals: %s", n)
        return 0

    run_rotation(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
