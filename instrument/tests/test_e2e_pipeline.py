"""End-to-end local pipeline tests: closed candle -> scan_once (delivery,
dedup, injected-clock cooldown) -> poll_once (TOMADA/PASO idempotency) ->
resolve_pending (continuous bars and gap rejection) -> Telegram Scoreboard."""
from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from instrument import main, notify, telegram_poll, watch  # noqa: E402
from instrument.resolver import Candle  # noqa: E402
from instrument.store import connect, insert_signal  # noqa: E402

TOKEN = "test-token"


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


class _SyntheticStrategy:
    RULESET_VERSION = "e2e-v1"

    @staticmethod
    def evaluate(symbol, timeframe, candles, index, suppressions=None):
        bar = candles[index]
        entry, r = bar.close, 2.0
        return {
            "ruleset_version": "e2e-v1", "emitted_at": bar.ts, "bar_ts": bar.ts,
            "symbol": symbol, "timeframe": timeframe, "side": "LONG",
            "decision": "SENT", "decision_reason": "synthetic trigger",
            "gates_passed": ["rsi_extreme", "bb_confluence"], "gates_failed": [],
            "trigger": {"rsi": 22.0, "close": entry}, "regime": "TREND_PULLBACK",
            "entry_price": entry, "sl_price": entry - r,
            "tp1_price": entry + 0.7 * r, "tp2_price": entry + 1.3 * r,
            "r_unit": r, "rr_tp1": 0.7, "rr_tp2": 1.3, "breakeven_wr": 0.74,
        }


