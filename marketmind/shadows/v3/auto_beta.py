"""Automatic beta trials on the weekend run (docs/S9_DESIGN.md 第 1 步, owner decision 2026-10-22).

Once per weekend (ISO week; the weekend run runs on Saturday and Sunday), code picks the
worst long-term shadows by ledger facts and starts a beta trial for each through
trials.propose (same rewrite prompt with code-computed review facts, same limits:
MAX_RUNNING concurrent trials, REPROPOSE_GAP_DAYS per parent).

Selection (pure code):
- active long-term shadows (retired ones are not active), no running trial, no trial
  started within REPROPOSE_GAP_DAYS trading days;
- at least MIN_SETTLED settled rows over at least MIN_DAYS distinct decision days;
- mean excess return < 0 (excess vs the domain benchmark, else vs the market, else net);
- ranked by that mean excess ascending, ties by mean Brier descending;
- at most PER_RUN new trials per weekend and never more than MAX_RUNNING running.

The change note is written by code from the parent's own facts (mean excess, Brier,
win rate, most frequent error_class). A trial that passes is only "passed"; approval
stays with the owner (`python -m marketmind.shadows.v3.trials approve <id>`);
notify_passed pushes the request to WeChat.

Treatments (owner decision 2027-01-01): the first five trials all asked for "more
evidence", so they could teach one thing at most. Each trial now changes one thing
(TREATMENTS), supported by the parent's own settled rows; among the supported ones the
treatment used least so far is taken, the larger gap between its two groups breaking ties.

Switch: MARKETMIND_AUTO_BETA ("0" / "off" / "false" / "no" turns it off; default on).
Idempotent: data/trials/auto_beta.json records each finished week; a rerun of the same
week (the 14:00 retry, Sunday's run, a resumed attempt) proposes nothing. A week whose
LLM rewrite failed is not marked, so the next weekend run retries it.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import mean

from marketmind.shadows.v3 import roster as roster_mod
from marketmind.shadows.v3 import trials as trials_mod

logger = logging.getLogger("marketmind.shadows.v3.auto_beta")

ENV_SWITCH = "MARKETMIND_AUTO_BETA"
MIN_SETTLED = 10
MIN_DAYS = 5
PER_RUN = 2
MIN_GROUP = 10                   # settled rows per side before a split may back a treatment

CLASS_HINTS = {
    "thesis_wrong": "最常见的结果是论点本身错了（thesis_wrong）：提高入场论点的证据要求，删掉证据不足时的入场理由。",
    "right_but_stopped": "最常见的结果是止损后原持有期内又到了目标（right_but_stopped）：止损过紧，按 ATR 放宽止损或缩短持有期。",
    "cost_flipped": "最常见的结果是毛赚、扣成本后亏（cost_flipped）：目标太近，提高最低目标距离或减少低波动标的。",
    "beta_carried": "最常见的结果是赚了但没跑赢市场基准（beta_carried）：选股没有超额，要求相对基准的理由。",
    "win": "多数记录净赚，但平均超额为负：亏损单的幅度太大，收紧最大亏损或减少逆势单。",
}


# in tie-break order; "evidence" (the original, CLASS_HINTS) is always available
TREATMENTS = ("direction", "momentum", "hold", "focus", "evidence")
_DIR = {"long": "做多", "short": "做空"}


def enabled() -> bool:
    return os.getenv(ENV_SWITCH, "").strip().lower() not in ("0", "off", "false", "no")


def week_key(today: str) -> str:
    y, w, _ = date.fromisoformat(today).isocalendar()
    return f"{y}-W{w:02d}"


def _marker_path(folder: Path | None) -> Path:
    return (folder or trials_mod.base_dir()) / "auto_beta.json"


def _load_marker(folder: Path | None) -> dict:
    p = _marker_path(folder)
    try:
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        logger.warning("auto-beta marker %s unreadable; treated as empty", p)
        return {}


def _excess(e) -> float | None:
    for v in (e.excess_domain, e.excess_market, e.net_return):
        if v is not None:
            return float(v)
    return None


def shadow_facts(rows) -> dict:
    settled = [e for e in rows if e.status == "settled" and e.net_return is not None]
    days = {(e.meta or {}).get("run_date") or e.created_at[:10] for e in settled}
    ex = [x for x in (_excess(e) for e in settled) if x is not None]
    briers = [e.brier for e in settled if e.brier is not None and not e.confidence_is_default]
    classes: dict[str, int] = {}
    for e in settled:
        c = (e.review or {}).get("error_class") if isinstance(e.review, dict) else None
        if c:
            classes[c] = classes.get(c, 0) + 1
    return {"settled": len(settled), "days": len(days),
            "mean_excess": mean(ex) if ex else None,
            "mean_brier": mean(briers) if briers else None,
            "win_rate": (sum(1 for e in settled if e.net_return > 0) / len(settled)) if settled else None,
            "top_class": max(sorted(classes), key=classes.get) if classes else None}


def _pct(v) -> str:
    return "n/a" if v is None else f"{v * 100:.2f}%"


def _split(groups: dict[str, list[float]]) -> tuple[str, str, dict[str, float]] | None:
    """(best, worst, means) over groups with at least MIN_GROUP rows; None below two."""
    means = {k: mean(v) for k, v in groups.items() if len(v) >= MIN_GROUP}
    if len(means) < 2:
        return None
    best, worst = max(sorted(means), key=means.get), min(sorted(means), key=means.get)
    return (best, worst, means) if means[best] > means[worst] else None


def treatment_options(rows) -> dict[str, dict]:
    """Treatments this shadow's settled rows support: {name: {"gap", "hint"}}."""
    data = [(e, x) for e in rows if e.status == "settled" and e.net_return is not None
            and (x := _excess(e)) is not None]
    groups: dict[str, dict[str, list[float]]] = {k: {} for k in ("direction", "momentum", "hold", "focus")}
    holds = sorted(e.hold_bars for e, _ in data)
    mid = holds[len(holds) // 2] if holds else 0
    for e, x in data:
        groups["direction"].setdefault(e.direction, []).append(x)
        groups["focus"].setdefault(e.ticker.upper(), []).append(x)
        groups["hold"].setdefault("short" if e.hold_bars < mid else "long", []).append(x)
        r20 = ((e.review or {}).get("regime") or {}).get("ret_20d") if isinstance(e.review, dict) else None
        if isinstance(r20, (int, float)) and r20 != 0:
            groups["momentum"].setdefault(
                "with" if (r20 > 0) == (e.direction == "long") else "against", []).append(x)
    out: dict[str, dict] = {"evidence": {"gap": 0.0, "hint": None}}
    for name, g in groups.items():
        s = _split(g)
        if s is None:
            continue
        best, worst, m = s
        fact = f"平均超额 {_pct(m[best])}（{len(g[best])} 条）对 {_pct(m[worst])}（{len(g[worst])} 条）"
        if name == "direction":
            hint = (f"只改方向：{_DIR[best]}比{_DIR[worst]}好，{fact}。默认只{_DIR[best]}；"
                    f"{_DIR[worst]}必须有明确反向催化，且确信度取最低档。")
        elif name == "momentum":
            if best != "with":             # the code baseline momentum20 is the other way round
                continue
            hint = (f"只改方向规则：顺 20 日趋势比逆势好，{fact}。默认方向与标的 20 日涨跌（20d）同号；"
                    "逆势单必须有明确反转催化，且确信度取最低档。")
        elif name == "hold":
            hint = (f"只改持有期：持有{'少于' if best == 'short' else '不少于'} {mid} 个交易日的记录更好，{fact}。"
                    f"默认持有期改为{'少于' if best == 'short' else '不少于'} {mid} 个交易日，止损和目标按新持有期调整。")
        else:
            hint = (f"只改标的范围：{best} 与 {worst} 差距最大，{fact}。停止交易 {worst}，"
                    f"优先从 {best} 和其余关注标的里选。")
        out[name] = {"gap": m[best] - m[worst], "hint": hint}
    return out


def pick_treatment(options: dict[str, dict], existing) -> str:
    """Least used treatment so far (trials before 2027-01-01 were all "evidence"),
    then the larger gap, then TREATMENTS order."""
    used: dict[str, int] = {}
    for t in existing:
        if t.kind == "beta":
            k = t.treatment or "evidence"
            used[k] = used.get(k, 0) + 1
    return min(options, key=lambda k: (used.get(k, 0), -options[k]["gap"], TREATMENTS.index(k)))


def candidates(store, *, today: str, folder: Path | None = None) -> list[dict]:
    """Eligible parents, worst first (no LLM, no writes)."""
    existing = trials_mod.load(folder)
    busy = {t.parent_id for t in existing if t.status == "running"}
    recent = {t.parent_id for t in existing
              if trials_mod.trading_days_between(t.started, today) < trials_mod.REPROPOSE_GAP_DAYS}
    by_src: dict[str, list] = {}
    for e in store.list(source_type="shadow"):
        by_src.setdefault(e.source_id, []).append(e)
    out = []
    for r in roster_mod.active():
        if r.shadow_id in busy or r.shadow_id in recent:
            continue
        f = shadow_facts(by_src.get(r.shadow_id, []))
        if f["settled"] < MIN_SETTLED or f["days"] < MIN_DAYS:
            continue
        if f["mean_excess"] is None or f["mean_excess"] >= 0:
            continue
        out.append({"shadow_id": r.shadow_id, **f,
                    "options": treatment_options(by_src.get(r.shadow_id, []))})
    out.sort(key=lambda c: (c["mean_excess"], -(c["mean_brier"] or 0.0), c["shadow_id"]))
    return out


def change_note(c: dict, treatment: str = "evidence") -> str:
    brier = "n/a" if c["mean_brier"] is None else f"{c['mean_brier']:.3f}"
    note = (f"[auto beta {c.get('week', '')}] 代码事实：{c['settled']} 条已结算、{c['days']} 个决策日，"
            f"平均超额收益 {_pct(c['mean_excess'])}，胜率 {_pct(c['win_rate'])}，平均 Brier {brier}。")
    hint = ((c.get("options") or {}).get(treatment) or {}).get("hint")
    if hint:
        return note + hint
    return note + CLASS_HINTS.get(c.get("top_class"), "针对最弱的指标修改方法论。")


async def run(store, *, today: str | None = None, folder: Path | None = None,
              call=None, dry_run: bool = False) -> dict:
    """Propose this weekend's beta trials. Returns {status, week, proposed, skipped, errors}."""
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    week = week_key(today)
    res = {"week": week, "proposed": [], "errors": [], "candidates": []}
    if not enabled():
        return {**res, "status": "disabled"}
    marker = _load_marker(folder)
    if week in marker and not dry_run:
        return {**res, "status": "already_done", "proposed": marker[week].get("proposed", [])}
    running = len(trials_mod.deciding(trials_mod.load(folder), today))
    slots = max(0, min(PER_RUN, trials_mod.MAX_RUNNING - running))
    cands = candidates(store, today=today, folder=folder)
    res["candidates"] = [c["shadow_id"] for c in cands]
    res["slots"] = slots
    if dry_run:
        return {**res, "status": "dry_run", "would_propose": res["candidates"][:slots],
                "facts": cands[:max(slots, 5)]}
    for c in cands:
        if len(res["proposed"]) >= slots:
            break
        try:
            kw = {"store": store, "today": today, "folder": folder}
            if call is not None:
                kw["call"] = call
            treatment = pick_treatment(c["options"], trials_mod.load(folder))
            t = await trials_mod.propose(c["shadow_id"], "beta",
                                         change_note({**c, "week": week}, treatment),
                                         treatment=treatment, **kw)
            res["proposed"].append({"trial_id": t.trial_id, "parent_id": t.parent_id,
                                    "treatment": treatment})
        except ValueError as e:          # refused by a limit or the format check
            logger.info("auto beta for %s not started: %s", c["shadow_id"], e)
            res["errors"].append({"shadow_id": c["shadow_id"], "error": str(e)[:200]})
        except Exception as e:           # LLM / network: retried next weekend run
            logger.warning("auto beta for %s failed", c["shadow_id"], exc_info=True)
            res["errors"].append({"shadow_id": c["shadow_id"], "error": type(e).__name__,
                                  "transient": True})
    if any(e.get("transient") for e in res["errors"]):
        return {**res, "status": "retry"}
    marker[week] = {"t": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "proposed": res["proposed"]}
    p = _marker_path(folder)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(dict(sorted(marker.items())[-26:]), ensure_ascii=False, indent=1),
                 encoding="utf-8")
    return {**res, "status": "done"}


