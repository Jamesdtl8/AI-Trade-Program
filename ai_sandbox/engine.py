"""AI sandbox engine: glues every layer together as one asyncio coroutine.

Started by :mod:`ai_sandbox.service`. One instance per process.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from .grader import processor as grader_processor
from . import (
    alert_parser,
    candle_monitor,
    config,
    db,
    discord_notifier,
    entry_fill,
    entry_rules,
    massive_bridge,
    news_scanner_feed,
    news_scanner_parser,
    news_classify,
    position_monitor,
    price_data,
    scanner_feed,
    t212_ai,
    ticker_context,
)
from .slot_manager import QueuedAlert, Slot, SlotManager

_log = logging.getLogger("ai_sandbox.engine")


def _t212_detail_short(body: Any, http_status: int) -> str:
    if isinstance(body, dict):
        for k in ("description", "detail", "message", "errorMessage", "title", "humanMessage"):
            v = body.get(k)
            if v:
                return str(v)[:220]
        errs = body.get("errors")
        if isinstance(errs, list) and errs:
            return str(errs[0])[:220]
    try:
        s = json.dumps(body, default=str)
        if len(s) > 240:
            return s[:240] + "…"
        return s
    except Exception:
        return f"t212_http_{http_status}"


def _t212_error_blob(body: Any, http_status: int) -> str:
    try:
        return json.dumps({"http_status": http_status, "body": body}, default=str)
    except Exception:
        return json.dumps({"http_status": http_status, "body": repr(body)})


def _normalize_scorer_decision(decision: dict[str, Any]) -> None:
    raw = decision.get("decision")
    if isinstance(raw, str):
        decision["decision"] = raw.strip().upper()


def _alert_row_summary_db(alert_id: int) -> dict[str, Any] | None:
    if not alert_id:
        return None
    ar = db.fetchone(
        "SELECT id, ts, type, raw, parsed_json, news_class FROM alerts WHERE id=?",
        (int(alert_id),),
    )
    if not ar:
        return None
    pj = None
    if ar["parsed_json"]:
        try:
            pj = json.loads(ar["parsed_json"])
        except Exception:
            pj = None
    return {
        "id": int(ar["id"]),
        "ts": float(ar["ts"]),
        "type": ar["type"],
        "news_class": ar["news_class"],
        "parsed": pj,
        "raw_excerpt": (str(ar["raw"] or "")[:800]),
    }


def _failed_trade_audit_blob(
    *,
    raw_ticker: str,
    t212_code: str | None,
    alert: dict[str, Any],
    decision: dict[str, Any],
    alert_id: int | None,
    entry: float,
    tp_plan: float,
    stop: float,
    max_entry: float,
    quantity: float,
    phase: str,
    broker_rejection: dict[str, Any],
) -> dict[str, Any]:
    aid = int(alert_id) if alert_id else None
    score_chain = db.scores_for_alert(aid) if aid else []
    ar_sum = _alert_row_summary_db(aid) if aid else None
    return {
        "failed_ts": time.time(),
        "market_phase": phase,
        "raw_scanner_ticker": raw_ticker,
        "t212_instrument": t212_code,
        "scorer_decision": decision,
        "alert_at_trade": alert,
        "alert_row": ar_sum,
        "scores_for_alert": score_chain,
        "planned_entry": {
            "planned_entry": entry,
            "tp": tp_plan,
            "stop": stop,
            "max_entry_limit": max_entry,
            "quantity_attempted": quantity,
        },
        "broker_rejection": broker_rejection,
    }


class Engine:
    def __init__(self) -> None:
        self.mgr = SlotManager()
        self._trade_lock = asyncio.Lock()
        self._monitor_tasks: dict[int, asyncio.Task] = {}
        self._candle_tasks: dict[int, asyncio.Task] = {}
        self._scanner_recent: list[dict[str, Any]] = []
        self._scanner_recent_max = 200
        self._api_spend_today_gbp = 0.0
        self._scan_count = 0
        self._score_count = 0
        self._last_event_ts: float = 0.0

    # ── status for the dashboard ─────────────────────────────────────────
    def status(self) -> dict[str, Any]:
        return {
            "enabled": config.trading_enabled(),
            "credentials_ok": config.t212_credentials_ok(),
            "t212_env": config.t212_env(),
            "candle_model": config.candle_model_enabled(),
            "candle_stake_gbp": config.candle_stake_gbp(),
            "candle_entry_gap_pct": config.candle_entry_gap_pct(),
            "scanner_recent_count": self._scan_count,
            "scored": self._score_count,
            "last_event_age_s": (time.time() - self._last_event_ts) if self._last_event_ts else None,
            "queue_size": len(self.mgr.state.queue),
            "candle_setups_active": len(db.candle_setup_list_active()) if config.candle_model_enabled() else 0,
            "massive": massive_bridge.stream_status(),
        }

    def scanner_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return list(self._scanner_recent[-limit:])

    def slots_snapshot(self) -> dict[str, Any]:
        self.mgr.sweep_expired_cooling()
        return self.mgr.snapshot()

    def reset_after_wipe(self) -> None:
        self._scanner_recent.clear()
        self._scan_count = 0
        self._score_count = 0
        self._last_event_ts = 0.0
        self.mgr = SlotManager()
        for task in list(self._monitor_tasks.values()):
            task.cancel()
        self._monitor_tasks.clear()
        for task in list(self._candle_tasks.values()):
            task.cancel()
        self._candle_tasks.clear()

    # ── main loop ────────────────────────────────────────────────────────
    async def run(self) -> None:
        db.init()
        try:
            n_ticks = db.monitor_log_backfill_all_exit_ticks()
            n_audit = db.repair_unfinalized_trade_audits()
            n_candle = db.backfill_candle_decision_history_from_scores()
            if n_ticks or n_audit or n_candle:
                _log.info(
                    "startup backfill: exit_ticks=%d trade_audits_repaired=%d candle_history=%d",
                    n_ticks,
                    n_audit,
                    n_candle,
                )
        except Exception:
            _log.exception("startup monitor/audit backfill failed")
        _log.info(
            "AI sandbox engine starting (enabled=%s, creds_ok=%s, env=%s)",
            config.trading_enabled(),
            config.t212_credentials_ok(),
            config.t212_env(),
        )
        # Restore the watch queue persisted from the previous process.
        self.mgr.hydrate_from_db()
        # Build the T212 instrument map up front so the FIRST trade has a
        # populated map to resolve against (otherwise the AI would reject
        # every TRADE as ticker_not_on_t212 until the main bot wakes up).
        try:
            if config.trading_enabled():
                n = await t212_ai.refresh_ticker_map(force=True)
                _log.info("AI sandbox ticker map ready: %d entries", n)
            else:
                _log.info("AI sandbox ticker map skipped (AI_TRADING_ENABLED=0)")
        except Exception:
            _log.exception("initial ticker map build failed (will retry on demand)")
        if massive_bridge.start_streams():
            asyncio.create_task(self._massive_symbol_sync_loop(), name="ai-massive-symbol-sync")
        asyncio.create_task(t212_ai.run_positions_poller(), name="ai-t212-positions-poller")
        asyncio.create_task(t212_ai.run_account_summary_poller(), name="ai-t212-account-poller")
        asyncio.create_task(self._ticker_map_refresher(), name="ai-ticker-map-refresh")
        asyncio.create_task(self._position_reconciler(), name="ai-t212-position-reconcile")
        asyncio.create_task(self._backfill_broker_pnl_loop(), name="ai-broker-pnl-backfill")
        if await t212_ai.wait_for_positions_cache(45.0):
            try:
                await self._resume_open_trades_after_restart()
            except Exception:
                _log.exception("resume OPEN trades failed")
        else:
            _log.warning("positions cache empty after startup wait — resume deferred to reconciler")

        if config.candle_model_enabled():
            self._resume_candle_setups()
        else:
            asyncio.create_task(self._grader_backfill_loop(), name="ai-grader-backfill")

        async def _scanner_tail():
            async for msg in scanner_feed.tail(interval=1.0, start_at_end=True):
                try:
                    await self._handle_message(msg)
                except Exception:
                    _log.exception("error handling scanner message")

        async def _news_tester_tail():
            async for msg in news_scanner_feed.tail(interval=1.0, start_at_end=True):
                try:
                    await self._handle_news_tester_message(msg)
                except Exception:
                    _log.exception("error handling news-tester message")

        if config.news_feed_enabled():
            _log.info("news-tester feed enabled → GPT grader (news_scanner_feed.jsonl)")
            await asyncio.gather(_scanner_tail(), _news_tester_tail())
        else:
            _log.info("news-tester feed disabled; all-in-one-scanner only")
            await _scanner_tail()

    async def _grader_backfill_loop(self) -> None:
        """Grade tickers that missed GPT due to old rules, state drift, or REV V/BTT V pauses.
        Also periodically sweeps stale PENDING_AI states (ticker stuck because AI call
        failed and no new alert arrived to trigger the inline recovery).
        """
        await asyncio.sleep(8.0)
        while True:
            try:
                from .grader import reconcile as _rec

                n = await _rec.run_backfill(self)
                if n:
                    self._score_count += n
                    _log.info("grader backfill complete: %d graded", n)
                cleared = _rec.clear_stale_pending_ai()
                if cleared:
                    _log.info("stale PENDING_AI sweep cleared %d ticker(s)", cleared)
            except Exception:
                _log.exception("grader backfill loop failed")
            await asyncio.sleep(120.0)

    # ── periodic ticker-map refresh (6h TTL is internal) ─────────────────
    async def _ticker_map_refresher(self) -> None:
        while True:
            interval = max(60.0, float(config.ai_t212_instrument_map_ttl_seconds()))
            await asyncio.sleep(interval)
            try:
                if not config.trading_enabled():
                    continue
                await t212_ai.refresh_ticker_map(force=False)
            except Exception:
                _log.exception("ticker_map_refresher iteration failed")

    async def _massive_symbol_sync_loop(self) -> None:
        """Keep Massive WS subscribed to all open AI sandbox + candle-setup tickers."""
        while True:
            try:
                if massive_bridge.enabled():
                    syms: set[str] = set()
                    for row in db.fetchall(
                        "SELECT ticker FROM trades WHERE status IN ('OPEN','SELL_PENDING')"
                    ):
                        tk = massive_bridge.scanner_symbol(str(row["ticker"] or ""))
                        if tk:
                            syms.add(tk)
                    for row in db.candle_setup_list_active():
                        tk = massive_bridge.scanner_symbol(str(row.get("ticker") or ""))
                        if tk:
                            syms.add(tk)
                    for s in self.mgr.state.slots:
                        if s.ticker and s.state in ("ACTIVE", "SELL_PENDING"):
                            tk = massive_bridge.scanner_symbol(str(s.ticker))
                            if tk:
                                syms.add(tk)
                    massive_bridge.register_symbols(sorted(syms))
                    await massive_bridge.refresh_subscriptions()
            except Exception:
                _log.debug("massive symbol sync failed", exc_info=True)
            await asyncio.sleep(3.0)

    async def _stop_monitor_for_slot_ix(self, slot_ix: int) -> None:
        t = self._monitor_tasks.pop(slot_ix, None)
        if t and not t.done():
            t.cancel()
            try:
                await asyncio.wait_for(t, timeout=3)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

    async def _close_open_trade_external(
        self, *, trade_id: int, slot_ix: int, slot_obj: Slot | None, reason: str
    ) -> None:
        row = db.fetchone("SELECT * FROM trades WHERE id=? AND status='OPEN'", (trade_id,))
        if not row:
            return
        row_d = dict(row)
        t212_tkr = str(row_d.get("ticker") or "").strip().upper()
        if t212_tkr:
            qty_live = await t212_ai.broker_long_quantity(t212_tkr, retries=4)
            if qty_live > 1e-6:
                if 0 <= slot_ix < config.SLOT_COUNT:
                    slot_use = slot_obj or self.mgr.state.slots[slot_ix]
                    if slot_use.state != "ACTIVE" or slot_use.trade_id != trade_id:
                        await self._try_activate_monitored_trade(
                            row_d,
                            qty_live,
                            resume_reason="reconcile_broker_still_long",
                        )
                        _log.warning(
                            "AI RECONCILE aborted external close id=%s — broker still long %s qty=%.4f",
                            trade_id,
                            t212_tkr,
                            qty_live,
                        )
                return

        await self._stop_monitor_for_slot_ix(slot_ix)
        ts_done = time.time()
        try:
            db.trade_audit_note_external_close(
                trade_id,
                reason=reason,
                exit_ts=ts_done,
                risk_extra={"path": "engine_reconcile"},
            )
        except Exception:
            _log.exception("trade_audit external close failed id=%s", trade_id)
        db.execute(
            """UPDATE trades SET status='CLOSED', exit_ts=?, exit_reason=?,
                  pnl_pct=NULL, pnl_gbp=NULL
               WHERE id=? AND status='OPEN'""",
            (ts_done, reason[:500], trade_id),
        )
        if slot_obj is not None:
            await self.mgr.force_reset_slot(slot_obj)
        _log.warning("external trade reconcile id=%s slot=%s reason=%s", trade_id, slot_ix, reason)

    async def _release_stale_slot(self, slot: Slot, *, reason: str) -> None:
        """Free ACTIVE/SELL_PENDING slot when SQL trade is no longer OPEN (or missing)."""
        await self._stop_monitor_for_slot_ix(int(slot.index))
        await self.mgr.force_reset_slot(slot)
        _log.warning(
            "AI RECONCILE released stale slot=%s t212=%s trade_id=%s (%s)",
            slot.index,
            slot.ticker,
            slot.trade_id,
            reason,
        )

    async def _try_activate_monitored_trade(
        self,
        row: dict[str, Any],
        qty_live: float,
        *,
        resume_reason: str = "resumed_after_restart",
    ) -> None:
        """Assign slot + spawn :func:`position_monitor.run_slot` for a verified OPEN trade row."""
        tid = int(row["id"])
        s_ix = int(row["slot"])
        slot_o = self.mgr.state.slots[s_ix]
        await self._stop_monitor_for_slot_ix(s_ix)
        t212_tkr = str(row["ticker"] or "").strip().upper()

        db_qty = float(row.get("quantity") or 0.0)
        if abs(db_qty - qty_live) > 1e-4 and qty_live > 0:
            try:
                db.execute(
                    "UPDATE trades SET quantity=? WHERE id=?",
                    (qty_live, tid),
                )
            except Exception:
                pass

        entry_f = float(row.get("entry_price") or 0.0)
        peak_f = entry_f
        try:
            stored_peak = row.get("peak_price")
            if stored_peak is not None:
                peak_f = max(peak_f, float(stored_peak))
        except (TypeError, ValueError):
            pass
        try:
            pos_row = await t212_ai.position_row_for_ticker(t212_tkr, bypass_cache=False)
            if pos_row:
                live_px = float(pos_row.get("currentPrice") or 0.0)
                if live_px > 0:
                    peak_f = max(peak_f, live_px)
        except Exception:
            pass
        if peak_f > entry_f:
            try:
                db.trade_update_peak_price(tid, peak_f)
            except Exception:
                pass
        try:
            tp_row = float(row.get("tp") or 0.0)
        except (TypeError, ValueError):
            tp_row = 0.0
        tp_v = tp_row if tp_row > 0 else config.profit_target_price(entry_f)
        stop_v = float(row.get("stop") or 0.0)
        cap_gb = float(row.get("capital_gbp") or 0.0)
        quote_head = t212_tkr.split("_")[0]

        alert_reload: dict[str, Any] = {}
        alert_pk = row.get("alert_id")
        if alert_pk:
            alert_row = db.fetchone(
                "SELECT parsed_json FROM alerts WHERE id=?",
                (int(alert_pk),),
            )
            if alert_row is not None:
                try:
                    pj = alert_row["parsed_json"]
                except (KeyError, IndexError, TypeError):
                    pj = None
                if pj:
                    try:
                        alert_reload = json.loads(pj) or {}
                    except Exception:
                        pass

        raw_tkr = quote_head
        if isinstance(alert_reload.get("ticker"), str) and alert_reload["ticker"].strip():
            raw_tkr = alert_reload["ticker"].strip().upper().lstrip("$")

        setup = {
            "ticker": t212_tkr,
            "raw_ticker": raw_tkr,
            "entry": entry_f,
            "tp": tp_v,
            "stop": stop_v,
            "capital_gbp": cap_gb or config.usd_notionals_to_gbp(qty_live * entry_f),
            "entry_pattern": None,
            "reason": resume_reason,
            "risk_flags": [],
            "alert": alert_reload,
            "highest_price": peak_f,
        }
        if db.fetchone("SELECT 1 FROM candle_setups WHERE trade_id=? LIMIT 1", (tid,)):
            setup["candle_model"] = True
        # Candle-model trades use 1m stop / ramping trail — never apply orphan reconcile grace.
        if not setup.get("candle_model") and "reconcile_orphan" in str(
            resume_reason or ""
        ).lower():
            setup["stop_grace_until"] = time.time() + float(config.RECONCILE_STOP_GRACE_SECONDS)
        await self.mgr.assign(
            slot_o,
            ticker=t212_tkr,
            trade_id=tid,
            entry=entry_f,
            tp=tp_v,
            stop=stop_v,
            capital_gbp=float(setup["capital_gbp"]),
        )
        task = asyncio.create_task(
            position_monitor.run_slot(slot_o, self.mgr, setup),
            name=f"ai-resumed-{slot_o.index}-{t212_tkr}",
        )
        self._monitor_tasks[slot_o.index] = task
        try:
            db.trade_audit_ensure_open_for_resume(tid)
        except Exception:
            _log.exception("trade_audit ensure open resume trade_id=%s", tid)
        _log.info(
            "ACTIVATE slot=%d trade_id=%s t212=%s entry=%.4f qty_live=%.4f",
            s_ix,
            tid,
            t212_tkr,
            entry_f,
            qty_live,
        )

    def _orphan_adopt_suppressed(self, tkr: str, qty: float) -> str | None:
        """Skip orphan adopt when positions API likely still shows a just-closed line."""
        window = float(config.RECONCILE_ORPHAN_SUPPRESS_SECONDS)
        if window <= 0:
            return None
        cutoff = time.time() - window
        row = db.fetchone(
            """SELECT id, status, quantity, exit_ts, open_ts, exit_reason
               FROM trades WHERE ticker=? AND (
                 (status='CLOSED' AND exit_ts IS NOT NULL AND exit_ts >= ?)
                 OR (status='SELL_PENDING' AND COALESCE(exit_ts, open_ts) >= ?)
               )
               ORDER BY COALESCE(exit_ts, open_ts) DESC LIMIT 1""",
            (tkr, cutoff, cutoff),
        )
        if not row:
            return None
        row_d = dict(row)
        db_qty = float(row_d.get("quantity") or 0.0)
        if db_qty > 1e-6:
            tol = max(1e-4, db_qty * 0.05)
            if abs(db_qty - qty) > tol:
                return None
        age = time.time() - float(row_d.get("exit_ts") or row_d.get("open_ts") or 0.0)
        return (
            f"{row_d.get('status')} trade_id={row_d.get('id')} "
            f"qty={db_qty:.4f} {age:.0f}s ago (suppress {window:.0f}s)"
        )

    def _finalize_stale_orphan_trade(self, trade_id: int, tkr: str, qty: float) -> bool:
        """Close a reconciled orphan SQL row when broker is flat and a real exit already exists."""
        row = db.fetchone(
            "SELECT id, exit_reason, quantity FROM trades WHERE id=? AND status='OPEN'",
            (int(trade_id),),
        )
        if not row:
            return False
        row_d = dict(row)
        if "reconciled" not in str(row_d.get("exit_reason") or "").lower():
            return False
        if not self._orphan_adopt_suppressed(tkr, qty):
            return False
        prior = db.fetchone(
            """SELECT id, exit_price, exit_ts, t212_close_order_id
               FROM trades WHERE ticker=? AND status='CLOSED' AND id != ?
               ORDER BY exit_ts DESC LIMIT 1""",
            (tkr, int(trade_id)),
        )
        ts_done = time.time()
        reason = (
            f"duplicate_orphan_after_close:trade_{int(prior['id'])}"
            if prior
            else "duplicate_orphan_stale_snapshot"
        )
        exit_px = float(prior["exit_price"]) if prior and prior["exit_price"] else None
        close_oid = str(prior["t212_close_order_id"] or "") if prior else ""
        exit_ts_prior = float(prior["exit_ts"]) if prior and prior["exit_ts"] else ts_done
        db.execute(
            """UPDATE trades SET status='CLOSED', exit_ts=?, exit_reason=?,
                                  exit_price=COALESCE(?, exit_price),
                                  t212_close_order_id=COALESCE(NULLIF(?, ''), t212_close_order_id),
                                  pnl_pct=0, pnl_gbp=0
               WHERE id=? AND status='OPEN'""",
            (exit_ts_prior, reason, exit_px, close_oid, int(trade_id)),
        )
        _log.warning(
            "AI RECONCILE closed stale orphan trade_id=%s ticker=%s (%s)",
            trade_id,
            tkr,
            reason,
        )
        return True

    async def _try_adopt_pending_broker_fills(
        self,
        broker_by_tkr: dict[str, float],
        broker_avgp: dict[str, float | None],
    ) -> bool:
        """On each positions snapshot: instantly link in-flight buys to candle setups."""
        if not config.candle_model_enabled():
            return False
        adopted_any = False
        for pt in t212_ai.pending_entry_tickers():
            qty = float(broker_by_tkr.get(pt, 0.0))
            if qty <= 1e-6:
                continue
            raw = pt.split("_")[0]
            setup = db.candle_setup_awaiting_fill_for_ticker(raw) or db.candle_setup_recent_failed_for_ticker(
                raw, within_sec=900.0
            )
            if not setup:
                continue
            levels_raw = json.loads(setup.get("levels_json") or "{}")
            entry_meta = levels_raw.get("entry_meta")
            alert_px = float(setup.get("alert_price") or 0)
            adopted = await candle_monitor.adopt_broker_fill_for_setup(
                setup_id=int(setup["id"]),
                ticker=raw,
                alert_price=alert_px,
                alert_id=int(setup["alert_id"]) if setup.get("alert_id") else None,
                mgr=self.mgr,
                trade_lock=None,  # the reconciler holds it here
                entry_meta=entry_meta if isinstance(entry_meta, dict) else None,
                qty_hint=qty,
                entry_hint=broker_avgp.get(pt),
            )
            if adopted:
                self._spawn_candle_task(int(setup["id"]))
                _log.warning(
                    "instant adopt %s setup #%s trade_id=%s (positions snapshot)",
                    pt,
                    setup["id"],
                    adopted[0],
                )
                adopted_any = True
        return adopted_any

    async def _capture_orphan_broker_position(
        self,
        *,
        t212_ticker: str,
        qty_live: float,
        avg_price: float | None,
    ) -> bool:
        """Attach a broker-open position to SQL + slot manager when state has no owner."""
        tkr = (t212_ticker or "").strip().upper()
        qty = float(qty_live or 0.0)
        if not tkr or qty <= 1e-6:
            return False

        suppress = self._orphan_adopt_suppressed(tkr, qty)
        if suppress:
            _log.info(
                "AI RECONCILE skip orphan adopt %s qty=%.4f — stale snapshot after recent exit (%s)",
                tkr,
                qty,
                suppress,
            )
            return False

        existing = db.fetchone(
            "SELECT * FROM trades WHERE status IN ('OPEN','SELL_PENDING') AND ticker=? ORDER BY open_ts DESC LIMIT 1",
            (tkr,),
        )
        if existing:
            row_d = dict(existing)
            if str(row_d.get("status") or "").upper() == "SELL_PENDING":
                _log.debug(
                    "AI RECONCILE skip re-activate %s — trade_id=%s SELL_PENDING (await broker flat)",
                    tkr,
                    row_d.get("id"),
                )
                return True
            try:
                slot_ix = int(row_d["slot"])
            except (TypeError, ValueError, KeyError):
                return False
            if 0 <= slot_ix < config.SLOT_COUNT:
                slot_o = self.mgr.state.slots[slot_ix]
                if slot_o.state == "COOLING":
                    await self.mgr.force_reset_slot(slot_o)
                await self._try_activate_monitored_trade(
                    row_d,
                    qty,
                    resume_reason="reconcile_existing_sql_open",
                )
                return True
            return False

        for sl in self.mgr.state.slots:
            if sl.state == "ACTIVE" and str(sl.ticker or "").strip().upper() == tkr:
                return True

        slot = await self.mgr.find_adopt_slot()
        if not slot:
            _log.warning(
                "AI RECONCILE orphan broker position ticker=%s qty=%.4f has no free slot",
                tkr,
                qty,
            )
            return False

        if not config.reconcile_orphan_positions():
            _log.info(
                "AI RECONCILE ignoring orphan broker position ticker=%s qty=%.4f "
                "(AI_RECONCILE_ORPHAN_POSITIONS=0)",
                tkr,
                qty,
            )
            return False

        raw_sym = tkr.split("_")[0]
        failed_setup = db.candle_setup_recent_failed_for_ticker(raw_sym, within_sec=900.0)
        if failed_setup and config.candle_model_enabled():
            alert_px = float(failed_setup.get("alert_price") or 0)
            levels_raw = json.loads(failed_setup.get("levels_json") or "{}")
            entry_meta = levels_raw.get("entry_meta")
            adopted = await candle_monitor.adopt_broker_fill_for_setup(
                setup_id=int(failed_setup["id"]),
                ticker=raw_sym,
                alert_price=alert_px,
                alert_id=int(failed_setup["alert_id"]) if failed_setup.get("alert_id") else None,
                mgr=self.mgr,
                trade_lock=None,  # the reconciler holds it here
                entry_meta=entry_meta if isinstance(entry_meta, dict) else None,
                qty_hint=qty,
                entry_hint=float(avg_price) if avg_price else None,
            )
            if adopted:
                self._spawn_candle_task(int(failed_setup["id"]))
                _log.warning(
                    "AI RECONCILE linked orphan %s to candle setup #%s (trade_id=%s)",
                    tkr,
                    failed_setup["id"],
                    adopted[0],
                )
                return True

        entry = float(avg_price) if avg_price is not None and avg_price > 0 else 0.0
        if entry <= 0:
            try:
                px_b, _ = await t212_ai.broker_quote_long_qty(tkr, bypass_cache=False)
                if px_b is not None and px_b > 0:
                    entry = float(px_b)
            except Exception:
                pass
        if entry <= 0:
            _log.warning(
                "AI RECONCILE orphan broker position ticker=%s qty=%.4f has no usable entry price",
                tkr,
                qty,
            )
            return False

        stop = round(entry * (1.0 - config.MAX_STOP_LOSS_PCT / 100.0), 6)
        tp = config.profit_target_price(entry)
        cap_gbp = config.usd_notionals_to_gbp(qty * entry)
        now_ts = time.time()
        trade_id = db.insert(
            """INSERT INTO trades(slot, ticker, score_id, alert_id, entry_price, tp, stop, capital_gbp,
                                  quantity, open_ts, status, t212_open_order_id, exit_reason)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                int(slot.index),
                tkr,
                None,
                None,
                entry,
                tp,
                stop,
                cap_gbp,
                qty,
                now_ts,
                "OPEN",
                "",
                "reconciled_from_broker_position",
            ),
        )
        row_new = db.fetchone("SELECT * FROM trades WHERE id=?", (trade_id,))
        if not row_new:
            return False
        await self._try_activate_monitored_trade(
            dict(row_new),
            qty,
            resume_reason="reconcile_orphan_broker_position",
        )
        _log.warning(
            "AI RECONCILE captured orphan broker position ticker=%s qty=%.4f as trade_id=%s slot=%s",
            tkr,
            qty,
            trade_id,
            slot.index,
        )
        return True

    async def _resume_open_trades_after_restart(self) -> None:
        """Reload OPEN trades from SQLite and reconcile with live T212 positions.

        Matches the Discord bot's ``resume active monitors'' behaviour — without
        this, restarts strand live broker positions behind empty in-memory slots.
        """
        if not config.t212_credentials_ok():
            return
        async with self._trade_lock:
            rows = db.fetchall(
                "SELECT * FROM trades WHERE status='OPEN' ORDER BY open_ts DESC",
            )
            seen_slot: dict[int, int] = {}  # slot_ix -> winner trade row id

            def _close_dup_sql(tid: int) -> None:
                ts_done = time.time()
                try:
                    db.trade_audit_note_external_close(
                        tid,
                        reason="duplicate_open_cleanup",
                        exit_ts=ts_done,
                        risk_extra={"path": "resume_dedupe"},
                    )
                except Exception:
                    _log.exception("trade_audit resume dup cleanup id=%s", tid)
                db.execute(
                    """UPDATE trades SET status='CLOSED', exit_ts=?, exit_reason=?
                           WHERE id=?""",
                    (ts_done, "duplicate_open_cleanup", tid),
                )

            for row in rows:
                row = dict(row)
                tid = int(row["id"])
                s_ix = int(row["slot"])
                if not (0 <= s_ix < config.SLOT_COUNT):
                    ts_done = time.time()
                    try:
                        db.trade_audit_note_external_close(
                            tid,
                            reason="invalid_slot_cleanup",
                            exit_ts=ts_done,
                            risk_extra={"path": "resume_invalid_slot"},
                        )
                    except Exception:
                        _log.exception("trade_audit invalid slot id=%s", tid)
                    db.execute(
                        """UPDATE trades SET status='CLOSED', exit_ts=?, exit_reason=? WHERE id=?""",
                        (ts_done, "invalid_slot_cleanup", tid),
                    )
                    continue
                if s_ix in seen_slot:
                    _close_dup_sql(tid)
                    _log.warning(
                        "resume dedupe: closed duplicate OPEN trade id=%s slot=%s (keeping id=%s)",
                        tid,
                        s_ix,
                        seen_slot[s_ix],
                    )
                    continue
                seen_slot[s_ix] = tid

                slot_o = self.mgr.state.slots[s_ix]
                t212_tkr = str(row["ticker"] or "").strip().upper()
                if not t212_tkr:
                    ts_done = time.time()
                    try:
                        db.trade_audit_note_external_close(
                            tid,
                            reason="missing_t212_ticker_restart",
                            exit_ts=ts_done,
                            risk_extra={"path": "resume_missing_ticker"},
                        )
                    except Exception:
                        _log.exception("trade_audit missing ticker id=%s", tid)
                    db.execute(
                        """UPDATE trades SET status='CLOSED', exit_ts=?, exit_reason=? WHERE id=?""",
                        (ts_done, "missing_t212_ticker_restart", tid),
                    )
                    continue

                qty_live = await t212_ai.broker_long_quantity(t212_tkr, retries=4)
                if qty_live <= 0:
                    ts_done = time.time()
                    try:
                        db.trade_audit_note_external_close(
                            tid,
                            reason="startup_flat_or_unfilled:zombie_sql_open",
                            exit_ts=ts_done,
                            risk_extra={"path": "resume_startup_flat"},
                        )
                    except Exception:
                        _log.exception("trade_audit startup flat id=%s", tid)
                    db.execute(
                        """UPDATE trades SET status='CLOSED', exit_ts=?, exit_reason=? WHERE id=?""",
                        (ts_done, "startup_flat_or_unfilled:zombie_sql_open", tid),
                    )
                    _log.warning(
                        "resume DROP trade id=%s — OPEN in DB but broker flat (%s)",
                        tid, t212_tkr,
                    )
                    continue

                await self._try_activate_monitored_trade(row, qty_live, resume_reason="resumed_after_restart")
                _log.info(
                    "RESUME slot=%d trade_id=%s t212=%s qty_live=%.4f",
                    s_ix,
                    tid,
                    t212_tkr,
                    qty_live,
                )

    async def _backfill_broker_pnl_loop(self) -> None:
        """Refresh CLOSED trade P&L from T212 order history (GBP realisedProfitLoss)."""
        await asyncio.sleep(25)
        while True:
            try:
                if not config.t212_credentials_ok():
                    await asyncio.sleep(60)
                    continue
                rows = db.fetchall(
                    """
                    SELECT id, ticker, entry_price, t212_close_order_id, pnl_gbp, exit_reason, status
                      FROM trades
                     WHERE status IN ('SELL_PENDING', 'CLOSED')
                       AND t212_close_order_id IS NOT NULL
                       AND TRIM(t212_close_order_id) != ''
                     ORDER BY exit_ts DESC
                     LIMIT 25
                    """,
                )
                for row in rows:
                    row_d = dict(row)
                    st = str(row_d.get("status") or "").upper()
                    reason = str(row_d.get("exit_reason") or "")
                    if st == "CLOSED" and any(
                        reason.startswith(p) or reason == p
                        for p in config.UNCONFIRMED_CLOSE_REASON_PREFIXES
                    ):
                        continue
                    # Skip CLOSED trades that already have a confirmed P&L — no need to re-poll
                    if st == "CLOSED" and row_d.get("pnl_gbp") is not None:
                        continue
                    oid = str(row_d.get("t212_close_order_id") or "").strip()
                    tkr = str(row_d.get("ticker") or "").strip()
                    if not oid or not tkr:
                        continue
                    try:
                        realised = await t212_ai.backfill_closed_trade_pnl_from_broker(
                            int(row_d["id"]),
                            ticker=tkr,
                            close_order_id=oid,
                            entry_price=float(row_d.get("entry_price") or 0.0),
                        )
                        if realised is not None:
                            if st == "SELL_PENDING":
                                db.execute(
                                    """UPDATE trades SET status='CLOSED'
                                       WHERE id=? AND status='SELL_PENDING'""",
                                    (int(row_d["id"]),),
                                )
                            old = row_d.get("pnl_gbp")
                            if old is None or abs(float(old) - float(realised)) > 0.02:
                                _log.info(
                                    "broker P&L backfill trade=%s ticker=%s old=%s new=%.2f",
                                    row_d["id"],
                                    tkr,
                                    old,
                                    realised,
                                )
                    except Exception:
                        _log.exception("broker P&L backfill failed trade=%s", row_d.get("id"))
                    await asyncio.sleep(11.0)
            except Exception:
                _log.exception("broker P&L backfill loop failed")
            await asyncio.sleep(180)

    async def _position_reconciler(self) -> None:
        """Poll broker vs slot + SQLite — same principle as Discord ``_position_reconciler``."""
        await asyncio.sleep(3)
        while True:
            had_fast = False
            try:
                if not config.trading_enabled():
                    await asyncio.sleep(config.POSITION_RECONCILE_SLOW_S)
                    continue
                if not config.t212_credentials_ok():
                    await asyncio.sleep(config.POSITION_RECONCILE_SLOW_S)
                    continue

                positions = await t212_ai.get_positions(bypass_cache=False)

                broker_by_tkr: dict[str, float] = {}
                broker_avgp: dict[str, float | None] = {}
                for pos in positions or []:
                    pt = str(pos.get("ticker") or "").strip().upper()
                    qt = float(pos.get("quantity") or 0.0)
                    if not pt:
                        continue
                    if qt > 0:
                        broker_by_tkr[pt] = qt
                        ap = None
                        try:
                            raw_ap = pos.get("averagePrice")
                            if raw_ap is not None:
                                ap = float(raw_ap)
                        except (TypeError, ValueError):
                            ap = None
                        broker_avgp[pt] = ap

                async with self._trade_lock:
                    tracked_tickers: set[str] = set()

                    if await self._try_adopt_pending_broker_fills(broker_by_tkr, broker_avgp):
                        had_fast = True

                    for sl in self.mgr.state.slots:
                        if sl.state != "SELL_PENDING" or not sl.ticker or sl.trade_id is None:
                            continue
                        tkr_sp = sl.ticker.strip().upper()
                        qty_sp = broker_by_tkr.get(tkr_sp, 0.0)
                        if qty_sp <= 1e-6:
                            await self.mgr.release_after_sell(sl)
                            try:
                                from .position_monitor import _try_confirm_close_from_broker

                                await _try_confirm_close_from_broker(int(sl.trade_id), tkr_sp)
                            except Exception:
                                _log.exception("reconcile confirm pending trade=%s", sl.trade_id)
                            had_fast = True

                    for sl in self.mgr.state.slots:
                        if sl.state != "ACTIVE" or not sl.ticker or sl.trade_id is None:
                            continue
                        tkr_sl = sl.ticker.strip().upper()
                        tracked_tickers.add(tkr_sl)

                        row_open = db.fetchone(
                            "SELECT id, status, open_ts FROM trades WHERE id=?",
                            (int(sl.trade_id),),
                        )
                        trade_st = (
                            str(row_open["status"] or "").upper() if row_open else "MISSING"
                        )
                        if trade_st != "OPEN":
                            qty_b_stale = broker_by_tkr.get(tkr_sl, 0.0)
                            if qty_b_stale <= 1e-6:
                                if trade_st == "SELL_PENDING" and sl.trade_id:
                                    try:
                                        from .position_monitor import (
                                            _try_confirm_close_from_broker,
                                        )

                                        await _try_confirm_close_from_broker(
                                            int(sl.trade_id), tkr_sl
                                        )
                                    except Exception:
                                        _log.exception(
                                            "reconcile confirm stale SELL_PENDING trade=%s",
                                            sl.trade_id,
                                        )
                                await self._release_stale_slot(
                                    sl,
                                    reason=f"state_drift:slot_{sl.state.lower()}_trade_{trade_st.lower()}",
                                )
                            else:
                                _log.warning(
                                    "AI RECONCILE slot=%s trade_id=%s status=%s but broker still long %.4f — awaiting fill",
                                    sl.index,
                                    sl.trade_id,
                                    trade_st,
                                    qty_b_stale,
                                )
                            had_fast = True
                            continue

                        qty_b = broker_by_tkr.get(tkr_sl, 0.0)
                        if qty_b <= 1e-6:
                            open_ts = float(dict(row_open).get("open_ts") or 0.0)
                            if (
                                open_ts > 0
                                and time.time() - open_ts < config.OPEN_RECONCILE_GRACE_SECONDS
                            ):
                                _log.debug(
                                    "AI RECONCILE skip flat slot=%s t212=%s — within open grace %.0fs",
                                    sl.index,
                                    tkr_sl,
                                    config.OPEN_RECONCILE_GRACE_SECONDS,
                                )
                                continue
                            row_full = db.fetchone(
                                "SELECT quantity FROM trades WHERE id=? AND status='OPEN'",
                                (int(sl.trade_id),),
                            )
                            db_qty = float(dict(row_full)["quantity"] or 0) if row_full else 0.0
                            if self._finalize_stale_orphan_trade(
                                int(sl.trade_id), tkr_sl, db_qty
                            ):
                                await self._stop_monitor_for_slot_ix(int(sl.index))
                                await self.mgr.release_after_sell(sl)
                                had_fast = True
                                continue
                            _log.warning(
                                "AI RECONCILE broker flat slot=%s t212=%s — releasing slot (await broker confirm)",
                                sl.index,
                                tkr_sl,
                            )
                            pending_tid = int(sl.trade_id)
                            db.execute(
                                """UPDATE trades SET status='SELL_PENDING', exit_ts=COALESCE(exit_ts, ?),
                                          exit_reason=COALESCE(exit_reason, 'reconcile_broker_flat')
                                   WHERE id=? AND status='OPEN'""",
                                (time.time(), pending_tid),
                            )
                            await self._stop_monitor_for_slot_ix(int(sl.index))
                            await self.mgr.release_after_sell(sl)
                            try:
                                from .position_monitor import _try_confirm_close_from_broker

                                await _try_confirm_close_from_broker(pending_tid, tkr_sl)
                            except Exception:
                                _log.exception("reconcile confirm after flat trade=%s", pending_tid)
                            had_fast = True
                            continue

                        row = db.fetchone(
                            "SELECT quantity FROM trades WHERE id=? AND status='OPEN'",
                            (int(sl.trade_id),),
                        )
                        if row:
                            db_q = float(row["quantity"] or 0)
                            if abs(db_q - qty_b) > 1e-4:
                                db.execute(
                                    "UPDATE trades SET quantity=? WHERE id=? AND status='OPEN'",
                                    (qty_b, int(sl.trade_id)),
                                )
                                _log.info(
                                    "AI RECONCILE qty sync trade=%s ticker=%s db=%.6f broker=%.6f",
                                    sl.trade_id,
                                    tkr_sl,
                                    db_q,
                                    qty_b,
                                )

                    sql_open = db.fetchall(
                        "SELECT * FROM trades WHERE status='OPEN' ORDER BY open_ts DESC",
                    )
                    for row in sql_open:
                        row_d = dict(row)
                        tid = int(row_d["id"])
                        s_ix = int(row_d["slot"])
                        if not (0 <= s_ix < config.SLOT_COUNT):
                            continue
                        t212_tkr = str(row_d["ticker"] or "").strip().upper()
                        if not t212_tkr:
                            continue
                        slot_o = self.mgr.state.slots[s_ix]
                        if slot_o.state == "ACTIVE" and slot_o.trade_id == tid:
                            continue
                        if slot_o.state == "ACTIVE":
                            continue
                        if slot_o.state != "OPEN":
                            continue
                        qty_b = broker_by_tkr.get(t212_tkr, 0.0)
                        if qty_b <= 1e-6:
                            continue
                        await self._stop_monitor_for_slot_ix(s_ix)
                        await self._try_activate_monitored_trade(
                            row_d,
                            qty_b,
                            resume_reason="reconcile_orphan_sql_open",
                        )
                        had_fast = True
                        tracked_tickers.add(t212_tkr)
                        _log.warning(
                            "AI RECONCILE healed orphan OPEN trade id=%s slot=%s ticker=%s qty=%.6f",
                            tid,
                            s_ix,
                            t212_tkr,
                            qty_b,
                        )

                    orphan_candidates = [
                        t for t in broker_by_tkr if t not in tracked_tickers
                    ]
                    if orphan_candidates and config.reconcile_orphan_positions():
                        open_n = sum(1 for sl in self.mgr.state.slots if sl.state == "OPEN")
                        need = len(orphan_candidates)
                        if open_n < need:
                            for sl in self.mgr.state.slots:
                                if sl.state == "COOLING" and open_n < need:
                                    await self._stop_monitor_for_slot_ix(int(sl.index))
                                    await self.mgr.force_reset_slot(sl)
                                    open_n += 1
                                    had_fast = True

                    for b_tkr, qty in broker_by_tkr.items():
                        if b_tkr in tracked_tickers:
                            continue
                        captured = await self._capture_orphan_broker_position(
                            t212_ticker=b_tkr,
                            qty_live=qty,
                            avg_price=broker_avgp.get(b_tkr),
                        )
                        if captured:
                            tracked_tickers.add(b_tkr)
                            had_fast = True
                        else:
                            _log.warning(
                                "AI RECONCILE orphaned broker position ticker=%s qty=%.4f avg_px=%s — "
                                "not tracked by sandbox (manual or stale state)",
                                b_tkr,
                                qty,
                                broker_avgp.get(b_tkr),
                            )

                phase = config.market_phase()
                market_active = phase in ("regular", "extended")
                ver = t212_ai.positions_version()
                if market_active or t212_ai.has_pending_entries() or had_fast:
                    sleep_s = config.POSITION_RECONCILE_FAST_S
                else:
                    sleep_s = config.POSITION_RECONCILE_SLOW_S
                await t212_ai.wait_positions_update(since_version=ver, timeout=sleep_s)

            except Exception:
                _log.exception("AI position reconciler iteration failed")
                await asyncio.sleep(config.POSITION_RECONCILE_FAST_S)

    async def _handle_news_tester_message(self, msg: dict[str, Any]) -> None:
        """Discord #news-tester: parse headline post and run the main GPT grader loop."""
        if not config.trading_enabled() or not config.news_tester_enabled():
            return

        ch_raw = str(msg.get("channel_id") or "").strip()
        ch_id = int(ch_raw) if ch_raw.isdigit() else None
        tester_ids = config.news_tester_channel_ids()
        if ch_raw == "news_tester" or ch_raw.lower() == "test":
            pass
        elif tester_ids:
            if ch_id is None or ch_id not in tester_ids:
                return
        elif ch_id is not None:
            scanner_ids = config.news_scanner_channel_ids()
            if scanner_ids and ch_id in scanner_ids:
                return

        is_edit = msg.get("event") == "message_edit"
        if is_edit:
            content = (msg.get("content_after") or msg.get("content") or "").strip()
        else:
            content = (msg.get("content") or "").strip()
        if not content:
            return

        parsed = news_scanner_parser.parse_news_scanner_post(content)
        if not parsed:
            _log.info("news-tester parse fail (ignored): %s", content[:120])
            return

        ticker = (parsed.get("ticker") or "").strip().upper()
        if not ticker or ticker == "?":
            return
        if t212_ai.resolve_ticker(ticker) is None:
            try:
                await t212_ai.refresh_ticker_map(force=False)
            except Exception:
                _log.debug("news-tester ticker map refresh failed for %s", ticker)
            if t212_ai.resolve_ticker(ticker) is None:
                _log.info("news-tester ignored — %s not on T212", ticker)
                return

        alert: dict[str, Any] = {
            "type": "SCANNER",
            "ticker": ticker,
            "price": parsed.get("price"),
            "market_cap": parsed.get("market_cap"),
            "news_headline": parsed.get("news_headline"),
            "rank": 1,
            "rv": 50.0,
            "label": "MOMENTUM",
            "source": "news_tester",
            "raw": content,
        }
        mid = (msg.get("message_id") or "").strip()
        if mid:
            alert["discord_message_id"] = mid
        if is_edit:
            alert["discord_message_edit"] = True
        alert["discord_ts"] = msg.get("timestamp")

        await self._run_scanner_grader_path(msg, alert, content, is_edit=is_edit)

    async def _run_scanner_grader_path(
        self,
        msg: dict[str, Any],
        alert: dict[str, Any],
        content: str,
        *,
        is_edit: bool,
    ) -> None:
        ticker = (alert.get("ticker") or "").upper() or None
        atype = alert.get("type", "UNKNOWN")

        self._scan_count += 1
        self._last_event_ts = time.time()

        raw_for_db = json.dumps(msg, ensure_ascii=False) if is_edit else content
        db_type = "NEWS_TESTER" if alert.get("source") == "news_tester" else (
            "SCANNER_EDIT" if is_edit else atype
        )
        alert_id = db.log_alert(ticker, db_type, raw_for_db, alert)
        recent_entry = {"ts": time.time(), "alert_id": alert_id, **alert, "event": msg.get("event")}
        self._scanner_recent.append(recent_entry)
        if len(self._scanner_recent) > self._scanner_recent_max:
            self._scanner_recent.pop(0)

        context: dict[str, Any] = {}
        if ticker:
            context = ticker_context.build(ticker, {**alert, "_alert_id": alert_id})
        recent_entry["context"] = context

        if atype != "SCANNER":
            return

        if ticker:
            if t212_ai.instrument_map_ready() and t212_ai.resolve_ticker(ticker) is None:
                # Not on T212 — still grade and notify Discord; T212 execution will be
                # skipped inside _try_open_trade (the Discord bot can trade any ticker).
                _log.debug("ticker %s not on T212 — grading for Discord signal only", ticker)

            bl = db.t212_blacklist_get(ticker)
            if bl:
                tag = ""
                try:
                    tag = str(bl["reason"]) if bl else ""
                except Exception:
                    pass
                # Blacklisted on T212 — still grade and notify Discord; _try_open_trade
                # will skip execution but the Discord signal fires normally.
                _log.debug(
                    "ticker %s on T212 blacklist (%s) — grading for Discord signal only",
                    ticker, tag,
                )

        news_class: str | None = None
        if alert.get("news_headline"):
            news_class = news_classify.classify_headline(alert["news_headline"])
            db.set_alert_news_class(alert_id, news_class)
            recent_entry["news_class"] = news_class
            if news_class == "NEGATIVE":
                try:
                    from .grader import state as ticker_state

                    ticker_state.update(
                        ticker,
                        {"state": "DISQUALIFIED", "disqualify_reason": "negative_news"},
                    )
                except Exception:
                    _log.exception("negative_news ticker_state update failed for %s", ticker)
                recent_entry["grader_state"] = "DISQUALIFIED"
                recent_entry["active_label"] = "FILTERED"
                recent_entry["disqualify_reason"] = "negative_news"
                return

        paused, why = self.mgr.entries_paused()
        if paused:
            recent_entry["active_label"] = "FILTERED"
            recent_entry["disqualify_reason"] = f"paused:{why}"
            return

        if config.candle_model_enabled() and alert.get("source") != "news_tester":
            await self._run_candle_alert_path(
                ticker=ticker or "?",
                alert=alert,
                alert_id=alert_id,
                recent_entry=recent_entry,
            )
            return

        decision = await grader_processor.process_scanner_alert(
            ticker=ticker or "?",
            alert=alert,
            alert_id=alert_id,
            recent_entry=recent_entry,
        )
        if not decision:
            return

        self._score_count += 1
        _normalize_scorer_decision(decision)

        dec = decision.get("decision")
        if dec == "TRADE":
            asyncio.create_task(
                discord_notifier.post_trade_signal(ticker or "", alert, decision),
                name=f"discord-signal-{ticker}",
            )
            await self._try_open_trade(
                ticker,
                alert,
                decision,
                alert_id,
                fail_if_no_slot=True,
            )
            return

        if dec == "WATCH":
            try:
                db.watch_episode_ensure_open(
                    ticker or "?",
                    alert_id=alert_id,
                    added_ts=time.time(),
                    event={
                        "kind": "grader_monitor",
                        "ts": time.time(),
                        "alert_id": alert_id,
                        "decision": dec,
                        "grade": decision.get("grade"),
                        "reason": decision.get("reason"),
                    },
                )
            except Exception:
                _log.exception("watch_episode_ensure_open failed for %s", ticker)

    def _spawn_candle_task(self, setup_id: int) -> None:
        sid = int(setup_id)
        if sid in self._candle_tasks:
            return

        async def _runner() -> None:
            try:
                await candle_monitor.run_setup(sid, self.mgr, trade_lock=self._trade_lock)
            finally:
                self._candle_tasks.pop(sid, None)

        self._candle_tasks[sid] = asyncio.create_task(_runner(), name=f"candle-setup-{sid}")

    def _resume_candle_setups(self) -> None:
        try:
            rows = db.candle_setup_list_active()
        except Exception:
            _log.exception("candle setup resume list failed")
            return
        for row in rows:
            self._spawn_candle_task(int(row["id"]))
        if rows:
            _log.info("resumed %d active candle setup(s)", len(rows))

    async def _run_candle_alert_path(
        self,
        *,
        ticker: str,
        alert: dict[str, Any],
        alert_id: int,
        recent_entry: dict[str, Any],
    ) -> None:
        import json as _json

        from . import candle_model as _cm

        tk = (ticker or "").strip().upper()
        if not tk or tk == "?":
            return

        alert_price = float(alert.get("price") or 0)
        if alert_price <= 0:
            recent_entry["active_label"] = "SKIP"
            recent_entry["defer_reason"] = "no_alert_price"
            _log.info("candle skip %s — no alert price", tk)
            return

        if db.candle_setup_active_for_ticker(tk):
            recent_entry["active_label"] = "WATCHING"
            recent_entry["defer_reason"] = "candle_setup_active"
            return

        for s in self.mgr.state.slots:
            if s.state in ("ACTIVE", "SELL_PENDING") and s.ticker:
                disp = t212_ai.display_raw_for(s.ticker) or s.ticker
                if disp.upper().split("_")[0] == tk.split("_")[0]:
                    recent_entry["defer_reason"] = "slot_active"
                    return

        entry_result = await entry_rules.evaluate_entry(
            tk,
            alert_id,
            alert,
            news_class=recent_entry.get("news_class"),
        )
        entry_rules.log_decision(tk, alert_id, entry_result)
        recent_entry["entry_decision"] = entry_result.decision
        recent_entry["matched_setup"] = entry_result.matched_setup
        recent_entry["entry_reject_reason"] = entry_result.reject_reason
        recent_entry["size_grade"] = entry_result.size_grade
        recent_entry["structure_grade"] = entry_result.structure_grade
        recent_entry["tape_confirmed"] = entry_result.tape_confirmed
        recent_entry["entry_notes"] = entry_result.notes

        if entry_result.decision == "SKIP":
            recent_entry["active_label"] = "SKIP"
            recent_entry["decision"] = "SKIP"
            recent_entry["defer_reason"] = entry_result.reject_reason or "entry_rules_skip"
            try:
                db.record_candle_decision_episode(tk, alert_id, entry_result.to_dict())
            except Exception:
                _log.exception("candle history skip failed %s alert=%s", tk, alert_id)
            _log.info(
                "candle skip %s — %s (%s)",
                tk,
                entry_result.reject_reason,
                entry_result.notes,
            )
            return

        if entry_result.decision == "WATCH_ONLY":
            recent_entry["active_label"] = "WATCHING"
            recent_entry["decision"] = "WATCH_ONLY"
            recent_entry["defer_reason"] = "entry_rules_watch"
            try:
                db.record_candle_decision_episode(tk, alert_id, entry_result.to_dict())
            except Exception:
                _log.exception("candle history watch failed %s alert=%s", tk, alert_id)
            _log.info(
                "candle watch %s — size=%s structure=%s tape=%s",
                tk,
                entry_result.size_grade,
                entry_result.structure_grade,
                entry_result.tape_confirmed,
            )
            return

        exec_block: str | None = None
        if t212_ai.instrument_map_ready() and t212_ai.resolve_ticker(tk) is None:
            exec_block = "not_on_t212"
        else:
            bl = db.t212_blacklist_get(tk)
            if bl:
                exec_block = f"blacklist:{bl.get('reason')}"
        if exec_block:
            recent_entry["active_label"] = "FILTERED"
            recent_entry["decision"] = "TRADE_BLOCKED"
            recent_entry["defer_reason"] = exec_block
            try:
                db.record_candle_decision_episode(
                    tk,
                    alert_id,
                    entry_result.to_dict(),
                    exec_block_reason=exec_block,
                )
            except Exception:
                _log.exception("candle history exec_block failed %s alert=%s", tk, alert_id)
            _log.info(
                "candle TRADE_NOW %s — graded but exec blocked (%s)",
                tk,
                exec_block,
            )
            return

        try:
            db.record_candle_decision_episode(tk, alert_id, entry_result.to_dict())
        except Exception:
            _log.exception("candle history trade failed %s alert=%s", tk, alert_id)

        trade = _cm.CandleTradeState.waiting(alert_price, gap_pct=config.candle_entry_gap_pct())
        ysym = price_data.yahoo_symbol(tk)
        levels_payload = trade.levels.to_dict()
        levels_payload["entry_meta"] = entry_result.to_dict()
        setup_id = db.candle_setup_create(
            alert_id=alert_id,
            ticker=tk,
            yahoo_symbol=ysym,
            alert_price=alert_price,
            alert_ts=float(recent_entry.get("ts") or time.time()),
            levels_json=_json.dumps(levels_payload),
        )
        recent_entry["candle_setup_id"] = setup_id
        recent_entry["decision"] = "TRADE"
        if config.candle_entry_from_alert():
            recent_entry["active_label"] = "TRADE"
            recent_entry["grader_state"] = "TRADE"
            _log.info(
                "candle setup #%s %s alert entry A=%.4f stake=£%.0f (exits on 1m close)",
                setup_id,
                tk,
                alert_price,
                config.candle_stake_gbp(),
            )
        else:
            recent_entry["active_label"] = "WAITING ENTRY"
            recent_entry["entry_trigger"] = trade.levels.entry_trigger
            recent_entry["decision"] = "CANDLE_WAIT"
            _log.info(
                "candle setup #%s %s A=%.4f trigger=%.4f (+%.1f%%)",
                setup_id,
                tk,
                alert_price,
                trade.levels.entry_trigger,
                config.candle_entry_gap_pct(),
            )
        self._spawn_candle_task(setup_id)

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        if not config.trading_enabled():
            return
        is_edit = msg.get("event") == "message_edit"
        if is_edit:
            content = (msg.get("content_after") or msg.get("content") or "").strip()
        else:
            content = (msg.get("content") or "").strip()
        if not content:
            return

        alert = alert_parser.parse(content)
        if alert.get("type") in ("FIRE", "WHALE"):
            return
        mid = (msg.get("message_id") or "").strip()
        if mid:
            alert["discord_message_id"] = mid
        if is_edit:
            alert["discord_message_edit"] = True
        alert["discord_ts"] = msg.get("timestamp")
        ticker = (alert.get("ticker") or "").upper() or None

        await self._run_scanner_grader_path(msg, alert, content, is_edit=is_edit)

    def _record_slots_full_rejection(
        self,
        ticker: str,
        alert: dict[str, Any],
        decision: dict[str, Any],
        alert_id: int,
    ) -> None:
        reason = "slots_full"
        entry = float(alert.get("price") or decision.get("entry") or 0.0)
        t212_code = t212_ai.resolve_ticker(ticker) or ticker.upper()
        rid = db.insert(
            """INSERT INTO trades(slot, ticker, score_id, alert_id, entry_price, tp, stop,
                  capital_gbp, quantity, open_ts, status, t212_open_order_id, t212_error,
                  exit_reason)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                0,
                t212_code,
                None,
                alert_id,
                entry,
                decision.get("tp"),
                round(entry * (1.0 - config.MAX_STOP_LOSS_PCT / 100.0), 6) if entry > 0 else None,
                0.0,
                0.0,
                time.time(),
                "REJECTED",
                "",
                "Unable due to Slots Full",
                reason,
            ),
        )
        try:
            db.trade_audit_failed(
                trade_id=int(rid),
                alert_id=alert_id,
                ticker_t212=t212_code,
                added_ts=time.time(),
                audit={
                    "reason": "Unable due to Slots Full",
                    "scorer_decision": decision,
                    "alert": alert,
                },
                final_reason="Unable due to Slots Full",
            )
        except Exception:
            _log.exception("slots_full audit failed ticker=%s", ticker)
        _log.info("TRADE rejected — slots full ticker=%s", ticker)

    async def _try_open_trade(
        self,
        ticker: str | None,
        alert: dict[str, Any],
        decision: dict[str, Any],
        alert_id: int,
        *,
        fail_if_no_slot: bool = False,
    ) -> None:
        if not ticker:
            return
        async with self._trade_lock:
            slot = await self.mgr.find_open_slot()
            if not slot:
                self._record_slots_full_rejection(ticker, alert, decision, alert_id)
                return

            entry = float(alert.get("price") or decision.get("entry") or 0.0)
            stop_raw = float(decision.get("stop") or 0.0)
            if entry <= 0:
                _log.info(
                    "rejecting trade %s — bad entry level entry=%s",
                    ticker, entry,
                )
                return
            tp_plan = config.profit_target_price(entry, decision)

            # ── HARD MAX STOP CAP ────────────────────────────────────────
            min_stop = round(entry * (1.0 - config.MAX_STOP_LOSS_PCT / 100.0), 6)
            if stop_raw <= 0 or stop_raw >= entry:
                stop = min_stop
                _log.info(
                    "stop %s missing/invalid — defaulting to %.0f%% floor %.4f",
                    ticker, config.MAX_STOP_LOSS_PCT, stop,
                )
            elif stop_raw < min_stop:
                _log.info(
                    "stop %s clamped %.4f → %.4f (%.0f%% floor)",
                    ticker, stop_raw, min_stop, config.MAX_STOP_LOSS_PCT,
                )
                stop = min_stop
            else:
                stop = stop_raw

            max_entry_raw = decision.get("max_entry")
            try:
                max_entry = float(max_entry_raw) if max_entry_raw is not None else 0.0
            except (TypeError, ValueError):
                max_entry = 0.0
            entry_cap = config.entry_limit_cap_price(entry)
            if max_entry <= entry:
                max_entry = entry_cap
            else:
                max_entry = min(max_entry, entry_cap)

            phase = config.market_phase()

            t212_code = t212_ai.resolve_ticker(ticker)
            if not t212_code:
                try:
                    await t212_ai.refresh_ticker_map(force=True)
                except Exception:
                    pass
                t212_code = t212_ai.resolve_ticker(ticker)

            def _reject_row(err_blob: str, short: str, *, attempted_qty: float = 0.0) -> int:
                cap_gb = (
                    config.usd_notionals_to_gbp(float(attempted_qty) * float(entry))
                    if attempted_qty > 0 and entry > 0
                    else 0.0
                )
                return db.insert(
                    """INSERT INTO trades(slot, ticker, score_id, alert_id, entry_price, tp, stop,
                          capital_gbp, quantity, open_ts, status, t212_open_order_id, t212_error,
                          exit_reason)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        slot.index,
                        t212_code or ticker.upper(),
                        None,
                        alert_id,
                        entry,
                        tp_plan,
                        stop,
                        cap_gb,
                        0.0,
                        time.time(),
                        "REJECTED",
                        "",
                        err_blob,
                        short[:500] if short else "t212_reject",
                    ),
                )

            def _record_failed(
                rid: int,
                brief: str,
                *,
                kind: str,
                http_status: int = 0,
                body: Any = None,
                qty: float = 0.0,
            ) -> None:
                br: dict[str, Any] = {
                    "kind": kind,
                    "brief": (brief or "")[:500],
                    "http_status": int(http_status),
                }
                if body is not None:
                    try:
                        br["detail_json"] = json.dumps(body, default=str)[:8000]
                    except Exception:
                        br["detail_json"] = str(body)[:8000]
                try:
                    aud = _failed_trade_audit_blob(
                        raw_ticker=ticker,
                        t212_code=t212_code,
                        alert=alert,
                        decision=decision,
                        alert_id=alert_id if alert_id else None,
                        entry=entry,
                        tp_plan=tp_plan,
                        stop=stop,
                        max_entry=max_entry,
                        quantity=float(qty),
                        phase=phase,
                        broker_rejection=br,
                    )
                    db.trade_audit_failed(
                        trade_id=int(rid),
                        alert_id=alert_id if alert_id else None,
                        ticker_t212=t212_code or ticker.upper(),
                        added_ts=time.time(),
                        audit=aud,
                        final_reason=brief,
                    )
                except Exception:
                    _log.exception("trade_audit_failed rid=%s ticker=%s", rid, ticker)

            if not t212_code:
                blob = json.dumps(
                    {"http_status": 0, "body": {"detail": "ticker not in T212 instrument map"}}
                )
                rid = _reject_row(blob, "ticker_not_on_t212")
                _record_failed(
                    rid,
                    "ticker_not_on_t212",
                    kind="not_on_t212",
                    http_status=0,
                    body={"detail": "ticker not in T212 instrument map"},
                    qty=0.0,
                )
                try:
                    db.t212_blacklist_add(
                        ticker,
                        reason="NOT_ON_T212",
                        detail="ticker_not_on_t212",
                        t212_instrument=None,
                    )
                except Exception:
                    _log.exception("t212_blacklist_add failed for %s", ticker)
                _log.warning(
                    "T212 ticker map has no code for %s — recorded REJECTED row=%s",
                    ticker, rid,
                )
                return

            bl = db.t212_blacklist_get(ticker)
            if bl:
                br = str(bl["reason"] or "").upper()
                det = str(bl["detail"] or "").lower()
                if (
                    "CLOSE_ONLY" in br
                    or "close_only" in det
                    or "close only" in det
                    or "close-only" in det
                ):
                    blob = json.dumps(
                        {
                            "http_status": 0,
                            "body": {"detail": "instrument in close-only mode (blacklist)"},
                        }
                    )
                    rid = _reject_row(blob, "close_only_mode", attempted_qty=0.0)
                    _record_failed(
                        rid,
                        "close_only_mode",
                        kind="close_only_mode",
                        http_status=0,
                        body={"detail": "instrument in close-only mode (blacklist)"},
                        qty=0.0,
                    )
                    _log.warning(
                        "TRADE blocked — close-only blacklist %s (row=%s)",
                        ticker,
                        rid,
                    )
                    return

            precision = t212_ai.quantity_precision(t212_code)
            # Shared pool: actual capital deployed in other active slots flows
            # into this pot's budget. If pot 0 filled £9,500 (capped by T212),
            # pot 1 gets £14,000 − £9,500 = £4,500 instead of just £4,000.
            active_deployed_others = sum(
                s.capital_gbp
                for s in self.mgr.state.slots
                if s.state == "ACTIVE" and s.index != slot.index
            )
            slot_gbp = config.slot_capital_gbp_for_slot(
                slot.index, active_deployed_gbp=active_deployed_others
            )
            capital_usd = slot_gbp * config.GBP_USD_RATE
            base_qty = t212_ai.snap_quantity(capital_usd / entry, precision)
            min_q = t212_ai.minimum_buy_quantity(t212_code)
            if base_qty < min_q:
                base_qty = min_q
            quantity = await t212_ai.cap_order_buy_quantity(t212_code, base_qty)
            if quantity <= 0:
                _log.info(
                    "rejecting OPEN %s — broker max-open headroom exhausted for new buys",
                    t212_code,
                )
                return

            if phase == "closed":
                _log.info("market closed — skip TRADE %s (no queue)", ticker)
                rid = db.insert(
                    """INSERT INTO trades(slot, ticker, alert_id, entry_price, open_ts, status, exit_reason, t212_error)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        0,
                        t212_code or ticker.upper(),
                        alert_id,
                        entry,
                        time.time(),
                        "REJECTED",
                        "market_closed",
                        "Market closed — TRADE not sent",
                    ),
                )
                try:
                    db.trade_audit_failed(
                        trade_id=int(rid),
                        alert_id=alert_id,
                        ticker_t212=t212_code or ticker.upper(),
                        added_ts=time.time(),
                        audit={"reason": "Market closed", "scorer_decision": decision},
                        final_reason="Market closed — TRADE not sent",
                    )
                except Exception:
                    pass
                return

            try:
                _log.info("entry %s — market buy (all sessions)", t212_code)
                order = await t212_ai.place_market(t212_code, quantity)
            except t212_ai.T212AIError as exc:
                blob = _t212_error_blob(exc.body, exc.status)
                brief = _t212_detail_short(exc.body, exc.status)
                rid = _reject_row(blob, brief, attempted_qty=quantity)
                is_co = t212_ai.is_close_only_error(exc.body)
                if is_co:
                    try:
                        db.t212_blacklist_add(
                            ticker,
                            reason="CLOSE_ONLY",
                            detail=brief[:500] if brief else None,
                            t212_instrument=t212_code or None,
                        )
                        _log.warning(
                            "T212 rejected OPEN %s — instrument untradeable, "
                            "blacklisted for rest of day (trade row id=%s)",
                            ticker, rid,
                        )
                    except Exception:
                        _log.exception("t212_blacklist_add CLOSE_ONLY failed for %s", ticker)
                _record_failed(
                    rid,
                    brief,
                    kind="close_only_mode" if is_co else "order_reject",
                    http_status=exc.status,
                    body=exc.body,
                    qty=quantity,
                )
                if not is_co:
                    _log.warning(
                        "T212 rejected OPEN %s qty=%s phase=%s short=%s (trade row id=%s)",
                        ticker, quantity, phase, brief, rid,
                    )
                return

            if order.get("stub"):
                _log.info(
                    "AI order suppressed (trading disabled / no creds) — no trade row ticker=%s",
                    ticker,
                )
                return

            oid = order.get("id")
            if oid in (None, "", 0, "0"):
                blob = _t212_error_blob(order, 200)
                brief = _t212_detail_short(order, 200)
                rid = _reject_row(blob, brief or "missing_order_id", attempted_qty=quantity)
                _record_failed(
                    rid,
                    brief or "missing_order_id",
                    kind="bad_order_response",
                    http_status=200,
                    body=order,
                    qty=quantity,
                )
                _log.warning("T212 missing order id for %s (row=%s)", ticker, rid)
                return

            request_qty_live = float(order.get("quantity") or quantity)

            fq, favg = await entry_fill.wait_market_fill(
                t212_code,
                quantity,
                timeout_sec=config.FILL_WAIT_TIMEOUT_SECONDS,
            )
            if not fq or fq <= 0:
                blob = json.dumps({"detail": "market_entry_positions_timeout"})
                rid = _reject_row(blob, "entry_unfilled_market_timeout", attempted_qty=quantity)
                _record_failed(
                    rid,
                    "entry_unfilled_market_timeout",
                    kind="entry_timeout",
                    body={"detail": "market_entry_positions_timeout"},
                    qty=quantity,
                )
                _log.warning("market entry not confirmed positions %s qty_req=%s", t212_code, quantity)
                return
            filled_qty, fill_avg = fq, favg

            filled_prec = t212_ai.snap_quantity(float(filled_qty), precision)

            fill_avg_bf = fill_avg if (fill_avg and fill_avg > 0 and fill_avg == fill_avg) else None
            broker_ap = await t212_ai.position_average_entry_usd(t212_code, bypass_cache=True)
            if broker_ap is not None:
                eff_entry = round(float(broker_ap), 6)
            elif fill_avg_bf is not None:
                eff_entry = round(float(fill_avg_bf), 6)
            else:
                eff_entry = round(float(entry), 6)
            deployed_capital_gbp = config.usd_notionals_to_gbp(float(filled_prec) * float(eff_entry))
            tp = config.profit_target_price(eff_entry, decision)
            scorer_tp = decision.get("tp")
            tp_pct_eff = config.resolve_take_profit_pct(decision)

            trade_id = db.insert(
                """INSERT INTO trades(slot, ticker, score_id, alert_id, entry_price, tp, stop, capital_gbp,
                                      quantity, open_ts, status, t212_open_order_id, peak_price)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    slot.index,
                    t212_code,
                    None,
                    alert_id,
                    eff_entry,
                    tp,
                    stop,
                    deployed_capital_gbp,
                    filled_prec,
                    time.time(),
                    "OPEN",
                    str(order.get("id") or ""),
                    eff_entry,
                ),
            )
            score_chain = db.scores_for_alert(int(alert_id)) if alert_id else []
            ar = (
                db.fetchone(
                    "SELECT id, ts, type, raw, parsed_json, news_class FROM alerts WHERE id=?",
                    (int(alert_id),),
                )
                if alert_id
                else None
            )
            alert_row_summary: dict[str, Any] | None = None
            if ar:
                pj = None
                if ar["parsed_json"]:
                    try:
                        pj = json.loads(ar["parsed_json"])
                    except Exception:
                        pj = None
                alert_row_summary = {
                    "id": int(ar["id"]),
                    "ts": float(ar["ts"]),
                    "type": ar["type"],
                    "news_class": ar["news_class"],
                    "parsed": pj,
                    "raw_excerpt": (str(ar["raw"] or "")[:800]),
                }
            open_audit_ts = time.time()
            audit_blob = {
                "opened_ts": open_audit_ts,
                "market_phase": phase,
                "raw_scanner_ticker": ticker,
                "t212_instrument": t212_code,
                "scorer_decision": decision,
                "alert_at_trade": alert,
                "alert_row": alert_row_summary,
                "scores_for_alert": score_chain,
                "entry": {
                    "planned_entry": entry,
                    "effective_entry": eff_entry,
                    "tp": tp,
                    "scorer_tp": scorer_tp,
                    "take_profit_pct": tp_pct_eff,
                    "take_profit_pct_cap": config.AI_TAKE_PROFIT_PCT,
                    "take_profit_pct_floor": config.AI_TAKE_PROFIT_PCT_MIN,
                    "stop": stop,
                    "max_entry_limit": max_entry,
                    "quantity_requested": quantity,
                    "quantity_filled": float(filled_prec),
                    "fill_avg_broker": fill_avg_bf,
                    "t212_open_order_id": str(order.get("id") or ""),
                    "entry_order_kind": "market",
                },
            }
            try:
                db.trade_audit_open(
                    trade_id=int(trade_id),
                    alert_id=int(alert_id) if alert_id else None,
                    ticker_t212=t212_code,
                    added_ts=open_audit_ts,
                    audit=audit_blob,
                )
            except Exception:
                _log.exception("trade_audit_open failed trade_id=%s", trade_id)
            await self.mgr.assign(
                slot,
                ticker=t212_code,
                trade_id=trade_id,
                entry=eff_entry,
                tp=tp,
                stop=stop,
                capital_gbp=deployed_capital_gbp,
            )
            _log.info(
                "OPEN slot=%d raw=%s t212=%s entry_eff=%.4f tp=%.4f stop=%.4f qty_filled=%s",
                slot.index, ticker, t212_code, eff_entry, tp, stop, filled_prec,
            )

            setup = {
                "ticker": t212_code,
                "raw_ticker": ticker,
                "entry": eff_entry,
                "tp": tp,
                "stop": stop,
                "take_profit_pct": tp_pct_eff,
                "capital_gbp": deployed_capital_gbp,
                "entry_pattern": decision.get("entry_pattern"),
                "reason": decision.get("reason"),
                "risk_flags": decision.get("risk_flags"),
                "alert": alert,
            }
            task = asyncio.create_task(
                position_monitor.run_slot(slot, self.mgr, setup),
                name=f"ai-slot-{slot.index}-{t212_code}",
            )
            self._monitor_tasks[slot.index] = task
