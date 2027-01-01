"""MarketMind pipeline orchestration — daily, shadows, settle, evidence, GUI runners.

Extracted from app.py to provide standalone execution paths. All functions
import directly from gateway, pipeline, and shadows.v3 modules — no dependency on app.py.
"""
from __future__ import annotations
import asyncio
import inspect
import json
import logging
import os
import time
from pathlib import Path
from marketmind.run_steps import RunSteps
from marketmind.runtime_paths import claude_dir

from marketmind.gateway.async_client import init_gateway

# ── StageTracker extracted to pipeline/stage_tracker.py ─────────────────
from marketmind.pipeline.stage_tracker import StageTracker, _report_stage_progress
_StageTracker = StageTracker  # backward-compat alias for interactive_orchestration.py

logger = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════════════
# Module-level globals (H1: pipeline separation)
# ══════════════════════════════════════════════════════════════════════════════

_shadow_task: "asyncio.Task | None" = None
_evidence_task: "asyncio.Task | None" = None
_playground_task: "asyncio.Task | None" = None

# Steps that failed inside a run which still finished. The daily / weekend runs
# return DEGRADED_EXIT when any are recorded, so the scheduler does not log "ok".
DEGRADED_EXIT = 3
_step_failures: list[str] = []


def _reset_step_failures() -> None:
    _step_failures.clear()


def _step_failed(step: str) -> None:
    if step not in _step_failures:
        _step_failures.append(step)


def _log_price_notes() -> None:
    """End of a daily / weekend run: one summary line for per-symbol price-data notes."""
    from marketmind.gateway.price_history import log_run_summary
    log_run_summary()


def _finish_exit_code(ret: int) -> int:
    """ret unchanged when it already signals failure or nothing degraded; else DEGRADED_EXIT,
    with a one-line `[degraded] a, b` summary."""
    if _step_failures:
        print(f"[degraded] {', '.join(_step_failures)}")
        if ret == 0:
            return DEGRADED_EXIT
    return ret

# Resonance (DSR/PBO) is not evaluated in the daily or the interactive path;
# both pass the NOT_EVALUATED marker (SPEC_v3 §5 step 7).


# ══════════════════════════════════════════════════════════════════════════════
# _archive_session — used by interactive mode
# ══════════════════════════════════════════════════════════════════════════════

async def _archive_session(config, l1_result, l2_result, l3_result, verdict: str) -> None:
    """Archive a pipeline session."""
    from datetime import datetime as dt
    from marketmind.storage.archivist import get_archivist
    with get_archivist(config.data_dir) as archivist:
        archivist.init_fts()
        archivist.index_document(
            date=dt.now().isoformat()[:10],
            category="daily_session",
            title="MarketMind Interactive",
            content=f"Interactive session: {getattr(l1_result, 'event_grade', 'N/A')} | "
                    f"{getattr(l2_result, 'macro_quadrant', 'N/A')} | resonance={verdict}",
        )


# ══════════════════════════════════════════════════════════════════════════════
# Shared pipeline step helpers
# ══════════════════════════════════════════════════════════════════════════════

async def _do_news_collection(config, tracker: StageTracker, mock: bool = False) -> list:
    tracker.advance(1, "Scout: fetching news from all sources...")
    from marketmind.pipeline.scout import fetch_all_sources
    # Mock runs must not touch the cross-run novelty cache, or they mark real
    # articles as already seen before the next live run.
    items = await fetch_all_sources(config, use_cross_run_cache=not mock) or []
    repeats = sum(getattr(i, "seen_before", False) for i in items)
    tracker.result(f"{len(items)} articles collected ({repeats} seen in last 72h, down-weighted)")
    return items


async def _do_flash_preprocessing(news_items: list, tracker: StageTracker) -> list:
    tracker.advance(2, "Flash: preprocessing signals...")
    from marketmind.pipeline.flash_preprocessor import preprocess_batch
    signals = await preprocess_batch(news_items[:50])
    _record_z0_flash(len(news_items[:50]), len(signals))
    tracker.result(f"{len(signals)} signals extracted")
    return signals


async def _do_l1_analysis(signals: list, news_items: list, tracker: StageTracker):
    tracker.advance(3, "Layer 1: narrative analysis...")
    from marketmind.pipeline.layer1_narrative import analyze_layer1
    result = await analyze_layer1(signals[:15], news_items, calibration_context="")
    if result is None:
        from marketmind.pipeline.layer1_narrative import Layer1Result
        result = Layer1Result.empty_default()
    _record_z0_l1(result)
    tracker.result(f"grade={result.event_grade}, quadrant={result.matrix_quadrant}")
    return result


# Market-context tickers L3 always reviews, so it has a cross-asset read even when
# L1/L2 surface nothing: broad equity indices (large/small cap, Dow), long Treasuries,
# precious metals, energy and agriculture. A deliberate, small curated list for
# market context only -- which tickers are tradable is decided by marketmind.universe.
CORE_L3_TICKERS: tuple[str, ...] = (
    "SPY", "QQQ", "IWM", "DIA", "TLT", "GLD", "SLV", "USO", "UNG", "DBA",
)


def _core_l3_tickers(limit: int = 10) -> list[str]:
    """Market-context tickers L3 always reviews (see CORE_L3_TICKERS)."""
    return list(CORE_L3_TICKERS[:limit])


async def _do_l2_l3_parallel(l1_result, tracker: StageTracker, extra_tickers: list | None = None):
    """L2 then L3. L3 reviews L2's ticker list (design spec §4.3: it receives the
    list, never L2's reasoning) plus the core market tickers. L3 is code-only and
    fast, so running it after L2 costs no LLM time."""
    tracker.advance(4, "Layer 2+3: fundamental + technical analysis...")
    from marketmind.pipeline.layer2_fundamental import analyze_layer2
    from marketmind.pipeline.layer3_technical import analyze_layer3
    l2 = await analyze_layer2(l1_result)
    if l2 is None:
        from marketmind.pipeline.layer2_fundamental import Layer2Result
        l2 = Layer2Result()
    l2_list = [str(t).strip().upper() for t in (l2.ticker_candidates or []) if str(t).strip()]
    # S10: cold-data anomaly proxies are a candidate source next to L2's picks
    l3 = await analyze_layer3(list(dict.fromkeys(l2_list + list(extra_tickers or []) + _core_l3_tickers())))
    if l3 is None:
        from marketmind.pipeline.layer3_technical import Layer3BatchResult
        l3 = Layer3BatchResult()
    # L2→L3 fallback: if L2 found tickers but L3 all red, flag for re-selection next run
    l2_tickers = set(l2.ticker_candidates or [])
    l3_green = {r.ticker for r in (l3.results or []) if getattr(r, 'light', 'red') == 'green'}
    if l2_tickers and not (l2_tickers & l3_green):
        tracker.result(f"L2: {len(l2.ticker_candidates)} candidates, "
                       f"L3: {len(l3.results)} tickers ({len(l3.green_lights)} green) "
                       f"[WARN: L2-L3 mismatch — all L2 picks are L3 red]")
    else:
        tracker.result(f"L2: {len(l2.ticker_candidates)} candidates, "
                       f"L3: {len(l3.results)} tickers ({len(l3.green_lights)} green)")
    return l2, l3


async def _do_fragility_scan(tracker: StageTracker):
    """Stage 7b: Market fragility scan — zero-LLM, fed with live inputs."""
    tracker.advance(7, "Fragility: scanning market thresholds...")
    from marketmind.pipeline.fragility_scanner import scan_fragility, FragilityReport
    from marketmind.gateway.fragility_inputs import fetch_fragility_inputs
    try:
        inputs = await fetch_fragility_inputs()
        report = await scan_fragility(inputs.values, unavailable=inputs.unavailable)
        score = report.overall_fragility_score
        tracker.result(f"fragility={'not evaluated' if score is None else f'{score:.2f}'}, "
                       f"crossed={len(report.crossed)}, evaluated={len(report.alerts)}, "
                       f"unavailable={len(report.unavailable)}")
        return report
    except Exception:
        logger.exception("Fragility scan failed")
        tracker.result("Fragility scan FAILED — not evaluated (see log)")
        return FragilityReport(alerts=[], crossed=[], warnings=[],
                               overall_fragility_score=None, staleness_warnings=[],
                               summary="fragility not evaluated (scan failed)",
                               unavailable={"*": "scan failed"})


