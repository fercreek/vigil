"""Regression tests for two-universe Telegram scoreboard, VOID exclusion, and
per-ruleset kill_rule isolation. All local, :memory: SQLite, no network."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from instrument import kill_rule, replay, scoreboard, telegram_poll  # noqa: E402
from instrument.resolver import Candle  # noqa: E402
from instrument.store import connect, insert_resolution, insert_signal  # noqa: E402

TOKEN = "test-token"
FIXED_NOW = datetime(2026, 9, 10, 12, 0, tzinfo=timezone.utc)


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def json(self) -> dict:
        return self._payload


def _capture_posts(monkeypatch, updates: list[dict]):
    calls: list[tuple[str, dict]] = []

    def fake_post(url, json=None, timeout=None):
        calls.append((url, json))
        if url.endswith("/getUpdates"):
            return _FakeResponse({"ok": True, "result": updates})
        return _FakeResponse({"ok": True, "result": {}})

    monkeypatch.setattr(telegram_poll.requests, "post", fake_post)
    return calls


def _insert_sent(conn, symbol: str, *, ruleset: str = "v1", bar_ts: str,
                 side: str = "LONG", entry: float = 100.0) -> int:
    r = 2.0
    sl = entry - r if side == "LONG" else entry + r
    tp1 = entry + 0.7 * r if side == "LONG" else entry - 0.7 * r
    tp2 = entry + 1.3 * r if side == "LONG" else entry - 1.3 * r
    return insert_signal(
        conn, ruleset_version=ruleset, emitted_at=bar_ts, bar_ts=bar_ts,
        symbol=symbol, timeframe="1h", side=side, decision="SENT",
        decision_reason="fixture", gates_passed=["rsi_extreme"], gates_failed=[],
        trigger={"rsi": 25.0, "close": entry}, regime="TREND_PULLBACK",
        entry_price=entry, sl_price=sl, tp1_price=tp1, tp2_price=tp2,
        r_unit=r, rr_tp1=0.7, rr_tp2=1.3, breakeven_wr=0.74,
    )


def _insert_res(conn, signal_id: int, r_realized: float, outcome: str = "TP1_THEN_TP2",
                resolved_at: str = "2026-09-05T12:00:00Z") -> None:
    insert_resolution(
        conn, signal_id=signal_id, resolver_version="r1", resolved_at=resolved_at,
        outcome=outcome, exit_price=102.6 if r_realized > 0 else 98.0,
        exit_bar_ts=resolved_at, bars_held=5, tp1_hit=r_realized > 0,
        tp1_bar_ts=resolved_at if r_realized > 0 else None,
        mae_r=-0.2 if r_realized > 0 else -1.0,
        mfe_r=1.3 if r_realized > 0 else 0.1,
        r_realized=r_realized, r_if_tp1_only=0.7 if r_realized > 0 else -1.0,
        r_if_no_partial=1.3 if r_realized > 0 else -1.0,
        same_bar_ambiguous=False, resolution_source="BARS",
    )


def _build_two_universe_db(conn, ref_now: datetime, ruleset: str = "v1") -> None:
    resolved_ts = (ref_now - timedelta(hours=200)).isoformat()
    open_96h_ts = (ref_now - timedelta(hours=96)).isoformat()

    zec_res = _insert_sent(conn, "ZEC", ruleset=ruleset, bar_ts=resolved_ts)
    _insert_res(conn, zec_res, -1.0, outcome="SL")
    _insert_sent(conn, "ZEC", ruleset=ruleset, bar_ts=open_96h_ts)

    nvda_res = _insert_sent(conn, "NVDA", ruleset=ruleset, bar_ts=resolved_ts)
    _insert_res(conn, nvda_res, +1.0, outcome="TP1_THEN_TP2")
    _insert_sent(conn, "NVDA", ruleset=ruleset, bar_ts=open_96h_ts)
    conn.commit()


def test_telegram_scoreboard_separates_crypto_and_equities_same_ruleset(monkeypatch):
    """Same ruleset_version with crypto (-1R, 96h open) and equity (+1R, 96h open)
    must emit two blocks via Telegram's Scoreboard button: crypto 1 orphan (72h),
    equities 0 orphans (~372h), never averaged to 0.00R."""
    ref_now = datetime.now(timezone.utc).replace(microsecond=0)
    with connect(":memory:") as conn:
        _build_two_universe_db(conn, ref_now, ruleset="v1")
        update = {"update_id": 1, "message": {"chat": {"id": 555}, "text": "📊 Scoreboard"}}
        calls = _capture_posts(monkeypatch, [update])
        telegram_poll.poll_once(conn, TOKEN, 0)

    send_calls = [c for c in calls if c[0].endswith("/sendMessage")]
    assert len(send_calls) == 1
    body = send_calls[0][1]["text"]
    blocks = body.split("\n\n")
    assert len(blocks) == 2, f"expected 2 universe blocks, got:\n{body}"

    crypto_block = next((b for b in blocks if "· cripto (v1)" in b), None)
    equity_block = next((b for b in blocks if "· acciones (v1)" in b), None)
    assert crypto_block is not None and equity_block is not None

    assert "-1.00R" in crypto_block
    assert "1 llevan más de 72h" in crypto_block
    assert "+1.00R" in equity_block
    assert "llevan más de" not in equity_block
    assert "+0.00R" not in body and "-0.00R" not in body


def test_scoreboard_deterministic_across_two_clean_runs():
    outputs = []
    for _ in range(2):
        with connect(":memory:") as conn:
            _build_two_universe_db(conn, FIXED_NOW, ruleset="v1")
            outputs.append(
                telegram_poll._scoreboard_per_ruleset(conn, now=FIXED_NOW, ci_seed=42)
            )
    assert outputs[0] == outputs[1]
    assert "· cripto (v1)" in outputs[0]
    assert "· acciones (v1)" in outputs[0]


def test_scoreboard_excludes_void_resolutions():
    with connect(":memory:") as conn:
        sid = _insert_sent(conn, "ZEC", ruleset="v1", bar_ts="2026-09-01T10:00:00Z")
        insert_resolution(
            conn, signal_id=sid, resolver_version="r1", resolved_at="2026-09-01T10:00:00Z",
            outcome="VOID", exit_price=100.0, exit_bar_ts="", bars_held=0,
            tp1_hit=False, tp1_bar_ts=None, mae_r=0.0, mfe_r=0.0,
            r_realized=0.0, r_if_tp1_only=0.0, r_if_no_partial=0.0,
            same_bar_ambiguous=False, resolution_source="FORCED",
        )
        conn.commit()
        rep = scoreboard.build_report(conn, ruleset="v1", universe="crypto", now=FIXED_NOW)

    assert rep["n_resolved"] == 0


def test_replay_does_not_persist_void_rows_in_resolutions(monkeypatch, tmp_path):
    bars = [
        Candle(ts="2026-09-01T10:00:00Z", open=100.0, high=101.0, low=99.0, close=100.0),
        Candle(ts="2026-09-08T10:00:00Z", open=100.0, high=101.0, low=99.0, close=100.0),
    ]
    monkeypatch.setattr(replay, "load_candles", lambda symbol: bars)
    monkeypatch.setattr(
        replay.rules, "evaluate",
        lambda sym, tf, candles, idx: None if idx == 0 else {
            "ruleset_version": "v1", "emitted_at": candles[idx].ts, "bar_ts": candles[idx].ts,
            "symbol": sym, "timeframe": tf, "side": "LONG", "decision": "SENT",
            "decision_reason": "tail bar", "gates_passed": ["rsi_extreme"], "gates_failed": [],
            "trigger": {"rsi": 25.0}, "regime": "TREND_PULLBACK",
            "entry_price": 100.0, "sl_price": 98.0, "tp1_price": 101.4, "tp2_price": 102.6,
            "r_unit": 2.0, "rr_tp1": 0.7, "rr_tp2": 1.3, "breakeven_wr": 0.74,
        },
    )
    db_file = str(tmp_path / "replay.db")
    stats = replay.run("ZEC", db_file, max_bars=72)

    assert stats["n_void"] == 1
    assert stats["n_resolved"] == 0
    with connect(db_file) as conn:
        assert conn.execute("SELECT COUNT(*) FROM resolutions").fetchone()[0] == 0


def test_kill_rule_isolates_rulesets_within_same_universe():
    base = datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc)
    with connect(":memory:") as conn:
        for i in range(scoreboard.KILL_RULE_N):
            ts = (base + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            sid = _insert_sent(conn, "ZEC", ruleset="breakout-old", bar_ts=ts)
            _insert_res(conn, sid, -1.0, outcome="SL")
        for i in range(5):
            ts = (base + timedelta(hours=500 + i)).strftime("%Y-%m-%dT%H:%M:%SZ")
            sid = _insert_sent(conn, "ZEC", ruleset="rules-active", bar_ts=ts)
            _insert_res(conn, sid, +1.0, outcome="TP1_THEN_TP2")
        conn.commit()

        assert kill_rule.evaluate(conn, ruleset="rules-active", ci_seed=42) == []
        assert not kill_rule.is_retired(conn, "crypto")

        retired = kill_rule.evaluate(conn, ruleset="breakout-old", ci_seed=42)
        assert [r["universe"] for r in retired] == ["crypto"]
        assert kill_rule.is_retired(conn, "crypto")
