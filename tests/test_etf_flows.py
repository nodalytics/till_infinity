"""ETF flows: absent is never zero, a revision keeps its first reading, and the funds'
snapshot is tied to its day only when it adds up to that day's total.

`tests/data/etf/` holds recorded DefiLlama responses: `/overview` whole, and `/flows`
cut to its last month. Every refusal sits beside a control that passes.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from till_infinity.risk.etf import llama
from till_infinity.risk.etf.history import History

DATA = Path(__file__).parent / "data" / "etf"
FLOWS = json.loads((DATA / "flows.json").read_text())
OVERVIEW = json.loads((DATA / "overview.json").read_text())


def _history(overview=OVERVIEW, flows=FLOWS, now=100.0) -> History:
    h = History()
    h.merge_totals(llama.parse_flows(flows), now)
    h.merge_funds(llama.parse_overview(overview), now)
    return h


@pytest.mark.parametrize("cell", ["-", " - ", "", None, "n/a", float("nan"), True])
def test_a_dash_blank_or_unreadable_cell_is_absent_not_zero(cell):
    """Farside-style tables print "-" for a fund that has not reported; read as 0 it
    would understate the day's flow and look like a measured quiet day."""
    assert llama.number(cell) is None


def test_the_number_parser_control_reads_zero_and_thousands():
    assert llama.number(0) == 0.0
    assert llama.number("0") == 0.0
    assert llama.number("1,234.5") == 1234.5
    assert llama.number("-12.5") == -12.5


def test_a_fund_with_no_flow_cell_keeps_its_row_with_the_flow_absent():
    """A fund missing its flow must not vanish (it is still owed) nor read 0."""
    body = copy.deepcopy(OVERVIEW)
    arkb = next(r for r in body if r["ticker"] == "ARKB")
    arkb["flows"] = "-"
    ibit = next(r for r in body if r["ticker"] == "IBIT")
    del ibit["flows"]
    funds = {f.ticker: f for f in llama.parse_overview(body)}
    assert funds["ARKB"].flow_usd is None
    assert funds["IBIT"].flow_usd is None
    assert funds["IBIT"].aum_usd == pytest.approx(34_118_634_235.39, rel=1e-9)
    control = {f.ticker: f for f in llama.parse_overview(OVERVIEW)}
    assert control["IBIT"].flow_usd == 135_700_000.0


def test_a_flows_row_with_no_number_is_left_out_and_its_neighbours_kept():
    body = copy.deepcopy(FLOWS)
    row = next(r for r in body if r["gecko_id"] == "bitcoin" and r["day"].startswith("2026-12-23"))
    row["total_flow_usd"] = "-"
    btc = llama.parse_flows(body)["bitcoin"]
    assert "2026-12-23" not in btc
    assert btc["2026-12-22"] == -77_300_000.0
    assert llama.parse_flows(FLOWS)["bitcoin"]["2026-12-23"] == 19_800_000.0


def test_weekends_and_holidays_have_no_day_rather_than_a_zero_day():
    """The source writes no row for a closed market; nothing here may invent one."""
    btc = llama.parse_flows(FLOWS)["bitcoin"]
    assert {"2026-12-19", "2026-12-20", "2026-12-25"}.isdisjoint(btc)
    summary = _history().summary(at=100.0)["assets"]["bitcoin"]["last"]
    assert [d["day"] for d in summary] == [
        "2026-12-18",
        "2026-12-21",
        "2026-12-22",
        "2026-12-23",
        "2026-12-24",
    ]


def test_a_revised_day_keeps_its_first_reading_and_an_unchanged_one_is_not_revised():
    """Late reporting is the source's known error; overwriting would hide its size."""
    h = History()
    h.merge_totals({"bitcoin": {"2026-12-24": 281_700_000.0, "2026-12-23": 19_800_000.0}}, 1.0)
    added, revised = h.merge_totals(
        {"bitcoin": {"2026-12-24": 310_000_000.0, "2026-12-23": 19_800_000.0}}, 2.0
    )
    assert (added, revised) == (0, 1)
    late = h.totals["bitcoin"]["2026-12-24"]
    assert late == {"usd": 310_000_000.0, "seen": 1.0, "first_usd": 281_700_000.0, "revised": 2.0}
    assert "first_usd" not in h.totals["bitcoin"]["2026-12-23"]