def _resonance_not_evaluated():
    """SPEC_v3 §5 step 7: DSR/PBO is a promotion-review tool, not a daily gate.
    Downstream code still expects a ResonanceResult, so pass an explicit
    NOT_EVALUATED marker instead of a fabricated NO_SIGNAL."""
    from marketmind.pipeline.resonance import ResonanceResult
    return ResonanceResult(passed=False, dsr=0.0, pbo=0.0, forward_validation_ratio=0.0,
                           signal_count=0, dimensions_active=[], verdict="NOT_EVALUATED")


async def _do_red_team(l1_result, l2_result, selected_tickers: list, tracker: StageTracker):
    tracker.advance(6, "Red Team: adversarial challenge...")
    from marketmind.pipeline.red_team import run_red_team, RedTeamReport
    report = await run_red_team(l1_result.raw_analysis, l2_result.raw_analysis, selected_tickers)
    if report is None:
        tracker.result("Red Team timed out — returning empty report")
        return RedTeamReport()
    tracker.result(f"{len(report.challenges)} challenges, A-grade: {report.a_grade_count}")
    return report


async def _do_decision(l1_result, l2_result, l3_result, red_team, resonance,
                       fragility, tracker: StageTracker, discovery_text: str = "",
                       guard_context=None):
    tracker.advance(8, "Decision: synthesis...")
    from marketmind.pipeline.decision import generate_decision
    decision = await generate_decision(l1=l1_result, l2=l2_result, l3=l3_result,
                                        red_team=red_team, resonance=resonance,
                                        fragility=fragility, discovery_text=discovery_text,
                                        guard_context=guard_context)
    if decision is None:
        # @monitor returns None on timeout/exception. "No trade" must still be explicit.
        from marketmind.pipeline.decision import DecisionOutput, NoTradeCard, _pick_paper_trade
        logger.warning("Decision stage returned nothing (timeout or error) — explicit no-trade")
        decision = DecisionOutput(
            no_trade_card=NoTradeCard(
                thesis="Decision synthesis did not complete (timeout or error); defaulting to no trade.",
                supporting_evidence=["decision stage returned None — see log"],
                counterfactual="A completed decision synthesis with at least one validated card.",
                structural_advantages=["safe default when synthesis is unavailable"],
                no_trade_score=100.0,
            ),
            paper_trade=_pick_paper_trade(l1_result, l2_result, l3_result, red_team, resonance),
            summary="decision stage unavailable",
        )
    tracker.result(f"cards={len(decision.decision_cards)}, "
                   f"watch={len(getattr(decision, 'watch_cards', []) or [])}, "
                   f"no_trade={'present' if decision.no_trade_card else 'none'}")
    return decision


async def _do_daily_archive(config, l1_result, l2_result, resonance, tracker: StageTracker) -> None:
    tracker.advance(9, "Archive: saving session...")
    from datetime import datetime as dt
    from marketmind.storage.archivist import get_archivist
    with get_archivist(config.data_dir) as a:
        a.init_fts()
        a.index_document(
            date=dt.now().isoformat()[:10],
            category="daily_session",
            title="MarketMind Daily",
            content=f"MarketMind daily: {getattr(l1_result, 'event_grade', 'E')} | "
                    f"{getattr(l2_result, 'macro_quadrant', 'unknown')} | "
                    f"resonance={getattr(resonance, 'verdict', 'unknown')}",
        )
    tracker.result("Session archived")


def _record_z0_flash(input_count: int, signal_count: int) -> None:
    """Z0: append Flash batch metrics to baseline.jsonl."""
    import json as _j, os as _o
    from datetime import datetime, timezone
    try:
        d = str(claude_dir() / "metrics")
        _o.makedirs(d, exist_ok=True)
        r = {"timestamp": datetime.now(timezone.utc).isoformat(), "type": "flash",
             "articles_in": input_count, "signals_out": signal_count}
        with open(_o.path.join(d, "baseline.jsonl"), "a", encoding="utf-8") as f:
            f.write(_j.dumps(r, ensure_ascii=False) + "\n")
    except Exception:
        logger.debug("_record_z0_flash: non-blocking step failed", exc_info=True)


def _record_z0_l1(l1_result) -> None:
    """Z0: append L1 analysis metrics to baseline.jsonl."""
    import json as _j, os as _o
    from datetime import datetime, timezone
    try:
        d = str(claude_dir() / "metrics")
        _o.makedirs(d, exist_ok=True)
        r = {"timestamp": datetime.now(timezone.utc).isoformat(), "type": "l1",
             "event_grade": getattr(l1_result, "event_grade", "N/A"),
             "matrix_quadrant": getattr(l1_result, "matrix_quadrant", "N/A"),
             "sentiment": getattr(l1_result, "sentiment_direction", "N/A")}
        with open(_o.path.join(d, "baseline.jsonl"), "a", encoding="utf-8") as f:
            f.write(_j.dumps(r, ensure_ascii=False) + "\n")
    except Exception:
        logger.debug("_record_z0_l1: non-blocking step failed", exc_info=True)


# ══════════════════════════════════════════════════════════════════════════════
# Pipeline execution functions
# ══════════════════════════════════════════════════════════════════════════════

async def preload_universe() -> None:
    """Load the tradable universe off the event loop: its first download is a blocking
    HTTP call that guard / ledger / shadows would otherwise make from inside async code."""
    from marketmind.universe import get_equity_universe
    await asyncio.to_thread(get_equity_universe)


async def run_daily(config, mock: bool = False, verbose: bool = False,
                     shadow_count: int | None = None, steps: RunSteps | None = None) -> int:
    """Execute full daily analysis pipeline.

    S3 shadows (marketmind.shadows.v3) run as a non-blocking background task
    so the main pipeline completes and displays results without waiting for them.
    `steps` (scheduled runs only): steps an earlier attempt of the same day finished
    are skipped (see _resume_skip); news is fetched only if a step still needs it.
    """
    init_gateway(config.deepseek_api_key, config.deepseek_base_url)
    from marketmind.gateway.async_client import set_mock_mode
    set_mock_mode(mock)
    steps = steps or RunSteps()

    tracker = StageTracker(verbose)
    global _shadow_task
    from marketmind.gateway import usage_tracker
    usage_tracker.reset()
    _reset_step_failures()
    global _shadow_entry_count
    _shadow_entry_count = None
    await preload_universe()

    # Settle whatever in the ledger has come due before making new calls (SPEC_v3 §7)
    if not mock:
        await _step(steps, "settle", settle_ledger, config, labels=("ledger settle",))
        await _step(steps, "calibration", calibration_step, config)

    main_rec = _resume_skip(steps, "main")
    want_shadows = (config.shadow.shadows_enabled and shadow_count != 0 and not mock
                    and _resume_skip(steps, "shadows") is None)
    want_playground = not mock and _resume_skip(steps, "playground") is None
    want_evidence = not mock and _resume_skip(steps, "evidence") is None

    # Step 1: Scout (every step below that still has to run reads today's news)
    news_items: list = []
    if main_rec is None or want_shadows or want_playground or want_evidence:
        news_items = await _do_news_collection(config, tracker, mock=mock)
        if not mock and main_rec is None:
            from marketmind.reports.daily import save_headlines
            save_headlines(news_items or [])

    # S10 cold-data discovery: code-only, in the background until L3 needs its tickers.
    discovery_task = (asyncio.create_task(run_discovery_step(news_items))
                      if not mock and main_rec is None else None)

    # S3 shadows: forced daily decisions into the ledger, in parallel with the main
    # pipeline; they see only news and prices, never main-pipeline output (§3.5).
    if want_shadows:
        _shadow_task = asyncio.create_task(_background_step(
            steps, "shadows", run_v3_shadows(config, news_items, shadow_count), _shadows_finished))
        print("  [shadows] daily decisions launched in background")
    # S8 Playground candidates: their calls go into the ledger, in the background.
    if want_playground:
        global _playground_task
        _playground_task = asyncio.create_task(_background_step(
            steps, "playground", run_playground(config, news_items), lambda r: r is not None))
    # S5 evidence layer: news claims checked against primary data, in the background.
    if want_evidence:
        global _evidence_task
        _evidence_task = asyncio.create_task(_background_step(
            steps, "evidence", run_evidence(config, news_items), _evidence_finished))
        print("  [evidence] claim checks launched in background")

    decision = discovery = None
    if main_rec is None:
        before = set(_step_failures)
        decision, discovery = await _main_chain(config, tracker, news_items, discovery_task, mock)
        watch = _watch_items_or_none(decision, discovery)
        new = set(_step_failures) - before
        # Done once today's calls are in the ledger: a rerun would write a different brief
        # while the ledger keeps the first submission. Discovery failures are carried.
        if "ledger record" not in new:
            steps.mark("main", watch_items=watch, failed=sorted(new & set(MAIN_CARRIED_FAILURES)))
    else:
        watch = main_rec.get("watch_items")

    if not mock:
        await _step(steps, "missed_path", _record_missed_path, config)        # reads the brief file
        await _step(steps, "watchlist", watchlist_step, config, decision, discovery, items=watch)

    # Trigger weekly audit if due (at most once per ISO week, own marker; never from a
    # mock run, whose marker would block the real run of that week)
    if not mock:
        await _maybe_run_weekly_audit(Path(config.data_dir))

    print(f"  [tokens] {usage_tracker.summary_line()}")
    print("\nMarketMind daily pipeline complete.")
    _report_stage_progress(9, "Pipeline complete", "done")
    if _shadow_task and not _shadow_task.done():
        print("(Shadow ecosystem still running in background)")
    return 0


