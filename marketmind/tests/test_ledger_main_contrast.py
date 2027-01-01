"""Main-pipeline contrast: origin split and the cash-below-SMA200 counterfactual."""
from datetime import date, timedelta

import pytest

from marketmind.gateway.price_history import Bar
from marketmind.ledger import main_contrast as mc
from marketmind.ledger.store import LedgerEntry


def _bars(closes, start=date(2026, 1, 1)):
    return [Bar((start + timedelta(days=i)).isoformat(), c, c, c, c, 1.0) for i, c in enumerate(closes)]


def _row(day, net, stype="main", sid="main_pipeline", kind="news", direction="long"):
    e = LedgerEntry(stype, sid, "XLV", direction, 5, 0.5, 100, "x", meta={"origin": {"kind": kind}},
                    created_at=f"{day}T10:00:00Z")
    e.status, e.net_return = "settled", net
    return e


def test_state_uses_only_closes_before_the_decision_day():
    bars = _bars([100.0] * 200 + [120.0, 50.0])
    assert mc.risk_on(bars, bars[199].date) is None            # 199 closes known
    assert mc.risk_on(bars, bars[201].date) is True            # that day's crash is not known yet
    assert mc.risk_on(bars, (date.fromisoformat(bars[201].date) + timedelta(days=1)).isoformat()) is False


def test_origin_split_and_cash_counterfactual():
    bars = _bars([100.0] * 200 + [120.0, 50.0, 50.0])
    up, down = bars[201].date, (date.fromisoformat(bars[202].date) + timedelta(days=1)).isoformat()
    c = mc.compute([_row(up, 0.02, kind="anomaly"), _row(down, -0.04), _row(down, 0.5, direction="short"),
                    _row(down, -0.01, "watch_counterfactual", "watch:main_pipeline"),
                    _row(down, 0.9, "watch_counterfactual", "watch:anomaly")], bars)
    m = c["main"]
    assert m["origin"]["anomaly"]["n"] == 1 and m["origin"]["news"]["mean_net"] == -0.04
    assert m["always_in"]["mean_net"] == pytest.approx(-0.01)
    assert m["cash_when_below"]["mean_net"] == pytest.approx(0.01)
    assert c["watch_counterfactual"]["spy_below_200"] == {"n": 1, "mean_net": -0.01, "win_rate": 0.0}
    assert len(mc.lines(c)) == 2
