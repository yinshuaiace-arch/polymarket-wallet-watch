#!/usr/bin/env python3
"""Polymarket wallet watcher: day/week/month leaderboard recommendations.

Usage:
  python3 watch_wallets.py              # one-shot
  python3 watch_wallets.py --loop 300   # refresh every 300s
  python3 watch_wallets.py --json out/recommendations.json
"""

from __future__ import annotations

import argparse
import collections
import json
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DATA_API = "https://data-api.polymarket.com"
PROFILE = "https://polymarket.com/profile"

# Optional hard denylist for known uncopyable MM whales (not a “tier list”).
AVOID_HINTS = {
    "0x204f72f35326db932158cba6adff0b9a1da95e14",  # swisstony
    "0x2005d16a84ceefa912d4e380cd32e7ff827875ea",  # RN1
}


@dataclass
class WalletScore:
    name: str
    wallet: str
    source: str  # day | week | month | combinations
    copy: str  # 优先跟 | 可跟 | 观察 | 休眠 | 勿盲跟
    score: float
    style: str
    day_rank: str | int = "-"
    week_rank: str | int = "-"
    month_rank: str | int = "-"
    day_pnl: float = 0.0
    week_pnl: float = 0.0
    month_pnl: float = 0.0
    day_vol: float = 0.0
    week_vol: float = 0.0
    month_vol: float = 0.0
    day_roi: float | None = None
    week_roi: float | None = None
    month_roi: float | None = None
    last_trade_utc: str = ""
    hours_since_trade: float | None = None
    med_notional: float = 0.0
    avg_notional: float = 0.0
    markets: int = 0
    buy_sell: str = ""
    categories: dict[str, int] = field(default_factory=dict)
    top_titles: list[str] = field(default_factory=list)
    note: str = ""
    profile: str = ""
    large_fill_pct: float = 0.0
    buy_ratio: float = 0.0


def http_get_json(url: str, retries: int = 3) -> Any:
    last_err: Exception | None = None
    for i in range(retries):
        try:
            out = subprocess.check_output(
                [
                    "curl",
                    "-sS",
                    "-A",
                    "Mozilla/5.0 polymarket-wallet-watch/1.0",
                    "--max-time",
                    "35",
                    url,
                ],
                text=True,
            )
            return json.loads(out)
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.8 * (i + 1))
    raise RuntimeError(f"GET failed {url}: {last_err}")


def roi(pnl: float, vol: float) -> float | None:
    if not vol or vol <= 0:
        return None
    return pnl / vol * 100.0


def classify(trade: dict[str, Any]) -> str:
    title = (trade.get("title") or "").lower()
    slug = (trade.get("eventSlug") or "").lower()
    blob = f"{title} {slug}"
    if any(k in blob for k in ("fifwc", "world-cup", "world cup")):
        return "world_cup"
    if any(
        k in blob
        for k in ("trump", "election", "senate", "president", "fed", "rate cut", "nominee")
    ):
        return "politics"
    if any(k in blob for k in ("bitcoin", "btc", "ethereum", "crypto", "solana")):
        return "crypto"
    if any(
        k in blob
        for k in (
            "open:",
            "atp",
            "wta",
            "tennis",
            "padres",
            "mlb",
            "nba",
            "nhl",
            "ufc",
            "boxing",
            "counter-strike",
            "cs2",
            "valorant",
            "lol:",
            "lol ",
        )
    ):
        return "sports_misc"
    if any(k in title for k in (" vs", "vs.", "win on", "o/u", "spread")):
        return "sports"
    return "other"