async def _main_chain(config, tracker: StageTracker, news_items: list, discovery_task, mock: bool):
    """Flash -> L1 -> L2/L3 -> red team -> fragility -> decision -> archive, brief and
    ledger record, pipeline metrics. Returns (decision, discovery). One resumable step:
    every stage hands in-memory results to the next."""
    signals = await _do_flash_preprocessing(news_items, tracker)
    l1_result = await _do_l1_analysis(signals, news_items, tracker)

    # Gate: L1 early terminate — if nothing actionable, skip expensive downstream stages
    skip_to_decision = (
        l1_result.event_grade == 'E'
        and l1_result.matrix_quadrant in ('observe_skip',)
        and len(signals) == 0
    )
    resonance = _resonance_not_evaluated()
    discovery = await _await_discovery(discovery_task)
    discovery_tickers = _discovery_tickers(discovery)
    if skip_to_decision:
        tracker.advance(4, "No actionable signals (grade=E, observe_skip, 0 signals) — "
                           "skipping L2+Shadows+RedTeam (LLM); L3 + fragility still run (code-only)")
        from marketmind.pipeline.layer2_fundamental import Layer2Result
        from marketmind.pipeline.layer3_technical import analyze_layer3
        from marketmind.pipeline.red_team import RedTeamReport
        l2_result = Layer2Result()
        l3_result = await analyze_layer3(_core_l3_tickers() + discovery_tickers)
        red_team = RedTeamReport()
        tracker.result(f"L3 market context: {len(l3_result.results)} tickers, "
                       f"{len(l3_result.green_lights)} green")
        fragility = await _do_fragility_scan(tracker)
    else:
        # Step 4: L2+L3
        l2_result, l3_result = await _do_l2_l3_parallel(l1_result, tracker, discovery_tickers)

        # Steps 6-7b: Red Team → Fragility (Resonance moved to promotion review, SPEC_v3 §5)
        red_team = await _do_red_team(l1_result, l2_result, l2_result.ticker_candidates, tracker)
        fragility = await _do_fragility_scan(tracker)

    # Step 8: Decision — always runs (with fragility + per-stage calibration)
    decision = await _do_decision(l1_result, l2_result, l3_result, red_team, resonance,
                                   fragility, tracker, discovery_text=_discovery_text(discovery),
                                   guard_context=None if mock else _main_guard_context(config, discovery))
    await _do_daily_archive(config, l1_result, l2_result, resonance, tracker)

    # Mock runs must not overwrite today's real brief or calibration record
    # (a mock smoke test on 2026-09-28 replaced that day's real brief).
    if not mock:
        # Save today's prediction for tomorrow's calibration feedback loop
        _save_daily_prediction(l1_result, l2_result, l3_result, decision)

        # Save full reasoning brief for dashboard drill-down
        _save_decision_brief(l1_result, l2_result, l3_result, red_team, resonance,
                             decision, fragility=fragility)

        # Every card / forced paper trade goes into the unified ledger (mock runs never do)
        await _record_to_ledger(config, decision, l3_result, discovery)

    # Record pipeline metrics for weekly tactical audit
    _record_pipeline_metrics(
        flash_results=signals, l1_result=l1_result, l2_result=l2_result,
        l3_result=l3_result, red_team_report=red_team, resonance=resonance,
        decision=decision, mock=mock,
    )
    return decision, discovery


# ── Resume after an interrupted attempt (docs/AUTOMATION.md "断点续跑", 2026-10-02) ──
# What a retry of the same day does with a step an earlier attempt finished:
#   settle       skipped: settlements are in the ledger; tomorrow settles what came due since.
#   main         skipped once today's calls are recorded (the ledger keeps the first
#                submission, so a rerun would only spend tokens and overwrite the brief);
#                its watch items are kept in the marker for the watchlist step.
#   shadows      skipped when the run finished with no shadow missed; otherwise rerun
#                (the runner itself skips shadows already recorded today, no LLM call).
#   playground   skipped when it finished; evidence when ok / skipped / no news.
#   missed_path  own step: reads today's brief from disk.
#   watchlist    own step: adds the stored watch items, then checks every item.
#   holdings, promotion, trend, alerts, ecosystem, app charts, daily report: each
#                writes to disk / the ledger or pushes; skipped once finished (no second
#                daily-report push). App charts is auxiliary: its failure does not degrade
#                the run but leaves the step unmarked, so any later attempt retries it.
#   news         never marked: in memory only, fetched when any step above still runs.
#   weekly audit keeps its own per-week marker.
MAIN_CARRIED_FAILURES = ("discovery", "discovery timeout")


def _resume_skip(steps: RunSteps, name: str) -> dict | None:
    """The marker when an earlier attempt today finished `name` (prints the resume line
    and carries the failures it recorded into this attempt's [degraded] line), else None."""
    rec = steps.done(name)
    if rec is None:
        return None
    print(f"[resume] skipped {name} (finished {rec.get('t', '?')})")
    for failure in rec.get("failed") or []:
        _step_failed(str(failure))
    return rec


async def _step(steps: RunSteps, name: str, fn, *args, labels: tuple[str, ...] | None = None,
                finished=None, **kw):
    """Run one resumable step unless an earlier attempt today finished it. Marked done
    only when it returned without recording one of its own failure `labels` (default:
    its name) and, when given, `finished(result)` is true; an exception propagates unmarked."""
    if _resume_skip(steps, name) is not None:
        return None
    before = set(_step_failures)
    result = fn(*args, **kw)
    if inspect.isawaitable(result):
        result = await result
    if (not (set(_step_failures) - before) & set(labels or (name,))
            and (finished is None or finished(result))):
        steps.mark(name)
    return result


def _not_false(result) -> bool:
    """`finished` for steps that return False on a non-degrading failure."""
    return result is not False


async def _background_step(steps: RunSteps, name: str, coro, finished):
    """Body of a background task: marks `name` done only when the coroutine returned a
    result `finished` accepts; an exception propagates to _await_background unmarked."""
    result = await coro
    if finished(result):
        steps.mark(name)
    return result


def _shadows_finished(report) -> bool:
    return report is not None and not any(
        getattr(r, "status", None) == "missed" for r in getattr(report, "results", []))


def _evidence_finished(report) -> bool:
    return report is not None and getattr(report, "status", None) in ("ok", "skipped", "no_news")


def _watch_items_or_none(decision, discovery) -> list | None:
    try:
        return watch_items(decision, discovery)
    except Exception:
        logger.warning("watch items not built; a resumed run adds none", exc_info=True)
        return None


def _main_guard_context(config, discovery: dict | None = None):
    """Stop-cooldown / bear-trend / news-origin inputs for the main pipeline's decision
    guard (owner 2026-11-20, 2027-01-01). Fails open: None (rules not run) if even loading breaks."""
    from marketmind.pipeline.decision_guard import load_main_guard_context, news_cards_allowed
    try:
        ctx = load_main_guard_context(_data_dir(config))
        if not news_cards_allowed():
            ctx.anomaly_longs = _anomaly_longs(discovery)
        return ctx
    except Exception:
        logger.error("Main guard context not loaded; stop cooldown and bear protection "
                     "skipped today", exc_info=True)
        return None


def _ledger_store(config):
    from marketmind.ledger.store import LedgerStore
    return LedgerStore(Path(config.data_dir) / "ledger.db")


