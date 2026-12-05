"""Wiring. Two loops and nothing else.

Deliberately thin: every decision lives in the module that owns it, so this file
has no thresholds, no calendars and no judgement. The legacy bot's equivalent grew
to 1,299 lines and became the module every other module imported back.

  scan     -- fetch closed candles, evaluate, store every evaluation, notify the SENT
  resolve  -- walk forward the signals that are still open and write their outcome

Not started here: no execution, no exchange keys. The operator trades by hand.
"""
from __future__ import annotations

import argparse
import time
from datetime import datetime, timedelta, timezone

from . import breakout, equities, kill_rule, llm_note, notify, rules, telegram_poll, watch
from .feed import FeedUnavailable, fetch_ohlcv
from .geometry import InvalidGeometry, assert_geometry
from . import knowledge_clock
from .knowledge import cache
from .resolver import RESOLVER_VERSION, resolve
from .store import RowRejected, connect, insert_resolution, insert_signal

# Fixed for the whole evaluation window. Six rather than one is a universe
# decision, not a fitted parameter: thresholds stay at textbook values, and a
# single symbol at the old <=3 alerts/week cap needed ~10 weeks to reach n=30.
SYMBOLS = ["ZEC", "TAO", "BTC", "ETH", "SOL", "BNB"]

# Acciones, agregadas 2026-08-23. El universo y el porque estan en equities.py; la
# medicion que lo justifica, en EQUITIES.md. Van en su propia lista y no mezcladas
# en SYMBOLS porque casi todo lo que las distingue -- el reloj, el lado operable,
# el feed -- se decide por pertenencia a este conjunto.
EQUITY_SYMBOLS = equities.EQUITY_SYMBOLS
ALL_SYMBOLS = SYMBOLS + EQUITY_SYMBOLS
TIMEFRAME = "1h"

# Every strategy module here is evaluated against every symbol, every scan --
# ruleset_version (each module's own hash) is what tells their `signals` rows
# apart, so adding a strategy is adding it to this tuple, not a second copy
# of the loop below. Neither has a demonstrated edge yet (see notify.py).
# breakout retired 2026-08-21, not deleted: +0.014R against its own no-gate baseline
# of +0.026R -- the filter took value away, at 16 alerts a week. Numbers and the 4h/1D
# runs in HYPOTHESES.md. Re-enable by putting it back in this tuple.
STRATEGIES = (rules,)
MAX_HOLD_BARS = 72         # the max-hold decision, 2026-08-21
SCAN_SLEEP_SECONDS = 300
FOMC_WINDOW_HOURS = 24     # how close to the meeting (either side) rules.py suppresses


