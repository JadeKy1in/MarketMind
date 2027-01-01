"""Read-only contrast of the main pipeline's long ideas (owner decision 2027-01-01).

Two questions, answered from settled ledger rows only (nothing is traded or written):
  origin   do ideas from cold-data anomalies do better than ideas from the news?
  cash     would holding cash while SPY closes below its 200-day average have helped?
Rows: long "main" cards, and the "enter now" counterfactual of long main-pipeline watch
items (since 2027-01-01 news ideas only reach the ledger that way). The SPY state is the
last close dated before the decision day, so it uses nothing the run could not know.

CLI: python -m marketmind.ledger.main_contrast
"""
from __future__ import annotations

import asyncio
import sys
from bisect import bisect_left
from statistics import mean

SMA_DAYS = 200
GROUPS = ("main", "watch_counterfactual")


def select(entries) -> list:
    return [e for e in entries if e.direction == "long" and e.status == "settled"
            and e.net_return is not None
            and (e.source_type == "main" or (e.source_type == "watch_counterfactual"
                                             and e.source_id == "watch:main_pipeline"))]


def risk_on(bars, day: str) -> bool | None:
    """SPY's last close before `day` above its 200-day average (None: too little history)."""
    i = bisect_left([b.date for b in bars], day)
    if i < SMA_DAYS:
        return None
    return bars[i - 1].close > mean(b.close for b in bars[i - SMA_DAYS:i])


def _stats(xs: list[float]) -> dict:
    return {"n": len(xs), "mean_net": round(mean(xs), 6) if xs else None,
            "win_rate": round(sum(x > 0 for x in xs) / len(xs), 4) if xs else None}


def compute(entries, spy_bars) -> dict:
    out = {}
    for g in GROUPS:
        rows = [e for e in select(entries) if e.source_type == g]
        kind = lambda e: ((e.meta or {}).get("origin") or {}).get("kind") or "news"
        state = [(e, risk_on(spy_bars, e.created_at[:10])) for e in rows]
        known = [(e, s) for e, s in state if s is not None]
        out[g] = {
            "origin": {k: _stats([e.net_return for e in rows if (kind(e) == "anomaly") == (k == "anomaly")])
                       for k in ("news", "anomaly")},
            "spy_above_200": _stats([e.net_return for e, s in known if s]),
            "spy_below_200": _stats([e.net_return for e, s in known if not s]),
            "always_in": _stats([e.net_return for e, _ in known]),
            "cash_when_below": _stats([e.net_return if s else 0.0 for e, s in known])}
    return out


def _fmt(s: dict) -> str:
    return (f"{s['n']} 笔 —" if s["mean_net"] is None else
            f"{s['n']} 笔 {s['mean_net'] * 100:+.2f}% 胜率 {s['win_rate'] * 100:.0f}%")


def lines(c: dict) -> list[str]:
    names = {"main": "主管线交易卡", "watch_counterfactual": "观察卡若立即买入"}
    out = []
    for g in GROUPS:
        r = c[g]
        out.append(f"{names[g]}｜新闻来源 {_fmt(r['origin']['news'])}；冷门数据来源 {_fmt(r['origin']['anomaly'])}"
                   f"｜SPY 在 200 日线上 {_fmt(r['spy_above_200'])}，线下 {_fmt(r['spy_below_200'])}"
                   f"｜线下改持现金后每笔 {_fmt(r['cash_when_below'])}（原 {_fmt(r['always_in'])}）")
    return out


async def report(store, source) -> list[str]:
    from marketmind.gateway.price_history import complete_bars
    bars = complete_bars("SPY", await source.daily_bars("SPY") or [])
    return lines(compute(store.list(), bars))


def main() -> int:
    from marketmind.ledger.prices import HistoryPriceSource
    from marketmind.ledger.store import LedgerStore, default_ledger_path
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    for line in asyncio.run(report(LedgerStore(default_ledger_path()), HistoryPriceSource())):
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