async def settle_ledger(config) -> str:
    """Settle due ledger records; never blocks the pipeline, but failures are logged."""
    try:
        from marketmind.ledger.prices import HistoryPriceSource
        from marketmind.ledger.settlement import settle_all
        report = await settle_all(_ledger_store(config), HistoryPriceSource())
        print(f"  [ledger] {report.summary()}")
        return report.summary()
    except Exception:
        logger.error("Ledger settlement failed (records stay unsettled)", exc_info=True)
        _step_failed("ledger settle")
        return "ledger settlement failed"


async def _record_to_ledger(config, decision, l3_result, discovery: dict | None = None) -> None:
    try:
        from marketmind.ledger.prices import HistoryPriceSource
        from marketmind.ledger.recorder import record_main_decision
        ids = await record_main_decision(decision, l3_result, _ledger_store(config),
                                         HistoryPriceSource(), origins=_discovery_origins(discovery))
        print(f"  [ledger] recorded {len(ids)} entr{'y' if len(ids) == 1 else 'ies'}")
    except Exception:
        logger.error("Ledger recording failed — today's calls are NOT in the ledger", exc_info=True)
        _step_failed("ledger record")


def _save_daily_prediction(l1_result, l2_result, l3_result, decision) -> None:
    """Persist today's pipeline output for next-day calibration (all stages)."""
    try:
        from datetime import datetime as _dt, timezone as _tz
        from marketmind.pipeline.daily_calibration import DailyPrediction, save_prediction
        pred = DailyPrediction(
            date=_dt.now(_tz.utc).strftime("%Y-%m-%d"),
            l1_grade=getattr(l1_result, "event_grade", "E"),
            l1_quadrant=getattr(l1_result, "matrix_quadrant", "observe_skip"),
            l1_direction=getattr(l1_result, "sentiment_direction", "neutral"),
            ticker_candidates=getattr(l2_result, "ticker_candidates", []) or [],
            decisions=[
                {"ticker": c.ticker, "direction": c.direction}
                for c in getattr(decision, "decision_cards", [])
            ],
            # Per-stage outcomes for calibration
            l2_sectors=getattr(l2_result, "sector_shortlist", []) or [],
            l2_sector_directions=getattr(l2_result, "sector_directions", {}) or {},
            l3_green_tickers=[
                r.ticker for r in (getattr(l3_result, "results", []) or [])
                if getattr(r, "light", "red") == "green"
            ],
            l3_red_tickers=[
                r.ticker for r in (getattr(l3_result, "results", []) or [])
                if getattr(r, "light", "red") == "red"
            ],
            decision_no_trade=getattr(decision, "no_trade_card", None) is not None,
        )
        save_prediction(pred)
    except Exception:
        logger.warning("_save_daily_prediction: non-blocking step failed", exc_info=True)


def _save_decision_brief(l1_result, l2_result, l3_result, red_team, resonance, decision,
                          fragility=None) -> None:
    """Save full reasoning chain for dashboard drill-down."""
    import json
    from datetime import datetime as _dt, timezone as _tz
    from pathlib import Path
    from marketmind.gateway import usage_tracker

    try:
        today = _dt.now(_tz.utc).strftime("%Y-%m-%d")
        brief_dir = claude_dir() / "briefs"
        brief_dir.mkdir(parents=True, exist_ok=True)

        # L1
        l1_text = ""
        if l1_result:
            l1_text = getattr(l1_result, 'raw_analysis', '') or ''
        # L2
        l2_tickers = []
        if l2_result:
            candidates = getattr(l2_result, 'ticker_candidates', []) or []
            l2_tickers = [str(t) for t in candidates[:10]]
        # L3
        l3_green = []
        l3_yellow = []
        l3_red = []
        if l3_result:
            for r in getattr(l3_result, 'green_lights', []) or []:
                l3_green.append(getattr(r, 'ticker', '?'))
            for r in getattr(l3_result, 'yellow_lights', []) or []:
                l3_yellow.append(getattr(r, 'ticker', '?'))
            for r in getattr(l3_result, 'red_lights', []) or []:
                l3_red.append(getattr(r, 'ticker', '?'))
        # Red Team
        rt_challenges = []
        if red_team:
            for c in getattr(red_team, 'challenges', []) or []:
                rt_challenges.append({
                    "severity": getattr(c, 'severity', 'medium'),
                    "challenge": getattr(c, 'challenge', '')[:300],
                })
        # Resonance
        res_verdict = ""
        res_dsr = 0.0
        if resonance:
            res_verdict = getattr(resonance, 'verdict', '') or ''
            res_dsr = getattr(resonance, 'dsr', 0.0) or 0.0
        # Decision
        from dataclasses import asdict, is_dataclass
        dec_summary = ""
        dec_cards = []
        has_no_trade = False
        no_trade_thesis = ""
        if decision:
            dec_summary = getattr(decision, 'summary', '') or ''
            for c in getattr(decision, 'decision_cards', []) or []:
                full = asdict(c) if is_dataclass(c) else {}
                dec_cards.append({
                    **full,
                    # legacy keys the dashboard reads; "confidence" is the card's stated
                    # probability (None when unstated), never the position size
                    "ticker": getattr(c, 'ticker', ''),
                    "direction": getattr(c, 'direction', ''),
                    "confidence": getattr(c, 'confidence', None),
                    "thesis": getattr(c, 'thesis', '')[:200],
                })
            ntc = getattr(decision, 'no_trade_card', None)
            if ntc:
                has_no_trade = True
                no_trade_thesis = getattr(ntc, 'thesis', '') or ''
                if not dec_cards:
                    dec_summary = no_trade_thesis or dec_summary

        # Paper trade (virtual investment when no_trade)
        paper_trade = None
        pt = getattr(decision, 'paper_trade', None)
        if pt:
            paper_trade = {
                "ticker": pt.ticker,
                "direction": pt.direction,
                "confidence": pt.confidence,
                "thesis": pt.thesis,
                "source": pt.source,
            }

        # Fragility
        fragility_score = None  # None = not evaluated (never shown as 0 = "no fragility")
        fragility_crossed = 0
        if fragility:
            fragility_score = getattr(fragility, 'overall_fragility_score', None)
            fragility_crossed = len(getattr(fragility, 'crossed', []) or [])

        brief = {
            "date": today,
            "has_no_trade": has_no_trade,
            "decision_summary": dec_summary[:2000],
            "no_trade_thesis": no_trade_thesis[:1000],
            "decision_cards": dec_cards,
            "watch_cards": [{"ticker": w.ticker, "direction": w.direction, "thesis": w.thesis,
                             "conditions": w.conditions, "invalidation": w.invalidation,
                             "expiry_days": w.expiry_days,
                             "guard_reason": getattr(w, "guard_reason", "")}
                            for w in (getattr(decision, "watch_cards", None) or [])],
            # main-pipeline guard rules (owner 2026-11-20): downgrades, fail-open notes
            "main_guard": getattr(decision, "main_guard", None) if decision else None,
            "decision_raw": getattr(decision, 'raw_response', '') if decision else '',
            "l3_details": [getattr(r, 'raw_analysis', '') for r in (getattr(l3_result, 'results', []) or [])],
            "l1_analysis": l1_text[:1500],
            "l2_ticker_candidates": l2_tickers,
            "l3_green": l3_green,
            "l3_yellow": l3_yellow,
            "l3_red": l3_red,
            "red_team_challenges": rt_challenges,
            "resonance_verdict": res_verdict,
            "resonance_dsr": res_dsr,
            "fragility_score": fragility_score,
            "fragility_crossed": fragility_crossed,
            "fragility_summary": getattr(fragility, 'summary', '') if fragility else '',
            "fragility_unavailable": getattr(fragility, 'unavailable', {}) if fragility else {},
            "paper_trade": paper_trade,
            # LLM tokens so far this run; background shadows count under "other"
            "token_usage": usage_tracker.snapshot(),
        }
        fpath = brief_dir / f"{today}.json"
        with open(fpath, "w", encoding="utf-8") as f:
            json.dump(brief, f, ensure_ascii=False, indent=2)
    except Exception:
        logger.warning("_save_decision_brief: non-blocking step failed", exc_info=True)


def _record_pipeline_metrics(flash_results=None, l1_result=None, l2_result=None,
                             l3_result=None, red_team_report=None, resonance=None,
                             decision=None, mock: bool = False) -> None:
    """Record daily pipeline metrics for weekly tactical audit."""
    try:
        from marketmind.pipeline.pipeline_metrics import (
            PipelineMetrics, collect_metrics_from_session, record_metrics,
        )
        m = collect_metrics_from_session(
            flash_results=flash_results, l1_result=l1_result, l2_result=l2_result,
            l3_result=l3_result, red_team_report=red_team_report, resonance=resonance,
            decision=decision, mock=mock,
        )
        record_metrics(m)
    except Exception:
        logger.warning("_record_pipeline_metrics: non-blocking step failed", exc_info=True)