def analyze_trades(wallet: str, limit: int = 100) -> dict[str, Any]:
    trades = http_get_json(
        f"{DATA_API}/trades?user={wallet}&limit={limit}&takerOnly=false"
    )
    if not isinstance(trades, list) or not trades:
        return {
            "empty": True,
            "last_trade_utc": "",
            "hours_since_trade": None,
            "med_notional": 0.0,
            "avg_notional": 0.0,
            "markets": 0,
            "buy_sell": "0/0",
            "categories": {},
            "top_titles": [],
            "avg_price": 0.0,
            "mm_score": 0,
            "style": "无成交",
            "large_fill_pct": 0.0,
            "buy_ratio": 0.0,
        }

    sides = collections.Counter(t.get("side") for t in trades)
    notionals = [
        float(t["size"]) * float(t["price"])
        for t in trades
        if t.get("size") is not None and t.get("price") is not None
    ]
    prices = [float(t["price"]) for t in trades if t.get("price") is not None]
    cats = collections.Counter(classify(t) for t in trades)
    titles = collections.Counter((t.get("title") or "")[:52] for t in trades)
    markets = len({t.get("conditionId") for t in trades})
    med = sorted(notionals)[len(notionals) // 2] if notionals else 0.0
    avg = sum(notionals) / len(notionals) if notionals else 0.0
    last_ts = max(int(t.get("timestamp") or 0) for t in trades)
    last_dt = datetime.fromtimestamp(last_ts, tz=timezone.utc)
    hours = (datetime.now(tz=timezone.utc) - last_dt).total_seconds() / 3600.0
    large_n = sum(1 for n in notionals if n >= 100)
    large_fill_pct = (large_n / len(notionals)) if notionals else 0.0
    buy_n = sides.get("BUY", 0)
    sell_n = sides.get("SELL", 0)
    buy_ratio = buy_n / max(buy_n + sell_n, 1)

    mm = 0
    if med < 25:
        mm += 2
    if markets >= 12:
        mm += 2
    if avg < 80 and len(trades) >= 60:
        mm += 1
    if sell_n > buy_n * 0.25:
        mm += 1
    if large_fill_pct < 0.05 and len(trades) >= 40:
        mm += 1

    if mm >= 3:
        style = "做市/高频"
    elif mm <= 1:
        style = "偏方向"
    else:
        style = "混合"

    return {
        "empty": False,
        "last_trade_utc": last_dt.strftime("%Y-%m-%d %H:%M UTC"),
        "hours_since_trade": round(hours, 1),
        "med_notional": round(med, 2),
        "avg_notional": round(avg, 2),
        "markets": markets,
        "buy_sell": f"{buy_n}/{sell_n}",
        "categories": dict(cats.most_common()),
        "top_titles": [f"{c}x {t}" for t, c in titles.most_common(3)],
        "avg_price": round(sum(prices) / len(prices), 3) if prices else 0.0,
        "mm_score": mm,
        "style": style,
        "large_fill_pct": round(large_fill_pct, 3),
        "buy_ratio": round(buy_ratio, 3),
    }


def fetch_leaderboard(period: str, limit: int = 25) -> list[dict[str, Any]]:
    return http_get_json(
        f"{DATA_API}/v1/leaderboard?category=OVERALL&timePeriod={period}"
        f"&orderBy=PNL&limit={limit}"
    )


def fetch_user_period(wallet: str, period: str) -> dict[str, Any] | None:
    """Fetch one wallet's DAY/WEEK/MONTH board stats (even if off top-N)."""
    rows = http_get_json(
        f"{DATA_API}/v1/leaderboard?category=OVERALL&timePeriod={period}"
        f"&user={wallet}&limit=1"
    )
    if not isinstance(rows, list) or not rows:
        return None
    row = rows[0]
    if str(row.get("proxyWallet") or "").lower() != wallet.lower():
        return None
    return row


def index_lb(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["proxyWallet"].lower(): r for r in rows}


def score_wallet(
    *,
    name: str,
    wallet: str,
    note: str,
    sources: set[str],
    day: dict[str, Any] | None,
    week: dict[str, Any] | None,
    month: dict[str, Any] | None,
    trades: dict[str, Any],
    on_month: bool,
) -> WalletScore:
    wallet_l = wallet.lower()
    day_pnl = float(day["pnl"]) if day else 0.0
    week_pnl = float(week["pnl"]) if week else 0.0
    month_pnl = float(month["pnl"]) if month else 0.0
    day_vol = float(day.get("vol") or 0) if day else 0.0
    week_vol = float(week.get("vol") or 0) if week else 0.0
    month_vol = float(month.get("vol") or 0) if month else 0.0
    day_roi = roi(day_pnl, day_vol)
    week_roi = roi(week_pnl, week_vol)
    month_roi = roi(month_pnl, month_vol)

    style = trades.get("style") or "未知"
    hours = trades.get("hours_since_trade")
    med = float(trades.get("med_notional") or 0)
    avg_n = float(trades.get("avg_notional") or 0)
    markets = int(trades.get("markets") or 0)
    large_fill_pct = float(trades.get("large_fill_pct") or 0)
    buy_ratio = float(trades.get("buy_ratio") or 0)
    cats = trades.get("categories") or {}
    on_day_week = bool(day or week)
    crypto_heavy = cats.get("crypto", 0) >= 50 and med < 80
    # Low-efficiency high-volume + small fills ≈ MM even if sample looks "混合"
    mm_like = (
        week_vol >= 400_000
        and (week_roi is None or week_roi < 2.5)
        and 0 < med < 25
        and style != "偏方向"
    )

    # Treat missing/near-zero volume ROI as unknown (avoid redeem artifacts)
    if day_vol is not None and day_vol < 1000:
        day_roi = None
    if week_vol is not None and week_vol < 2000:
        week_roi = None
    if month_vol is not None and month_vol < 5000:
        month_roi = None
    # One-shot lottery ROI without week confirmation → ignore for ranking boost
    if day_roi is not None and day_roi > 80 and (week_roi is None or week_pnl <= 0):
        day_roi = None

    # Hard profitability gate for live follow labels
    week_positive = week is not None and week_pnl > 0
    week_strong = week_positive and (
        (week_roi is not None and week_roi >= 5.0) or week_pnl >= 15_000
    )
    # "月也不能为负": need confirmed month stats and month_pnl >= 0
    month_nonneg = month is not None and month_pnl >= 0

    # Align label activity with followability (not just board presence)
    cold = hours is None or (isinstance(hours, (int, float)) and hours > 24)
    stale = hours is not None and hours > 12
    very_stale = hours is not None and hours > 48

    # Copyability: slightly softer so high week-ROI desks aren't dropped on $12–15 fills
    copyable_size = med >= 25 and large_fill_pct >= 0.12
    soft_copyable = (med >= 12 and large_fill_pct >= 0.05) or (
        week_strong and med >= 8 and large_fill_pct >= 0.08
    )

    if wallet_l in AVOID_HINTS:
        copy = "勿盲跟"
    elif style == "做市/高频" or mm_like:
        copy = "勿盲跟"
        if mm_like and style != "做市/高频":
            note = (note + " · ").lstrip(" · ") + "低ROI高量小单，疑似做市"
    elif crypto_heavy:
        copy = "观察"
        note = (note + " · ").lstrip(" · ") + "短周期加密波动，慎跟"
    elif very_stale or (cold and not on_day_week):
        copy = "休眠" if on_month else "观察"
    elif not week_positive:
        # No confirmed positive WEEK PnL → never 优先跟/可跟
        copy = "观察"
        if week is not None and week_pnl <= 0:
            note = (note + " · ").lstrip(" · ") + "周收益非正，排除跟单"
    elif not month_nonneg:
        copy = "观察"
        if month is not None and month_pnl < 0:
            note = (note + " · ").lstrip(" · ") + "月收益为负，排除跟单"
        else:
            note = (note + " · ").lstrip(" · ") + "缺月收益确认，排除跟单"
    elif (
        style == "偏方向"
        and on_day_week
        and not stale
        and copyable_size
        and buy_ratio >= 0.7
        and week_strong
    ):
        # 优先跟: week+ + month非负 + fresh + directional + copyable fills
        copy = "优先跟"
    elif (
        style in ("偏方向", "混合")
        and on_day_week
        and hours is not None
        and hours <= 24
        and soft_copyable
    ):
        copy = "可跟"
    elif on_month and cold:
        copy = "休眠"
    else:
        copy = "观察"

    # P1: ROI / style / activity / copyability
    score = 0.0
    if month is not None:
        score += 0.4
        if month_pnl < 0:
            score -= 3.0
        elif month_roi is not None and 3 <= month_roi <= 55:
            score += min(month_roi / 15.0, 1.5)
        if month_pnl > 0:
            score += min(month_pnl / 400_000, 0.6)
    if day:
        score += 1.4
        score += min(max(day_pnl, 0) / 120_000, 1.0)
        if day_pnl < 0:
            score -= 1.0
    if week:
        score += 1.2
        if week_pnl > 0:
            score += min(week_pnl / 200_000, 1.0)
        else:
            score -= 3.0  # hard penalty for non-positive week
    if week_roi is not None and 3 <= week_roi <= 55:
        score += min(week_roi / 12.0, 3.5)
    elif day_roi is not None and 4 <= day_roi <= 60 and week_positive:
        score += min(day_roi / 20.0, 2.0)
    if style == "偏方向":
        score += 3.0
    elif style == "混合":
        score += 1.0
    elif style == "做市/高频":
        score -= 5.0
    if hours is not None:
        if hours <= 3:
            score += 2.8
        elif hours <= 8:
            score += 1.6
        elif hours <= 12:
            score += 0.8
        elif hours > 24:
            score -= 2.0
        if hours > 48:
            score -= 2.0
    if med >= 40:
        score += 1.2
    elif 0 < med < 15:
        score -= 1.5
    score += min(large_fill_pct, 0.6) * 3.0  # reward chunky fills
    if markets and markets <= 6:
        score += 1.2
    elif markets and markets >= 15:
        score -= 1.0
    if buy_ratio >= 0.85:
        score += 0.6
    elif buy_ratio < 0.55:
        score -= 0.8
    if not on_day_week:
        score -= 1.5  # month-only less actionable for live copy
    if copy == "勿盲跟":
        score -= 6.0
    elif copy == "休眠":
        score = min(score, 2.5)
    elif copy == "优先跟":
        score += 1.2
    elif copy == "可跟":
        score += 0.4
    elif copy == "观察":
        score = min(score, 6.5)

    src = "+".join(sorted(sources)) if sources else "custom"

    return WalletScore(
        name=name or wallet[:12],
        wallet=wallet,
        source=src,
        copy=copy,
        score=round(score, 2),
        style=style,
        day_rank=day["rank"] if day else "-",
        week_rank=week["rank"] if week else "-",
        month_rank=month["rank"] if month else "-",
        day_pnl=round(day_pnl, 2),
        week_pnl=round(week_pnl, 2),
        month_pnl=round(month_pnl, 2),
        day_vol=round(day_vol, 2),
        week_vol=round(week_vol, 2),
        month_vol=round(month_vol, 2),
        day_roi=round(day_roi, 2) if day_roi is not None else None,
        week_roi=round(week_roi, 2) if week_roi is not None else None,
        month_roi=round(month_roi, 2) if month_roi is not None else None,
        last_trade_utc=trades.get("last_trade_utc") or "",
        hours_since_trade=trades.get("hours_since_trade"),
        med_notional=med,
        avg_notional=round(avg_n, 2),
        markets=markets,
        buy_sell=trades.get("buy_sell") or "",
        categories=dict(cats) if isinstance(cats, dict) else dict(cats),
        top_titles=list(trades.get("top_titles") or []),
        note=note,
        profile=f"{PROFILE}/{wallet}",
        large_fill_pct=large_fill_pct,
        buy_ratio=buy_ratio,
    )


def collect_candidates(
    day_n: int = 30,
    week_n: int = 50,
    month_n: int = 25,
) -> tuple[list[WalletScore], dict[str, Any]]:
    day_lb = fetch_leaderboard("DAY", day_n)
    time.sleep(0.2)
    week_lb = fetch_leaderboard("WEEK", week_n)
    time.sleep(0.2)
    month_lb = fetch_leaderboard("MONTH", month_n)

    day_ix = index_lb(day_lb)
    week_ix = index_lb(week_lb)
    month_ix = index_lb(month_lb)

    # wallet -> meta (dynamic day + week + month boards only — no hardcoded tier list)
    pool: dict[str, dict[str, Any]] = {}

    for period, lb in (("day", day_lb), ("week", week_lb), ("month", month_lb)):
        for e in lb:
            w = e["proxyWallet"].lower()
            meta = pool.setdefault(
                w,
                {
                    "name": e.get("userName") or e["proxyWallet"][:12],
                    "wallet": e["proxyWallet"],
                    "note": "",
                    "sources": set(),
                    "on_month": False,
                },
            )
            meta["sources"].add(period)
            if period == "month":
                meta["on_month"] = True
                meta["note"] = meta.get("note") or "month_board"
            if e.get("userName"):
                meta["name"] = e["userName"]

    # Backfill WEEK/MONTH stats for wallets off the scraped top-N so
    # 优先跟/可跟 always use confirmed period PnL (week>0, month>=0).
    for period, ix in (("WEEK", week_ix), ("MONTH", month_ix)):
        missing = [w for w in pool if w not in ix]
        for i, w in enumerate(missing):
            if i:
                time.sleep(0.12)
            try:
                row = fetch_user_period(pool[w]["wallet"], period)
            except Exception:  # noqa: BLE001
                row = None
            if row:
                ix[w] = row

    scores: list[WalletScore] = []
    for i, (w, meta) in enumerate(pool.items()):
        if i:
            time.sleep(0.25)
        try:
            trades = analyze_trades(meta["wallet"])
        except Exception as e:  # noqa: BLE001
            trades = {
                "empty": True,
                "last_trade_utc": "",
                "hours_since_trade": None,
                "med_notional": 0.0,
                "markets": 0,
                "buy_sell": "?",
                "categories": {},
                "top_titles": [f"analyze_error: {e}"],
                "style": "未知",
            }
        scores.append(
            score_wallet(
                name=meta["name"],
                wallet=meta["wallet"],
                note=meta.get("note") or "",
                sources=set(meta["sources"]),
                day=day_ix.get(w),
                week=week_ix.get(w),
                month=month_ix.get(w),
                trades=trades,
                on_month=bool(meta.get("on_month")),
            )
        )

    scores.sort(key=lambda s: (-s.score, -(s.day_pnl or 0), -(s.week_pnl or 0)))
    meta_out = {
        "as_of": datetime.now(tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "day_ix": day_ix,
        "week_ix": week_ix,
        "month_ix": month_ix,
        "day_top": [
            {
                "rank": e["rank"],
                "name": e.get("userName") or e["proxyWallet"][:10],
                "pnl": e["pnl"],
                "vol": e.get("vol") or 0,
            }
            for e in day_lb[:10]
        ],
        "week_top": [
            {
                "rank": e["rank"],
                "name": e.get("userName") or e["proxyWallet"][:10],
                "pnl": e["pnl"],
                "vol": e.get("vol") or 0,
            }
            for e in week_lb[:10]
        ],
    }
    return scores, meta_out


def fmt_money(n: float) -> str:
    if abs(n) >= 1_000_000:
        return f"${n/1_000_000:.2f}M"
    if abs(n) >= 1_000:
        return f"${n/1_000:.1f}K"
    return f"${n:.0f}"


def fmt_roi(v: float | None) -> str:
    return f"{v:.1f}%" if v is not None else "-"


def print_report(scores: list[WalletScore], meta: dict[str, Any], top_n: int) -> None:
    print("=" * 88)
    print(f"Polymarket 钱包推荐  ·  {meta['as_of']}")
    print("=" * 88)

    month_board = [s for s in scores if "month" in s.source]
    print("\n[月榜动态 Top（按 score）]")
    print(
        f"{'名':18s} {'建议':6s} {'分数':>5} {'休眠h':>6} {'月PnL':>9} {'周PnL':>9} {'风格':8s}"
    )
    for s in sorted(month_board, key=lambda x: -x.score)[:12]:
        hrs = f"{s.hours_since_trade:.0f}" if s.hours_since_trade is not None else "-"
        print(
            f"{s.name[:18]:18s} {s.copy:6s} {s.score:5.1f} {hrs:>6} "
            f"{fmt_money(s.month_pnl):>9} {fmt_money(s.week_pnl):>9} {s.style:8s}"
        )
        print(f"  {s.wallet}")
        if s.last_trade_utc:
            print(f"  last={s.last_trade_utc}  src={s.source}")

    rec = [
        s
        for s in scores
        if s.copy in ("优先跟", "可跟")
        and (s.week_pnl or 0) > 0
        and (s.month_pnl is not None and s.month_pnl >= 0)
        and (s.hours_since_trade is None or s.hours_since_trade <= 48)
    ]
    # if too few, include 观察 with recent activity, positive week, non-neg month
    if len(rec) < 3:
        extra = [
            s
            for s in scores
            if s.copy == "观察"
            and (s.week_pnl or 0) > 0
            and (s.month_pnl is not None and s.month_pnl >= 0)
            and s.hours_since_trade is not None
            and s.hours_since_trade <= 36
            and s.score >= 3
            and s not in rec
        ]
        rec.extend(extra)

    rec = sorted(rec, key=lambda x: -x.score)[:top_n]
    print(f"\n[当前推荐 Top {len(rec)}]")
    if not rec:
        print("  （暂无通过筛选的活跃可跟钱包）")
    for i, s in enumerate(rec, 1):
        print(
            f"{i}. {s.name}  [{s.copy}]  score={s.score}  style={s.style}  "
            f"D#{s.day_rank}/W#{s.week_rank}/M#{s.month_rank}  "
            f"day={fmt_money(s.day_pnl)}({fmt_roi(s.day_roi)})  "
            f"week={fmt_money(s.week_pnl)}({fmt_roi(s.week_roi)})"
        )
        print(f"   {s.wallet}")
        print(
            f"   last={s.last_trade_utc}  med=${s.med_notional:.0f}  "
            f"mkts={s.markets}  B/S={s.buy_sell}  src={s.source}"
        )
        if s.top_titles:
            print(f"   {'; '.join(s.top_titles[:2])}")
        print(f"   {s.profile}")

    dormant = [s for s in month_board if s.copy == "休眠"]
    if dormant:
        print("\n[月榜休眠] 仍在月榜但近期无成交：")
        for s in dormant[:8]:
            hrs = f"{s.hours_since_trade:.0f}h" if s.hours_since_trade is not None else "?"
            print(f"  - {s.name}  距上次约 {hrs}")

    print("\n跟单提醒: 只复制大额 BUY；滑点>3¢放弃；做市/碎单勿盲跟。")
    print("=" * 88)


def write_json(
    path: Path,
    scores: list[WalletScore],
    meta: dict[str, Any],
    top_n: int,
) -> None:
    month_board = [s for s in scores if "month" in s.source]
    rec = [
        s
        for s in scores
        if s.copy in ("优先跟", "可跟")
        and (s.week_pnl or 0) > 0
        and (s.month_pnl is not None and s.month_pnl >= 0)
        and (s.hours_since_trade is None or s.hours_since_trade <= 48)
    ]
    rec = sorted(rec, key=lambda x: -x.score)[:top_n]
    payload = {
        **meta,
        "recommendations": [asdict(s) for s in rec],
        "month_board": [asdict(s) for s in sorted(month_board, key=lambda x: -x.score)],
        "all_scored": [asdict(s) for s in scores],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {path}")


def main() -> int:
    ap = argparse.ArgumentParser(description="Polymarket wallet auto-refresh recommender")
    ap.add_argument("--loop", type=int, default=0, help="Refresh interval seconds (0=once)")
    ap.add_argument("--top", type=int, default=6, help="How many wallets to recommend")
    ap.add_argument("--json", type=str, default="", help="Write JSON report path")
    ap.add_argument("--day-n", type=int, default=20)
    ap.add_argument("--week-n", type=int, default=20)
    args = ap.parse_args()

    json_path = Path(args.json) if args.json else Path(__file__).parent / "out" / "recommendations.json"

    while True:
        try:
            scores, meta = collect_candidates(day_n=args.day_n, week_n=args.week_n)
            print_report(scores, meta, top_n=args.top)
            write_json(json_path, scores, meta, top_n=args.top)
        except KeyboardInterrupt:
            print("\nstopped")
            return 0
        except Exception as e:  # noqa: BLE001
            print(f"[error] {e}", file=sys.stderr)
            if not args.loop:
                return 1

        if not args.loop:
            return 0
        print(f"\n下次刷新: {args.loop}s ...\n")
        try:
            time.sleep(args.loop)
        except KeyboardInterrupt:
            print("\nstopped")
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