def approval_message(t) -> tuple[str, str]:
    r = t.result or {}
    title = f"MarketMind 试验通过，待批准 {t.trial_id}"
    body = (f"{t.kind} 试验 {t.trial_id}（{t.parent_id}）判定通过：配对天数 {r.get('pairs')}，"
            f"日均差 {r.get('mean_diff')}，Holm 调整后 p = {r.get('p_holm')}。\n\n"
            f"改动说明：{t.note}\n\n"
            f"变体方法论：data/trials/{t.trial_id}/prompt.md\n\n"
            f"批准（写回方法论）：`python -m marketmind.shadows.v3.trials approve {t.trial_id}`\n\n"
            f"驳回：`python -m marketmind.shadows.v3.trials reject {t.trial_id}`\n\n"
            "系统不会自动采用，需要所有人批准。")
    return title, body


async def notify_passed(decided, send=None, enqueue=None) -> list[str]:
    """Push one approval request per newly passed trial; a push no channel delivered
    goes to the scheduler's retry queue. Returns the notified trial ids."""
    if send is None:
        from marketmind.alerts.notify import send
    out = []
    for t in decided:
        if t.status != "passed":
            continue
        title, body = approval_message(t)
        try:
            sent = await send(title, body)
        except Exception:
            logger.warning("approval push for %s failed", t.trial_id, exc_info=True)
            sent = [{"ok": False}]
        if sent and not any(r.get("ok") for r in sent):   # no channel configured: nothing to retry
            try:
                if enqueue is None:
                    from marketmind.scripts.scheduled_run import enqueue_push as enqueue
                enqueue(title, body)
            except OSError as e:
                logger.warning("approval push for %s not queued: %s", t.trial_id, type(e).__name__)
        out.append(t.trial_id)
    return out