def _weekly_audit_marker(data_dir: Path, today=None) -> Path:
    """data/weekly_audit/<ISO year>-W<week>.done"""
    from datetime import datetime as _dt, timezone as _tz
    year, week, _ = (today or _dt.now(_tz.utc).date()).isocalendar()
    return Path(data_dir) / "weekly_audit" / f"{year}-W{week:02d}.done"


async def _maybe_run_weekly_audit(data_dir: Path | None = None) -> None:
    """Run the weekly tactical audit at most once per ISO week.

    A week's marker (data/weekly_audit/<year>-W<week>.done) is written when the
    audit is attempted, whatever its result: an audit that finds nothing used to
    leave no trace and re-ran its Flash call every day."""
    from datetime import datetime as _dt, timezone as _tz, timedelta

    marker = _weekly_audit_marker(data_dir) if data_dir is not None else None
    if marker is not None:
        if marker.exists():
            return
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(_dt.now(_tz.utc).isoformat(timespec="seconds"), encoding="utf-8")
        except OSError:
            logger.warning("weekly audit marker not written; skipping the audit", exc_info=True)
            return

    audit_dir = claude_dir() / "metrics"
    audit_path = audit_dir / "weekly_audit_latest.json"

    if audit_path.exists():
        try:
            with open(audit_path, "r", encoding="utf-8") as f:
                last = __import__('json').loads(f.read())
            last_date = last.get("week_end", "")
            if last_date:
                last_dt = _dt.strptime(last_date, "%Y-%m-%d").date()
                if (_dt.now(_tz.utc).date() - last_dt).days < 7:
                    return  # Not due yet
        except Exception:
            logger.warning("_maybe_run_weekly_audit: non-blocking step failed", exc_info=True)

    try:
        from marketmind.pipeline.weekly_tactical_audit import (
            run_weekly_audit, save_latest_audit,
        )
        result = await run_weekly_audit()
        if result and result.suggestions:
            save_latest_audit(result)
            logger.info("Weekly audit complete: %d suggestions", len(result.suggestions))
    except Exception:
        logger.warning("_maybe_run_weekly_audit: non-blocking step failed", exc_info=True)

    # Layer 3: Cross-stage attribution (when direction accuracy is poor)
    try:
        from marketmind.pipeline.methodology_evolution import run_cross_stage_attribution
        from marketmind.pipeline.pipeline_metrics import load_recent_metrics
        metrics = load_recent_metrics(days=30)
        attrib_batch = await run_cross_stage_attribution(metrics)
        if attrib_batch and attrib_batch.attributions:
            for attr in attrib_batch.attributions:
                logger.info("Attribution: %s (confidence=%.2f) — %s",
                            attr.primary_failure_stage, attr.confidence,
                            attr.evidence[:150])
            if attrib_batch.hypotheses:
                logger.info("Attribution: %d hypotheses generated for RuleValidator",
                            len(attrib_batch.hypotheses))
    except Exception:
        logger.warning("_maybe_run_weekly_audit: non-blocking step failed", exc_info=True)


async def run_v3_shadows(config, news_items: list, limit: int | None = None):
    """S3 daily shadow decisions -> ledger; prints a one-line summary."""
    from marketmind.shadows.v3 import roster
    from marketmind.shadows.v3.runner import default_report_dir, run_shadow_day
    global _shadow_entry_count
    entries = roster.active()
    if limit:
        entries = entries[:limit]
    else:
        entries = entries + await _temp_shadow_entries(news_items, entries)
    _shadow_entry_count = len(entries)
    report = await run_shadow_day(_ledger_store(config), news_items, entries=entries,
                                  report_dir=default_report_dir())
    print(f"  [shadows] {report.summary()}")
    return report


async def _temp_shadow_entries(news_items: list, long_term: list) -> list:
    """S7 temporary shadows that trade today: event shadows (detected now) + running trials."""
    from marketmind.gateway.price_history import get_price_histories
    from marketmind.shadows.v3 import temp_event, trials
    out = []
    try:
        tickers = sorted({t for e in long_term for t in e.watchlist})
        histories = await get_price_histories(tickers)      # shared cache with the shadow run
        summary = await temp_event.daily_events(news_items, histories)
        if summary.get("spawned"):
            print(f"  [temp_event] new: {'; '.join(summary['spawned'])}")
        today = summary["date"]
        out += temp_event.roster_entries(temp_event.load(), today)
    except Exception:
        logger.warning("event shadows unavailable today", exc_info=True)
    try:
        out += trials.roster_entries()
    except Exception:
        logger.warning("trial shadows unavailable today", exc_info=True)
    return out


def _record_missed_path(config) -> None:
    """S7 missed_path: main-pipeline candidates not traded, from today's brief."""
    import json
    from datetime import datetime as _dt, timezone as _tz
    from marketmind.shadows.v3 import missed_path
    today = _dt.now(_tz.utc).strftime("%Y-%m-%d")
    path = claude_dir() / "briefs" / f"{today}.json"
    try:
        brief = json.loads(path.read_text(encoding="utf-8"))
        ids = missed_path.record(_ledger_store(config), brief, today=today)
        print(f"  [missed_path] {len(ids)} passed-over candidates recorded")
    except Exception:
        logger.warning("missed_path not recorded", exc_info=True)
        _step_failed("missed_path")


async def promotion_step(config) -> None:
    """S7: promotion ladder (writes data/advisors.json), trial verdicts, new challengers."""
    from marketmind.promotion.runner import run_promotion
    from marketmind.shadows.v3 import trials
    store = _ledger_store(config)
    try:
        from marketmind.shadows.v3 import roster as _roster
        candidates = playground_candidates()
        active = {r.shadow_id for r in _roster.active()} | {c.shadow_id for c in candidates}
        summary = run_promotion(store, data_dir=Path(config.data_dir),
                                roster=tuple(_roster.ROSTER) + tuple(candidates), active_ids=active)
        print(f"  [promotion] stages {summary.get('stages')}; advisors {len(summary.get('advisors', []))}")
    except Exception:
        logger.warning("promotion review failed", exc_info=True)
        print("  [promotion] failed (see log)")
        _step_failed("promotion")
        return
    try:
        decided = trials.evaluate(store)
        for t in decided:
            print(f"  [trials] {t.trial_id} ({t.kind} of {t.parent_id}): {t.status}")
        await _notify_passed_trials(decided)
        for ev in summary.get("events", []):
            if ev.get("type") != "challenge":
                continue
            try:
                t = await trials.propose(ev["shadow_id"], "challenger",
                                         "连续 3 个评估期综合分在后 20%：针对最弱的指标修改方法论。"
                                         + (f"指标：{ev.get('detail')}" if ev.get("detail") else ""),
                                         store=store)
                print(f"  [trials] challenger {t.trial_id} started for {t.parent_id}")
            except ValueError as e:
                print(f"  [trials] challenger for {ev['shadow_id']} not started: {e}")
    except Exception:
        logger.warning("trial step failed", exc_info=True)
        _step_failed("trials")


async def _notify_passed_trials(decided) -> None:
    """S9 step 1: a passed trial asks the owner for approval on WeChat (never adopted
    automatically). evaluate() returns each verdict once, so each pass is pushed once."""
    from marketmind.shadows.v3 import auto_beta
    try:
        ids = await auto_beta.notify_passed(decided)
    except Exception:
        logger.warning("trial approval push failed", exc_info=True)
        return
    if ids:
        print(f"  [trials] approval requested: {', '.join(ids)}")


def _data_dir(config) -> Path:
    return Path(getattr(config, "data_dir", None) or os.getenv("MARKETMIND_DATA_DIR", "data"))


def calibration_step(config) -> None:
    """S9 step 1: global confidence calibration -> data/calibration/latest.json, after
    settlement. Annotation only (no position, sizing, settlement or alert uses it)."""
    from marketmind.ledger import calibration
    try:
        s = calibration.refresh(_ledger_store(config), _data_dir(config) / "calibration")
    except Exception:
        logger.warning("calibration refresh failed", exc_info=True)
        print("  [calibration] failed (see log)")
        _step_failed("calibration")
        return
    print(f"  [calibration] {s['line']}")


