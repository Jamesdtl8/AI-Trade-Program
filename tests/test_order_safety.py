"""Offline tests: orders are never sent twice, an exit is never given up, late fills are linked. No broker calls.
    .venv-aitp/bin/python tests/test_order_safety.py
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, os.environ.get("AITP_ROOT", str(ROOT)))
os.environ["T212_ENV_AI"] = "demo"
from ai_sandbox import candle_model as cm, candle_monitor as mon, t212_ai  # noqa: E402

real_sleep = asyncio.sleep


async def no_wait(_s=0, *a):
    await real_sleep(0)


class Requests(unittest.IsolatedAsyncioTestCase):
    async def send(self, method, results):
        calls = []

        def fake(m, url, body):
            calls.append(m)
            r = results[min(len(calls), len(results)) - 1]
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(t212_ai, "_do_request", fake), mock.patch.object(t212_ai.asyncio, "sleep", no_wait), \
                mock.patch.object(t212_ai, "_throttle", no_wait):
            try:
                out = await t212_ai.request(method, "/equity/orders/market", {})
            except t212_ai.T212AIError as exc:
                out = exc
        return out, len(calls)

    async def test_order_is_sent_once(self):
        for bad in (TimeoutError("30s"), (408, "x"), (504, "x")):
            out, n = await self.send("POST", [bad, (200, {"id": 1})])
            self.assertEqual(n, 1, bad)
            self.assertTrue(out.order_uncertain)

    async def test_clear_answers_are_as_before(self):
        out, n = await self.send("POST", [(429, ""), (200, {"id": 1})])  # refused, so safe to send again
        self.assertEqual((out, n), ({"id": 1}, 2))
        out, n = await self.send("POST", [(400, {"detail": "no"})])
        self.assertFalse(out.order_uncertain)
        out, n = await self.send("GET", [TimeoutError(), (200, [])])
        self.assertEqual((out, n), ([], 2))


class Exits(unittest.IsolatedAsyncioTestCase):
    async def test_failed_sell_is_tried_again_before_closing(self):
        slot = NS(trade_id=7, state="ACTIVE", ticker="ABC_US_EQ", index=0)
        mgr = NS(state=NS(slots=[slot]))
        tries, saved = [], []

        async def sell(*a, **k):
            tries.append(1)
            self.assertEqual(saved, [])  # never saved as closed before it is sold
            if len(tries) == 2:
                raise RuntimeError("broker down")
            return len(tries) >= 3

        trade = cm.CandleTradeState(state=cm.STATE_UNPROTECTED, levels=cm.levels_after_entry(1.0, 1.0, gap_pct=1))
        step = cm.CandleStepResult(state=cm.STATE_CLOSED, levels=trade.levels, action="exit", outcome="stop", exit_close=0.9)
        with mock.patch.object(mon, "_send_market_sell", sell), mock.patch.object(mon.asyncio, "sleep", no_wait), \
                mock.patch.object(mon.db, "candle_setup_update", lambda i, **k: saved.append(k)):
            await asyncio.wait_for(mon._apply_exit(setup_id=1, mgr=mgr, trade=trade, step=step, ticker="ABC",
                                                   trade_id=7, exit_px=0.9), 5)
        self.assertEqual((len(tries), len(saved), trade.state), (3, 1, cm.STATE_CLOSED))


class Adoption(unittest.IsolatedAsyncioTestCase):
    async def test_adopts_while_the_reconciler_holds_the_lock(self):
        setup = {"id": 1, "trade_id": None}
        trades = []
        slot = NS(trade_id=None, state="OPEN", ticker=None, index=2)

        async def assign(s, **k):
            s.trade_id, s.state = k["trade_id"], "ACTIVE"

        async def find():
            return slot

        async def price(*a, **k):
            return 2.0

        def insert(sql, args):
            trades.append(args)
            return 55

        lock = asyncio.Lock()
        kw = dict(setup_id=1, ticker="ABC", alert_price=2.0, alert_id=None, qty_hint=10.0, entry_hint=2.0,
                  mgr=NS(find_open_slot=find, assign=assign))
        with mock.patch.multiple(mon.db, candle_setup_get=lambda i: dict(setup), insert=insert,
                                 candle_setup_update=lambda i, **k: setup.update(k),
                                 fetchone=lambda *a: {"id": 55, "slot": 2, "entry_price": 2.0}), \
                mock.patch.object(t212_ai, "position_average_entry_usd", price), \
                mock.patch.object(t212_ai, "resolve_ticker", lambda t: "ABC_US_EQ"), \
                mock.patch.object(mon, "_start_slot_monitor", lambda *a, **k: None):
            async with lock:
                got = await asyncio.wait_for(mon.adopt_broker_fill_for_setup(trade_lock=None, **kw), 5)
            self.assertEqual(got, (55, 2, 2.0))
            # the setup's own task arrives second: it gets the same trade, not "entry failed", and buys nothing
            again = await asyncio.wait_for(mon.adopt_broker_fill_for_setup(trade_lock=lock, **kw), 5)
            self.assertEqual((again, len(trades)), ((55, 2, 2.0), 1))


if __name__ == "__main__":
    unittest.main()