def test_a_restart_fills_the_days_missed_and_keeps_when_the_old_ones_were_seen():
    full = llama.parse_flows(FLOWS)
    gap = {a: {d: v for d, v in days.items() if d < "2026-12-15"} for a, days in full.items()}
    h = History()
    h.merge_totals(gap, 1.0)
    added, revised = h.merge_totals(full, 2.0)
    assert revised == 0
    assert added == sum(len(d) for d in full.values()) - sum(len(d) for d in gap.values())
    assert h.totals["bitcoin"]["2026-12-11"]["seen"] == 1.0
    assert h.totals["bitcoin"]["2026-12-24"]["seen"] == 2.0


def test_the_recorded_funds_add_up_to_their_days_total():
    """The control: on the recorded day, IBIT + FBTC + BITB = 281.7M = the bitcoin total."""
    for asset in ("bitcoin", "ethereum", "solana"):
        got = _history().check(asset, "2026-12-24")
        assert got["agree"] is True, (asset, got)


def test_a_snapshot_that_does_not_add_up_to_its_day_is_not_attributed_to_it():
    """If the snapshot's flows were the previous day's, the sum would not match the total."""
    body = copy.deepcopy(OVERVIEW)
    next(r for r in body if r["ticker"] == "FBTC")["flows"] = 0
    got = _history(overview=body).check("bitcoin", "2026-12-24")
    assert got["agree"] is False
    assert got["funds_usd"] == pytest.approx(140_900_000.0)


def test_a_fund_missing_its_flow_leaves_the_day_unchecked_rather_than_short():
    body = copy.deepcopy(OVERVIEW)
    next(r for r in body if r["ticker"] == "ARKB")["flows"] = None
    got = _history(overview=body).check("bitcoin", "2026-12-24")
    assert got["agree"] is None
    assert got["missing"] == ["ARKB"]
    assert "flow_usd" not in _history(overview=body).funds["ARKB"]["days"]["2026-12-24"]


def test_an_assets_aum_is_absent_when_one_fund_lacks_it():
    """A sum over the funds that reported would understate it and look complete."""
    assert _history().summary(at=1.0)["assets"]["bitcoin"]["aum_usd"] == pytest.approx(
        sum(r["aum"] for r in OVERVIEW if r["asset"] == "bitcoin")
    )
    body = copy.deepcopy(OVERVIEW)
    next(r for r in body if r["ticker"] == "GBTC")["aum"] = "-"
    assert _history(overview=body).summary(at=1.0)["assets"]["bitcoin"]["aum_usd"] is None


def _actor(tmp_path, seen: list):
    from nautilus_trader.cache.cache import Cache
    from nautilus_trader.common.component import MessageBus, TestClock
    from nautilus_trader.model.identifiers import TraderId
    from nautilus_trader.portfolio.portfolio import Portfolio

    from till_infinity.risk.etf.actor import EtfConfig, EtfFlows
    from till_infinity.utils import topics

    clock = TestClock()
    bus = MessageBus(trader_id=TraderId("TESTER-001"), clock=clock)
    cache = Cache(database=None)
    bus.subscribe(topic=topics.ETF, handler=seen.append)
    config = EtfConfig(
        history=str(tmp_path / "etf-history.json"), snapshot=str(tmp_path / "etf.json")
    )
    actor = EtfFlows(config)
    actor.register_base(Portfolio(msgbus=bus, cache=cache, clock=clock), bus, cache, clock)
    return actor


def test_a_poll_is_published_and_written_where_the_api_reads_it(tmp_path, monkeypatch):
    from till_infinity.node.api import etf as api

    seen: list = []
    _actor(tmp_path, seen).ingest(FLOWS, OVERVIEW, 1000.0)
    assert seen[0]["assets"]["bitcoin"]["last"][-1]["usd"] == 281_700_000.0
    monkeypatch.setenv("TILL_ETF_SNAPSHOT", str(tmp_path / "etf.json"))
    monkeypatch.setenv("TILL_ETF_HISTORY", str(tmp_path / "etf-history.json"))
    got = api.summary(now=1000.0 + 4 * 3600)
    assert got["stale"] is True
    assert api.summary(now=1000.0 + 60)["stale"] is False
    eth = api.history("ethereum", days=2)
    assert list(eth["totals"]) == ["ethereum"]
    assert list(eth["totals"]["ethereum"]) == ["2026-12-23", "2026-12-24"]


def test_a_restarted_actor_keeps_the_history_it_wrote(tmp_path):
    """Per-fund days exist only from snapshots kept here; a restart must not drop them."""
    from till_infinity.risk.etf.history import load

    _actor(tmp_path, []).ingest(FLOWS, OVERVIEW, 1000.0)
    again = load(tmp_path / "etf-history.json")
    assert again.funds["IBIT"]["days"]["2026-12-24"]["flow_usd"] == 135_700_000.0
    assert again.totals["bitcoin"]["2026-12-24"]["seen"] == 1000.0