async def auto_beta_step(config) -> None:
    """S9 step 1 (weekend run): automatic beta trials for the worst long-term shadows
    (shadows/v3/auto_beta.py; MARKETMIND_AUTO_BETA=0 turns it off). An LLM failure
    leaves the step unmarked, so a later attempt retries it."""
    from marketmind.shadows.v3 import auto_beta
    try:
        res = await auto_beta.run(_ledger_store(config),
                                  folder=_data_dir(config) / "trials")
    except Exception:
        logger.warning("auto beta step failed", exc_info=True)
        print("  [auto beta] failed (see log)")
        _step_failed("auto beta")
        return
    started = ", ".join(f"{p['trial_id']} ({p['parent_id']})" for p in res["proposed"]) or "none"
    print(f"  [auto beta] {res['status']} {res['week']}: started {started}"
          + (f"; not started: {len(res['errors'])}" if res["errors"] else ""))
    if res["status"] == "retry":
        _step_failed("auto beta")


async def run_playground(config, news_items: list):
    """S8: Playground agents -> ledger as promotion candidates (docs/S8_DESIGN.md)."""
    from marketmind.playground.agent_manifest import discover_agents
    from marketmind.playground.ledger_bridge import record_run
    from marketmind.playground.playground_runner import DEFAULT_PLAYGROUND_DIR, run_all_agents
    try:
        result = await run_all_agents(news_items=news_items, fetch_playground_sources=True)
        manifests = {m.agent_id: m for m in discover_agents(DEFAULT_PLAYGROUND_DIR)}
        summary = await record_run(_ledger_store(config), result, manifests)
    except Exception:
        logger.warning("playground run failed", exc_info=True)
        print("  [playground] failed (see log)")
        _step_failed("playground")
        return None
    n = sum(len(v) for v in summary["recorded"].values())
    print(f"  [playground] {result.agents_succeeded}/{result.agents_attempted} agents, "
          f"{n} calls to ledger" + (f"; dropped {len(summary['dropped'])}" if summary["dropped"] else ""))
    return summary


def playground_candidates() -> list:
    """Playground agents as roster-like entries for the promotion ladder."""
    from marketmind.playground.agent_manifest import discover_agents
    from marketmind.playground.playground_runner import DEFAULT_PLAYGROUND_DIR
    from marketmind.shadows.v3.roster import RosterEntry
    return [RosterEntry(shadow_id=f"playground:{m.agent_id}", name=f"pg_{m.agent_id}",
                        display_name=f"{m.display_name}（Playground）", group="playground",
                        domain=m.description[:60], watchlist=tuple(m.domain_universe),
                        domain_benchmark=m.domain_benchmark, source_type="playground",
                        prompt_text="(playground adapter)")
            for m in discover_agents(DEFAULT_PLAYGROUND_DIR)]


DISCOVERY_WAIT_S = 300
ANOMALY_WATCH_MAX = 5              # anomaly-origin watch items added per run


async def run_discovery_step(news_items: list, registry=None) -> dict | None:
    """S10 §1-2: cold official series -> anomalies -> how much the proxies already moved."""
    from marketmind.discovery.runner import run_discovery
    try:
        report = await run_discovery(news_items, registry=registry)
    except Exception:
        logger.warning("discovery scan failed", exc_info=True)
        print("  [discovery] failed (see log)")
        _step_failed("discovery")
        return None
    c = report.get("counts") or {}
    print(f"  [discovery] {c.get('ok', 0)}/{c.get('series', 0)} series, "
          f"{c.get('anomalies', 0)} anomalies ({c.get('cold', 0)} cold), "
          f"{c.get('unavailable', 0)} unavailable")
    return report


async def _await_discovery(task) -> dict | None:
    if task is None:
        return None
    try:
        return await asyncio.wait_for(task, timeout=DISCOVERY_WAIT_S)
    except asyncio.TimeoutError:
        logger.warning("discovery scan timed out after %ss; the main pipeline goes on without it",
                       DISCOVERY_WAIT_S)
        print(f"  [discovery] timed out after {DISCOVERY_WAIT_S // 60} minutes")
        _step_failed("discovery timeout")
    except Exception:
        logger.warning("discovery scan failed", exc_info=True)
        _step_failed("discovery")
    return None


def _discovery_tickers(discovery: dict | None) -> list[str]:
    if not discovery:
        return []
    from marketmind.discovery.runner import candidate_tickers
    return candidate_tickers(discovery)


def _discovery_text(discovery: dict | None) -> str:
    if not discovery:
        return ""
    from marketmind.discovery.runner import prompt_block
    return prompt_block(discovery)


def _discovery_origins(discovery: dict | None) -> dict[str, dict]:
    if not discovery:
        return {}
    from marketmind.discovery.runner import candidates
    return {c["ticker"].upper(): dict(c["origin"]) for c in candidates(discovery)}


def _anomaly_longs(discovery: dict | None) -> frozenset[str]:
    """Tickers the day's not-yet-priced anomalies point to as longs."""
    if not discovery:
        return frozenset()
    from marketmind.discovery.runner import candidates
    return frozenset(c["ticker"].upper() for c in candidates(discovery)
                     if c["direction"] == "long")


# decision WatchCard conditions carry "value"; the watchlist names the field per type
_WATCH_FIELD = {"close_above": "price", "close_below": "price", "close_above_ma": "period",
                "close_below_ma": "period", "volume_ratio_at_least": "ratio", "after_date": "date"}


def _watch_condition(c: dict) -> dict:
    key = _WATCH_FIELD.get(c.get("type", ""))
    return {"type": c["type"], key: c["value"]} if key else {"type": c.get("type")}


def watch_items(decision, discovery: dict | None) -> list[dict]:
    """Main-pipeline watch cards plus cold, not-yet-priced anomaly proxies (S10 §3)."""
    origins = _discovery_origins(discovery)
    items = [dict(ticker=w.ticker, direction=w.direction, source="main_pipeline", thesis=w.thesis,
                  conditions=[_watch_condition(c) for c in w.conditions],
                  invalidation=[_watch_condition(c) for c in w.invalidation],
                  expiry_bars=w.expiry_days, origin=origins.get(w.ticker.upper(), {"kind": "news"}))
             for w in (getattr(decision, "watch_cards", None) or [])]
    if discovery:
        from marketmind.discovery.runner import candidates
        picked = 0
        for c in candidates(discovery):
            if picked >= ANOMALY_WATCH_MAX:
                break
            if not c.get("cold") or c.get("priced_in") not in ("not_priced", "partial"):
                continue
            z = "n/a" if c.get("z") is None else f"{c['z']:+.1f}"
            items.append(dict(ticker=c["ticker"], direction=c["direction"], source="anomaly",
                              thesis=f"{c['title']} ({c['series']}) z {z}, news coverage "
                                     f"{c['coverage']}, {c['priced_in']}",
                              origin=dict(c["origin"])))
            picked += 1
    return items


async def watchlist_step(config, decision=None, discovery: dict | None = None,
                         crypto_only: bool = False, items: list | None = None) -> None:
    """S10 §3: add today's watch items, check every item on complete bars, push
    main-pipeline triggers (owner decision 2026-09-28). `items`: today's watch items
    already built (a resumed run passes the ones its earlier attempt stored)."""
    from marketmind.ledger.prices import HistoryPriceSource
    from marketmind.watchlist import add_items, check_all, notify_triggers
    try:
        ledger, src = _ledger_store(config), HistoryPriceSource()
        if items is None:
            items = watch_items(decision, discovery)
        added = await add_items(items, src, ledger=ledger) if items else {}
        rep = await check_all(src, ledger=ledger, crypto_only=crypto_only)
        from marketmind.alerts.config import live_enabled     # live alerts push first (S8)
        pushed = await notify_triggers(rep, defer=live_enabled())
    except Exception:
        logger.warning("watchlist step failed", exc_info=True)
        print("  [watchlist] failed (see log)")
        _step_failed("watchlist")
        return
    print(f"  [watchlist] added {len(added.get('added', []))}, refreshed "
          f"{len(added.get('refreshed', []))}, rejected {len(added.get('rejected', []))}; "
          f"triggered {len(rep.get('triggered', []))}, expired {len(rep.get('expired', []))}, "
          f"invalidated {len(rep.get('invalidated', []))}; pushed {len(pushed.get('pushed', []))}"
          + (f", deferred {len(pushed['deferred'])} until after alerts" if pushed.get("deferred") else ""))