def test_full_e2e_candle_to_scoreboard_with_delivery_dedup_cooldown_and_fills(monkeypatch):
    main._reset_backoff()
    t0 = datetime(2026, 9, 1, 10, 0, tzinfo=timezone.utc)
    t0_iso = t0.strftime("%Y-%m-%dT%H:%M:%SZ")
    t_prev_iso = (t0 - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_cool_iso = (t0 + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    trigger_bars = [
        Candle(ts=t_prev_iso, open=100.0, high=100.5, low=99.5, close=100.0),
        Candle(ts=t0_iso, open=100.0, high=100.5, low=99.5, close=100.0),
    ]
    cooldown_bars = trigger_bars + [
        Candle(ts=t_cool_iso, open=100.0, high=100.5, low=99.5, close=100.0),
    ]
    zec_after = [trigger_bars[-1]] + [
        Candle(
            ts=(t0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            open=100.0, high=100.2, low=97.0 if i == 1 else 99.5,
            close=98.0 if i == 1 else 100.0,
        )
        for i in range(1, 73)
    ]
    nvda_after = [trigger_bars[-1]] + [
        Candle(
            ts=(t0 + timedelta(hours=i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            open=100.0 if i == 1 else 101.4,
            high=101.5 if i == 1 else (103.0 if i == 2 else 101.8),
            low=99.5 if i == 1 else 101.0,
            close=101.4 if i == 1 else 102.6,
        )
        for i in range(1, 73)
    ]

    monkeypatch.setattr(main, "STRATEGIES", (_SyntheticStrategy,))
    monkeypatch.setattr(main, "_fomc_suppressions", lambda conn, now: {})
    monkeypatch.setattr(
        notify, "send_signal",
        lambda stored, **kw: "tg-101" if stored["symbol"] == "ZEC" else None,
    )
    monkeypatch.setattr(main, "fetch_ohlcv", lambda sym, tf="1h", limit=300, since_ms=None: trigger_bars)

    with connect(":memory:") as conn:
        assert main.scan_once(conn, symbols=["ZEC", "NVDA"], send=True, now=t0) == 2

        zec_row = conn.execute("SELECT * FROM signals WHERE symbol='ZEC'").fetchone()
        nvda_row = conn.execute("SELECT * FROM signals WHERE symbol='NVDA'").fetchone()
        assert zec_row["telegram_msg_id"] == "tg-101" and zec_row["notified_at"] is not None
        assert nvda_row["telegram_msg_id"] is None and nvda_row["notified_at"] is None
        assert watch._last_status(conn, "telegram") == "down"

        # Repeating same bar dedups cleanly via ux_signal_dedup.
        main._reset_backoff()
        assert main.scan_once(conn, symbols=["ZEC", "NVDA"], send=True, now=t0) == 0
        assert conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 2

        # New bar 2h later is suppressed by cooldown under injected clock.
        main._reset_backoff()
        monkeypatch.setattr(main, "fetch_ohlcv", lambda sym, tf="1h", limit=300, since_ms=None: cooldown_bars)
        assert main.scan_once(conn, symbols=["ZEC", "NVDA"], send=True, now=t0 + timedelta(hours=2)) == 0
        sup = conn.execute(
            "SELECT decision, decision_reason FROM signals WHERE bar_ts = ?", (t_cool_iso,)
        ).fetchall()
        assert len(sup) == 2 and all(r["decision"] == "SUPPRESSED" and "cooldown" in r["decision_reason"] for r in sup)

        # Manual fills via poll_once including duplicate callback replay.
        updates = [
            {"update_id": 10, "callback_query": {
                "id": "cb-1", "data": f"taken:{zec_row['id']}",
                "message": {"chat": {"id": 555}, "message_id": 101, "text": "ZEC LONG"},
            }},
            {"update_id": 11, "callback_query": {
                "id": "cb-dup", "data": f"taken:{zec_row['id']}",
                "message": {"chat": {"id": 555}, "message_id": 101, "text": "ZEC LONG"},
            }},
            {"update_id": 12, "callback_query": {
                "id": "cb-2", "data": f"pass:{nvda_row['id']}",
                "message": {"chat": {"id": 555}, "message_id": 102, "text": "NVDA LONG"},
            }},
        ]
        _capture_posts(monkeypatch, updates)
        assert telegram_poll.poll_once(conn, TOKEN, 0) == 13
        fills = conn.execute("SELECT signal_id, taken FROM manual_fills ORDER BY signal_id").fetchall()
        assert [(f["signal_id"], f["taken"]) for f in fills] == [(zec_row["id"], 1), (nvda_row["id"], 0)]

        # Resolve both signals against continuous post-trigger candles.
        monkeypatch.setattr(
            main, "fetch_ohlcv",
            lambda sym, tf="1h", limit=300, since_ms=None: zec_after if sym == "ZEC" else nvda_after,
        )
        assert main.resolve_pending(conn, max_hold_bars=72) == 2

        sb_update = {"update_id": 13, "message": {"chat": {"id": 555}, "text": "📊 Scoreboard"}}
        calls = _capture_posts(monkeypatch, [sb_update])
        telegram_poll.poll_once(conn, TOKEN, 13)
        body = [c for c in calls if c[0].endswith("/sendMessage")][0][1]["text"]

    assert "· cripto (e2e-v1)" in body and "· acciones (e2e-v1)" in body
    assert "-1.00R" in body and "+1.00R" in body
    assert "quedan en pausa" not in body
    assert "De lo que sí tomaste: 1 resueltas" in body


def test_resolve_pending_refuses_shifted_window_after_gap(monkeypatch):
    t0 = datetime(2026, 9, 1, 0, 0, tzinfo=timezone.utc)
    bar_ts = t0.strftime("%Y-%m-%dT%H:%M:%SZ")
    shifted = [
        Candle(
            ts=(t0 + timedelta(hours=10 + i)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            open=100.0, high=103.0, low=99.5, close=102.6,
        )
        for i in range(122)
    ]
    seen_since: list[int | None] = []

    def fake_fetch(symbol, timeframe="1h", limit=300, since_ms=None):
        seen_since.append(since_ms)
        return shifted

    monkeypatch.setattr(main, "fetch_ohlcv", fake_fetch)

    with connect(":memory:") as conn:
        insert_signal(
            conn, ruleset_version="v1", emitted_at=bar_ts, bar_ts=bar_ts,
            symbol="ZEC", timeframe="1h", side="LONG", decision="SENT",
            decision_reason="fixture", gates_passed=["rsi_extreme"], gates_failed=[],
            trigger={"rsi": 25.0, "close": 100.0}, regime="TREND_PULLBACK",
            entry_price=100.0, sl_price=98.0, tp1_price=101.4, tp2_price=102.6,
            r_unit=2.0, rr_tp1=0.7, rr_tp2=1.3, breakeven_wr=0.74,
        )
        conn.commit()
        resolved = main.resolve_pending(conn, max_hold_bars=72)
        res_count = conn.execute("SELECT COUNT(*) FROM resolutions").fetchone()[0]
        gap_status = watch._last_status(conn, "resolve:ZEC")

    assert seen_since == [int(t0.timestamp() * 1000)]
    assert resolved == 0
    assert res_count == 0
    assert gap_status == "gap"