def _now(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def _parse_iso(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _fomc_suppressions(conn, now: datetime) -> dict[str, dict]:
    """The one place that consults the knowledge cache -- rules.py stays pure
    and only reads whatever this returns. The asymmetry is cache.require()'s
    on_stale="open": a stale or missing calendar entry must NOT suppress, and
    that miss is logged to `heartbeats` (visible next to scan/feed status)
    instead of silently behaving as "nothing to suppress today". Only a
    FRESH entry inside the +/-24h window produces an active suppression."""
    value, status = cache.require(conn, "fomc_calendar", on_stale="open", now=now)
    if status != cache.FRESH:
        watch.record(conn, "knowledge:fomc_calendar", status,
                     "not suppressing (fail-open)", now.isoformat())
        return {}
    meeting = _parse_iso(value.get("next_meeting_date", "")) if value else None
    if meeting is None or abs((meeting - now).total_seconds()) > FOMC_WINDOW_HOURS * 3600:
        return {}
    return {"fomc_calendar": {"event": "FOMC meeting", "date": value["next_meeting_date"]}}


def _in_cooldown(conn, row, now: datetime | None = None) -> bool:
    """True if this symbol and side already alerted inside the holding window.

    A breakout keeps breaking out: on 2026-08-19 the rule fired five times on one
    ETH ramp, which is one trade counted five times. That is the same serial
    autocorrelation that made a +0.110R exit look real until entries were spaced
    out, so alerting inherits the same rule -- one signal per episode.

    MAX_HOLD_BARS is the window, not a tuned number: while the first signal is
    still open, a second one on the same move is not new information.

    It deliberately does NOT filter by ruleset. A pullback and a breakout on the same
    symbol and side hours apart are very nearly the same trade, and counting them as
    two independent samples toward the kill rule would inflate the evidence with the
    same serial autocorrelation that already made a +0.110R exit evaporate once.

    `now` is injectable so a replay passes the candle's clock; reading the wall clock
    unconditionally meant any backtest reusing this suppressed nothing at all.
    """
    # MAX_HOLD_BARS son VELAS; esta consulta compara TIMESTAMPS. En cripto da igual
    # -- una vela horaria es una hora de reloj. En acciones no: 72 velas son 15.5
    # dias naturales, y restar 72 horas dejaria el enfriamiento en 14 velas, que es
    # la misma subida avisada cinco veces.
    hours = equities.cooldown_hours(row["symbol"], MAX_HOLD_BARS)
    cutoff = ((now or datetime.now(timezone.utc)) - timedelta(hours=hours)).isoformat()
    hit = conn.execute(
        "SELECT 1 FROM signals WHERE decision = 'SENT' AND symbol = ? AND side = ? "
        "AND emitted_at > ? LIMIT 1",
        (row["symbol"], row["side"], cutoff)).fetchone()
    return hit is not None


def _evaluate_and_store(conn, strategy, symbol: str, candles, suppressions,
                        send: bool, now: datetime | None = None) -> bool:
    """One strategy module, one symbol, the newest closed candle: evaluate,
    store every evaluation, notify on SENT. Same steps regardless of which
    module in STRATEGIES is passed in -- this is what keeps a second (or
    third) ruleset a one-line addition instead of a second copy of this."""
    row = strategy.evaluate(symbol, TIMEFRAME, candles, len(candles) - 1,
                            suppressions=suppressions)
    if row is None:
        return False
    # La kill-rule, aplicada. Va antes que todo lo demas porque un universo
    # retirado no emite, punto -- y la evaluacion se sigue guardando, que es lo
    # que permite comprobar despues si retirarlo fue correcto.
    if row.get("decision") == "SENT" and kill_rule.is_retired(conn, equities.universe_of(symbol)):
        row["decision"] = "SUPPRESSED"
        fila = kill_rule.retirement(conn, equities.universe_of(symbol))
        row["decision_reason"] = (f"universo retirado el {fila['retired_at'][:10]}: "
                                  f"{fila['note']}")
    # El lado se decide aqui y no en rules.py, por la misma razon que el calendario
    # FOMC: es contexto del universo, no parte de la regla. rules.py sigue siendo
    # una funcion pura de sus argumentos.
    if row.get("decision") == "SENT" and not equities.side_allowed(symbol, row["side"]):
        row["decision"] = "SUPPRESSED"
        row["decision_reason"] = equities.side_rejection_reason(symbol, row["side"])
    if row.get("decision") == "SENT" and _in_cooldown(conn, row, now=now):
        row["decision"] = "SUPPRESSED"
        row["decision_reason"] = "cooldown: same episode already alerted"
    if row.get("decision") == "SENT":
        row["llm_verdict"] = llm_note.annotate(row)     # annotates, never gates
    try:
        signal_id = insert_signal(conn, **row)
    except RowRejected as exc:
        if exc.constraint == "ux_signal_dedup":         # same bar, already stored
            return False
        raise
    conn.commit()
    if row.get("decision") != "SENT":
        return False
    if send:
        stored = dict(conn.execute("SELECT * FROM signals WHERE id = ?",
                                   (signal_id,)).fetchone())
        # A row id counts every evaluation, suppressed ones included, so the first
        # real alert came out as #21 and would keep jumping by however many candles
        # were quietly rejected in between. What belongs in a message to a human is
        # a count of alerts actually sent: 1, 2, 3.
        stored["alert_no"] = conn.execute(
            "SELECT COUNT(*) FROM signals WHERE decision = 'SENT' AND id <= ?",
            (signal_id,)).fetchone()[0]
        # 'SENT' means decided, not delivered: a None return is a lost message.
        msg_id = notify.send_signal(stored, current_price=candles[-1].close)
        if msg_id is None:
            watch.record(conn, "telegram", "down",
                         f"alert {signal_id} decided but not delivered", _now(now))
        else:
            conn.execute(
                "UPDATE signals SET notified_at = ?, telegram_msg_id = ? WHERE id = ?",
                (_now(now), str(msg_id), signal_id),
            )
        conn.commit()
    return True


# Espera adaptativa por simbolo. No sabe de calendarios ni de husos: si el feed
# devuelve la MISMA vela que la vez pasada, es que no habia nada nuevo, y preguntar
# otra vez en cinco minutos tampoco lo habra. La espera se dobla hasta un tope.
#
# Existe porque la bolsa abre el 19% de la semana (6.5h x 5 de 168) y sin esto las
# 29 acciones generan ~8,100 peticiones diarias a Yahoo, cuatro de cada cinco por
# velas que no pueden existir. Yahoo no responde a eso con un error claro: empieza
# a devolver vacio, el simbolo cae a FeedUnavailable y deja de vigilarse con la
# unica huella de un latido en rojo.
#
# En cripto casi nunca actua: siempre hay vela nueva, asi que el contador se
# reinicia y la espera vuelve al minimo.
IDLE_BACKOFF_MAX_SECONDS = 3600
_last_bar_seen: dict[str, str] = {}
_skip_until: dict[str, float] = {}
_idle_wait: dict[str, float] = {}


def _reset_backoff() -> None:
    """Para los tests: el estado vive en memoria y no debe filtrarse entre casos."""
    _last_bar_seen.clear()
    _skip_until.clear()
    _idle_wait.clear()


def scan_once(conn, symbols=ALL_SYMBOLS, send=True,
              now: datetime | None = None) -> int:
    """Evaluate the newest closed candle of every symbol, against every
    strategy in STRATEGIES. Returns signals sent, pooled across strategies."""
    sent = 0
    clock = now or datetime.now(timezone.utc)
    suppressions = _fomc_suppressions(conn, clock)
    for symbol in symbols:
        # Con 35 simbolos, que uno falle es rutina; que ese fallo se lleve el barrido
        # de los otros 34 no lo es. Se registra por simbolo -- sigue distinguiendose
        # de "mire y no habia nada", que es lo que importa -- y el ciclo continua.
        if time.time() < _skip_until.get(symbol, 0.0):
            continue                                   # sin vela nueva posible todavia
        try:
            candles = fetch_ohlcv(symbol, TIMEFRAME, limit=300)
        except FeedUnavailable as exc:
            watch.record(conn, f"scan:{symbol}", "down", str(exc), _now(clock))
            conn.commit()
            continue
        if len(candles) < 2:
            continue
        for strategy in STRATEGIES:
            if _evaluate_and_store(conn, strategy, symbol, candles, suppressions,
                                   send, now=clock):
                sent += 1
        if candles[-1].ts == _last_bar_seen.get(symbol):
            espera = min(max(_idle_wait.get(symbol, 0.0) * 2, SCAN_SLEEP_SECONDS),
                         IDLE_BACKOFF_MAX_SECONDS)
        else:
            espera = 0.0                               # vela nueva: volver al ritmo normal
        _idle_wait[symbol] = espera
        _skip_until[symbol] = time.time() + espera
        _last_bar_seen[symbol] = candles[-1].ts

        watch.record(conn, f"scan:{symbol}", "ok", f"evaluated bar {candles[-1].ts}", _now(clock))
        conn.commit()
    return sent


def resolve_pending(conn, max_hold_bars: int = MAX_HOLD_BARS,
                    now: datetime | None = None) -> int:
    """Resolve every SENT signal that has no resolution yet and has enough candles."""
    pending = conn.execute(
        "SELECT s.* FROM signals s LEFT JOIN resolutions r ON r.signal_id = s.id "
        "WHERE s.decision = 'SENT' AND r.signal_id IS NULL"
    ).fetchall()
    resolved = 0
    for row in pending:
        try:
            geometry = assert_geometry(row["side"], row["entry_price"], row["sl_price"],
                                       row["tp1_price"], row["tp2_price"])
        except InvalidGeometry:
            continue                                        # the schema should have caught it
        bar_dt = _parse_iso(row["bar_ts"])
        since_ms = (int(bar_dt.timestamp() * 1000)
                    if bar_dt is not None and not equities.is_equity(row["symbol"]) else None)
        try:
            if since_ms is not None:
                candles = fetch_ohlcv(row["symbol"], row["timeframe"],
                                      limit=max_hold_bars + 50, since_ms=since_ms)
            else:
                candles = fetch_ohlcv(row["symbol"], row["timeframe"],
                                      limit=max_hold_bars + 50)
        except FeedUnavailable:
            continue                                        # se reintenta en el proximo ciclo
        if not candles:
            continue
        # Continuidad: si la vela mas antigua que devolvio el feed ya es posterior
        # al disparo (bar_ts), se perdieron las velas iniciales tras la entrada.
        # Resolver sobre un tramo desplazado inventaria un resultado falso.
        earliest_dt = _parse_iso(candles[0].ts)
        if bar_dt is not None and earliest_dt is not None:
            if earliest_dt > bar_dt:
                watch.record(
                    conn, f"resolve:{row['symbol']}", "gap",
                    f"signal {row['id']} bar_ts={row['bar_ts']} precedes earliest candle {candles[0].ts}",
                    _now(now),
                )
                conn.commit()
                continue
            after = [c for c in candles if (_parse_iso(c.ts) or earliest_dt) > bar_dt]
        else:
            if candles[0].ts > row["bar_ts"]:
                watch.record(
                    conn, f"resolve:{row['symbol']}", "gap",
                    f"signal {row['id']} bar_ts={row['bar_ts']} precedes earliest candle {candles[0].ts}",
                    _now(now),
                )
                conn.commit()
                continue
            after = [c for c in candles if c.ts > row["bar_ts"]]
        if len(after) < max_hold_bars:
            continue                                        # not enough history yet, try later
        result = resolve(geometry, after, max_bars=max_hold_bars)
        if result.outcome == "VOID":
            continue
        insert_resolution(conn, signal_id=row["id"], resolver_version=RESOLVER_VERSION,
                          resolved_at=_now(now), **result.as_row())
        conn.commit()
        resolved += 1
    return resolved



def run_forever(db_path: str | None = None) -> None:
    if notify.TELEGRAM_TOKEN:  # buttons need someone reading getUpdates; own thread, own connection
        telegram_poll.start_background(notify.TELEGRAM_TOKEN, db_path)
    with connect(db_path) as conn:
        while True:
            try:
                sent = scan_once(conn)
                resolved = resolve_pending(conn)
                # Despues de resolver, no antes: la kill-rule mide sobre resueltas,
                # y evaluarla primero la dejaria siempre una pasada por detras.
                for strategy in STRATEGIES:
                    for entry in kill_rule.evaluate(conn, ruleset=strategy.RULESET_VERSION):
                        notify.send_telegram(kill_rule.announcement(entry))
                        watch.record(conn, f"kill_rule:{entry['universe']}", "retired",
                                     f"n={entry['n_resolved']} ci_upper={entry['ci_upper']:+.3f}",
                                     _now())
                        conn.commit()
                refreshed = knowledge_clock.refresh_if_due(conn, _now())
                print(f"[{_now()}] sent={sent} resolved={resolved} knowledge={refreshed}", flush=True)
            except FeedUnavailable as exc:
                # A dead feed must look different from a quiet market. This is the
                # distinction the legacy bot could not make for 54 days.
                watch.record(conn, "feed", "down", str(exc), _now())
                conn.commit()
                print(f"[{_now()}] FEED DOWN: {exc}", flush=True)
            time.sleep(SCAN_SLEEP_SECONDS)


def main() -> int:
    parser = argparse.ArgumentParser(description="Zenith instrument")
    parser.add_argument("--db", default=None)
    parser.add_argument("--once", action="store_true", help="one pass, then exit")
    parser.add_argument("--no-send", action="store_true", help="evaluate but do not notify")
    args = parser.parse_args()
    if not args.once:
        run_forever(args.db)
        return 0
    with connect(args.db) as conn:
        sent = scan_once(conn, send=not args.no_send)
        resolved = resolve_pending(conn)
        print(f"sent={sent} resolved={resolved}")
        print(watch.format_weekly_pulse(watch.weekly_pulse(conn, "scan:ZEC", 60)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