async def run_evidence(config, news_items: list):
    """S5 evidence layer -> data/evidence/<date>.json + divergences into the ledger."""
    from marketmind.evidence.runner import run_evidence_day
    try:
        report = await run_evidence_day(_ledger_store(config), news_items)
    except Exception:
        logger.warning("evidence run failed", exc_info=True)
        print("  [evidence] failed (see log)")
        _step_failed("evidence")
        return None
    print(f"  [evidence] {report.summary()}")
    return report


async def daily_report_step(config) -> None:
    """Owner request 2026-09-28: today's report on the dashboard and in WeChat."""
    from marketmind.reports.daily import build_report, push
    try:
        report = await build_report(store=_ledger_store(config))
        sent = await push(report)
    except Exception:
        logger.warning("daily report failed", exc_info=True)
        print("  [report] failed (see log)")
        _step_failed("daily report")
        return
    ok = [r["channel"] for r in sent if r.get("ok")]
    print(f"  [report] written ({report['source']}); pushed: {', '.join(ok) or 'none'}")
    if sent and not ok:
        _queue_report_push(report)


def _queue_report_push(report: dict) -> None:
    """Every channel failed: keep the report in data/scheduler/push_queue.json, which the
    next scheduled_run / watchdog invocation retries (2026-10-02 the report was lost)."""
    from marketmind.reports.daily import push_message
    from marketmind.scripts.scheduled_run import enqueue_push
    try:
        enqueue_push(*push_message(report))
        print("  [report] push queued for retry")
    except OSError as e:
        logger.warning("daily report push could not be queued: %s", type(e).__name__)


async def trend_step(config, crypto_only: bool = False) -> None:
    """Trend state machine (docs/TREND_DESIGN.md §9): full + lean states into
    data/trend/<NY date>.json. States only - no ledger, no push."""
    from marketmind.trend.daily import run_trend_step, summary_line
    try:
        data_dir = Path(getattr(config, "data_dir", None) or os.getenv("MARKETMIND_DATA_DIR", "data"))
        snap = await run_trend_step(data_dir, mode="weekend" if crypto_only else "daily")
    except Exception:
        logger.warning("trend step failed", exc_info=True)
        print("  [trend] failed (see log)")
        _step_failed("trend")
        return
    print(f"  {summary_line(snap)}")


async def ecosystem_step(config) -> None:
    """Shadow-ecosystem health monitor (docs/ECOSYSTEM_DESIGN.md): herding, diversity,
    stagnation, zombies -> data/ecosystem/<NY date>.json. Read-only on the ledger;
    monitoring only (changes no decision, promotion or alert)."""
    from marketmind.ecosystem.runner import run_ecosystem
    try:
        data_dir = Path(getattr(config, "data_dir", None) or os.getenv("MARKETMIND_DATA_DIR", "data"))
        doc = await asyncio.to_thread(run_ecosystem, data_dir)
    except Exception:
        logger.warning("ecosystem health step failed", exc_info=True)
        print("  [ecosystem] failed (see log)")
        _step_failed("ecosystem")
        return
    print(f"  {doc['summary']}")


async def app_charts_step(config) -> bool:
    """Archive today's App Store charts (docs/DATA_SOURCES_2026-09-29.md): the feed has no
    history, so rank changes exist only for days archived here.

    Auxiliary data: a failure is a logged warning, not a degraded run (2026-10-22; the
    feed failed wholesale on 10-11/12/13/21 and marked those runs degraded). Returns False
    on failure so the step stays unmarked and a later attempt the same day retries it."""
    from marketmind.gateway.app_charts import archive_daily, describe_error
    try:
        data_dir = Path(getattr(config, "data_dir", None) or os.getenv("MARKETMIND_DATA_DIR", "data"))
        res = await archive_daily(data_dir=data_dir)
    except Exception as e:
        logger.warning("App Store chart archive failed (auxiliary; run not degraded): %s",
                       describe_error(e), exc_info=True)
        print("  [app charts] failed (see log; not counted as degraded)")
        return False
    print(f"  [app charts] {res.get('day')}: {res.get('charts_ok')} charts archived"
          + (f", {res.get('charts_failed')} failed" if res.get("charts_failed") else "")
          + (" (already archived)" if res.get("skipped") else ""))
    return True


async def alerts_step(config, crypto_only: bool = False) -> None:
    """S8 big-move alerts (docs/S8_DESIGN.md): today's trend-state changes, annotated with
    advisor votes and evidence, after the trend step. Pure code; pushes only in live mode
    (owner switch), as one priority message. Weekend: crypto instruments only."""
    from marketmind.alerts.notify import send
    from marketmind.alerts.runner import OBSERVE, run_alerts
    try:
        report = await run_alerts(_ledger_store(config), notifier=send, crypto_only=crypto_only)
    except Exception:
        logger.warning("alerts step failed", exc_info=True)
        print("  [alerts] failed (see log)")
        _step_failed("alerts")
        await _push_deferred_watchlist()
        return
    mode = "observe" if report["mode"] == OBSERVE else "live"
    fired = ", ".join(f"{f['ticker']} {f['kind']} ({f['status']})" for f in report["fired"]) or "none"
    src = report["trend_source"]
    note = "" if src["available"] else f"; trend source unavailable: {src.get('reason')}"
    print(f"  [alerts] {mode}: fired {fired}; watch {len(report['near_misses'])}{note}")
    await _push_deferred_watchlist()


async def _push_deferred_watchlist() -> None:
    """Watchlist triggers deferred while alerts are live go out after the alerts, unless
    the day's push budget is down to the daily report's reserve (docs/S8_DESIGN.md)."""
    from marketmind.watchlist import push_deferred
    try:
        out = await push_deferred()
    except Exception:
        logger.warning("deferred watchlist push failed", exc_info=True)
        return
    if out["pushed"]:
        print(f"  [watchlist] deferred push sent ({len(out['pushed'])} triggers)")
    elif out["held"]:
        print(f"  [watchlist] deferred push held ({out['reason']}); triggers are in the daily report")


async def inspect_holdings_step(config) -> None:
    """S6: inspect the owner's real holdings last, so today's shadow picks can be alternatives."""
    from marketmind.holdings.inspect import run_inspection
    try:
        reports, path = await run_inspection(_ledger_store(config))
    except Exception:
        logger.warning("holdings inspection failed", exc_info=True)
        print("  [holdings] inspection failed (see log)")
        _step_failed("holdings")
        return
    if not reports:
        print("  [holdings] no holdings recorded")
        return
    flagged = [f"{r.ticker} {r.verdict_cn}" for r in reports if r.verdict in ("exit", "switch")]
    print(f"  [holdings] {len(reports)} inspected" + (f"; action: {', '.join(flagged)}" if flagged else ""))


def crypto_shadows() -> list:
    """Shadows whose domain trades on weekends (docs/AUTOMATION.md)."""
    from marketmind.shadows.v3 import roster
    return [e for e in roster.active() if ":crypto:" in e.shadow_id]


def crypto_trial_entries() -> list:
    """Running trials of crypto shadows also decide on weekends (S9 step 1, 2026-10-22):
    their parents trade 7 days a week, so a weekday-only variant would be compared with
    a parent that has weekend trades the variant never had."""
    from marketmind.shadows.v3 import trials
    try:
        ids = {f"trial:{t.trial_id}" for t in trials.load() if ":crypto:" in t.parent_id}
        return [e for e in trials.roster_entries() if e.shadow_id in ids]
    except Exception:
        logger.warning("crypto trial shadows unavailable this weekend", exc_info=True)
        return []


async def run_weekend(config) -> int:
    """`--mode weekend`: settle the ledger, then only the crypto shadows decide.
    Every other market is closed; their shadows would decide on Friday's data and
    fill at Monday's open, which the weekday pre-open run does better.
    A retried scheduled attempt skips the steps an earlier one finished (_resume_skip)."""
    init_gateway(config.deepseek_api_key, config.deepseek_base_url)
    from marketmind.gateway import usage_tracker
    from marketmind.pipeline.scout import fetch_all_sources
    from marketmind.shadows.v3.runner import default_report_dir, run_shadow_day
    usage_tracker.reset()
    _reset_step_failures()
    steps = RunSteps.from_env()
    await preload_universe()
    await _step(steps, "settle", settle_ledger, config, labels=("ledger settle",))
    await _step(steps, "calibration", calibration_step, config)
    await _step(steps, "auto beta", auto_beta_step, config)
    want_shadows = _resume_skip(steps, "shadows") is None
    want_watchlist = _resume_skip(steps, "watchlist") is None
    news_items = (await fetch_all_sources(config) or []) if want_shadows or want_watchlist else []
    if want_shadows:
        try:
            report = await run_shadow_day(_ledger_store(config), news_items, entries=crypto_shadows() + crypto_trial_entries(),
                                          report_dir=default_report_dir())
            print(f"  [shadows] {report.summary()}")
            if _shadows_finished(report):
                steps.mark("shadows")
        except Exception:
            logger.error("weekend shadow run failed", exc_info=True)
            print("  [shadows] failed (see log)")
            _step_failed("shadows")
    if want_watchlist:
        await _step(steps, "watchlist", _weekend_watchlist, config, news_items,
                    labels=("discovery", "watchlist"))
    await _step(steps, "trend", trend_step, config, crypto_only=True)
    await _step(steps, "alerts", alerts_step, config, crypto_only=True)
    await _step(steps, "app charts", app_charts_step, config, finished=_not_false)
    print(f"  [tokens] {usage_tracker.summary_line()}")
    usage_tracker.append_log("weekend")
    _log_price_notes()
    return _finish_exit_code(0)


async def _weekend_watchlist(config, news_items: list) -> None:
    """Crypto-only discovery, then the watchlist (one resumable weekend step)."""
    discovery = await run_discovery_step(news_items, registry=crypto_registry())
    await watchlist_step(config, None, discovery, crypto_only=True)


def crypto_registry() -> list:
    """Discovery series whose proxies trade over the weekend (crypto only)."""
    from marketmind.discovery.series import default_registry
    from marketmind.markets import market_for
    return [s for s in default_registry()
            if s.proxies and all(market_for(t).code == "CRYPTO" for t, _ in s.proxies)]


async def run_evidence_only(config) -> int:
    """`--mode evidence`: collect news, run the evidence layer only."""
    init_gateway(config.deepseek_api_key, config.deepseek_base_url)
    from marketmind.gateway import usage_tracker
    from marketmind.pipeline.scout import fetch_all_sources
    usage_tracker.reset()
    await preload_universe()
    news_items = await fetch_all_sources(config) or []
    print(f"Evidence: {len(news_items)} articles collected")
    report = await run_evidence(config, news_items)
    print(f"  [tokens] {usage_tracker.summary_line()}")
    usage_tracker.append_log("evidence")
    return 0 if report is not None and report.status in ("ok", "skipped") else 1


async def run_shadows_only(config, verbose: bool = False) -> int:
    """Run ONLY the shadows: S3 daily decisions into the ledger."""
    init_gateway(config.deepseek_api_key, config.deepseek_base_url)
    from marketmind.gateway import usage_tracker
    from marketmind.pipeline.scout import fetch_all_sources
    usage_tracker.reset()
    await preload_universe()
    news_items = await fetch_all_sources(config) or []
    print(f"Shadows: {len(news_items)} articles collected")
    await run_v3_shadows(config, news_items)
    print(f"  [tokens] {usage_tracker.summary_line()}")
    usage_tracker.append_log("shadows")
    return 0


def run_gui(config) -> int:
    """Launch CustomTkinter GUI."""
    from marketmind.ui.main_window import MainWindow
    from marketmind.gateway.async_client import init_gateway

    init_gateway(config.deepseek_api_key, config.deepseek_base_url)
    app = MainWindow(config)
    app.mainloop()
    return 0


async def _run_daily_with_shadows(config, args) -> int:
    """Run the daily pipeline, then wait for the background shadow task to finish.

    The pipeline prints results immediately (non-blocking from the user's
    perspective), then we wait for the S3 shadows to complete so the
    process doesn't exit before they finish writing to the ledger.
    """
    shadow_n = 0 if args.no_shadows else args.shadows
    # scheduled runs: resume after an interrupted attempt of the same day (mock runs never)
    steps = RunSteps() if args.mock else RunSteps.from_env()
    ret = await run_daily(config, mock=args.mock, verbose=args.verbose,
                           shadow_count=shadow_n, steps=steps)

    # Wait for the background shadow task. The wait is shielded: a timeout must not
    # cancel the task, or its run report (written after all shadows finish) is lost and
    # the unfinished shadows get no "missed" mark. It keeps running while the later
    # steps run and gets one more bounded wait at the end (_finish_shadows).
    global _shadow_task
    shadow_wait = shadow_wait_s()
    if await _await_background(_shadow_task, shadow_wait, "shadows"):
        from marketmind.gateway import usage_tracker
        print(f"  [tokens incl. shadows] {usage_tracker.summary_line()}")
    elif _shadow_task is not None and not _shadow_task.done():
        print(f"(Shadows still running after {shadow_wait // 60} minutes; they continue "
              "in the background while the remaining steps run)")
    global _evidence_task, _playground_task
    if not await _await_background(_playground_task, EVIDENCE_WAIT_S, "playground") \
            and _playground_task is not None and not _playground_task.done():
        print("(Playground timed out)")
    if not await _await_background(_evidence_task, EVIDENCE_WAIT_S, "evidence") \
            and _evidence_task is not None and not _evidence_task.done():
        print(f"(Evidence layer timed out after {EVIDENCE_WAIT_S // 60} minutes)")
    if not args.mock:
        await _step(steps, "holdings", inspect_holdings_step, config)
        await _step(steps, "promotion", promotion_step, config, labels=("promotion", "trials"))
        await _step(steps, "trend", trend_step, config)
        await _step(steps, "alerts", alerts_step, config)
        await _step(steps, "ecosystem", ecosystem_step, config)
        await _step(steps, "app charts", app_charts_step, config, finished=_not_false)
        await _step(steps, "daily report", daily_report_step, config)
    await _finish_shadows()
    await _finish_background(_playground_task, "playground timeout")
    await _finish_background(_evidence_task, "evidence timeout")
    if not args.mock:
        from marketmind.gateway import usage_tracker
        usage_tracker.append_log("daily")

    _log_price_notes()
    return _finish_exit_code(ret)


async def _await_background(task, timeout: float, step: str) -> bool:
    """Wait for a background task without cancelling it on timeout (asyncio.shield).
    True when it finished (successfully or not); a task that raised is a failed step."""
    if task is None:
        return False
    if not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            return False
        except asyncio.CancelledError:
            if not task.cancelled():
                raise                      # we were cancelled, not the task
        except Exception:
            pass                           # read below via task.exception()
    if task.cancelled():
        _step_failed(step + " cancelled")
    elif task.exception() is not None:
        logger.error("%s task failed", step, exc_info=task.exception())
        _step_failed(step)
    return True


async def _finish_shadows() -> None:
    """Last bounded wait for a shadow task that outlived its first wait; if it still
    has not finished, the process exits without its report and the run is degraded."""
    task = _shadow_task
    if task is None or task.done():
        return
    if await _await_background(task, SHADOW_FINAL_GRACE_S, "shadows"):
        from marketmind.gateway import usage_tracker
        print(f"  [tokens incl. shadows] {usage_tracker.summary_line()}")
        return
    logger.error("shadow run unfinished after %ss + %ss grace; the run report is not written "
                 "and unfinished shadows have no ledger entry today",
                 shadow_wait_s(), SHADOW_FINAL_GRACE_S)
    print("  [shadows] unfinished at exit: run report not written, unfinished shadows "
          "have no ledger entry today")
    _step_failed("shadows timeout")


async def _finish_background(task, step: str) -> None:
    """A playground / evidence task that outlived its wait: one short last chance."""
    if task is None or task.done():
        return
    if not await _await_background(task, BACKGROUND_FINAL_GRACE_S, step.replace(" timeout", "")):
        _step_failed(step)


def shadow_wait_s() -> int:
    """First wait for the shadow task, sized from today's roster: SHADOW_PER_ENTRY_S per
    entry (temporary shadows included once run_v3_shadows has counted them), at least
    SHADOW_WAIT_S."""
    n = _shadow_entry_count
    if n is None:
        try:
            from marketmind.shadows.v3 import roster
            n = len(roster.active())
        except Exception:
            n = 0
    return max(SHADOW_WAIT_S, SHADOW_PER_ENTRY_S * n)


# 23 shadows, 5 at a time, one Flash call each (+1 retry): allow 15 minutes, and
# 45 s per roster entry once the roster is larger than 20.
SHADOW_WAIT_S = 900
SHADOW_PER_ENTRY_S = 45
# after the remaining steps, one more wait for a still-running shadow task
SHADOW_FINAL_GRACE_S = 600
BACKGROUND_FINAL_GRACE_S = 60
_shadow_entry_count: int | None = None
# one Flash call plus up to ~15 primary-data checks (SEC requests are spaced)
EVIDENCE_WAIT_S = 600
