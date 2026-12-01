"""Durable kitchen print queue: automatic retries without duplicate tickets.

Every kitchen ticket (new order, amendment, manual resend) becomes one row in
``kitchen_print_jobs``. A single worker thread prints the rows, so the
cashier's screen never waits on the kitchen printer for more than ``wait_s``.

Rules that keep the kitchen from cooking an order twice:

* A row is claimed atomically (``pending`` → ``printing``) before it prints,
  so one row prints at most once at a time, even with two app instances.
* A row that printed is never printed again by the queue.
* A failed attempt is retried only up to ``max_attempts``, with growing
  delays. If any byte of a failed attempt reached the printer, the retry is
  marked REPRINT, because the kitchen may hold half a ticket.
* A row found in ``printing`` after a crash may or may not have printed: it
  is not retried automatically. It turns ``failed`` and waits for a person.
* Tickets of cancelled orders are not retried.
* A manual resend is refused while a ticket of that order is printing, and it
  closes the order's open rows, so the queue cannot print them afterwards.

``failed`` rows are the manual fallback: the orders screen shows them and the
cashier resends them with the kitchen button.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Callable

logger = logging.getLogger(__name__)

PENDING, PRINTING, PRINTED, FAILED, CANCELLED, SUPERSEDED = (
    "pending", "printing", "printed", "failed", "cancelled", "superseded")
OPEN_STATES = (PENDING, PRINTING, FAILED)

# Seconds before retry 1, 2, 3, ... (attempt 1 is immediate).
DEFAULT_BACKOFF = (5, 15, 30, 60, 120)


class KitchenPrintQueue:
    def __init__(self, db, printer_manager, *, wait_s: float = 2.5, backoff=DEFAULT_BACKOFF,
                 max_attempts: int | None = None, stale_minutes: int = 15,
                 clock: Callable[[], datetime] = datetime.now) -> None:
        self._db = db
        self._pm = printer_manager
        self._wait_s = wait_s
        self._backoff = tuple(backoff)
        self._max_attempts = max_attempts or len(self._backoff) + 1
        self._stale = timedelta(minutes=stale_minutes)
        self._clock = clock
        self._wake = threading.Condition()
        self._done = threading.Condition()
        self._thread: threading.Thread | None = None
        self._stop = False
        self._listeners: list[Callable[[dict], None]] = []

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        if self._thread is None:
            self._stop = False
            self._thread = threading.Thread(target=self._loop, name="kitchen-print-queue", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop = True
        with self._wake:
            self._wake.notify_all()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None

    def on_change(self, listener: Callable[[dict], None]) -> None:
        """Call ``listener(job)`` whenever a job reaches printed / failed / cancelled."""
        self._listeners.append(listener)

    def recover_on_start(self) -> dict[str, int]:
        """Settle rows a previous run left open. Call once at startup, before ``start``.

        ``printing`` rows were cut off mid-print: unknown whether the kitchen
        got them, so a person decides. Old ``pending`` rows are no longer
        useful to print by themselves (the food may be served already).
        """
        stale_before = self._ts(-self._stale.total_seconds())
        with self._db.transaction():
            interrupted = self._db.execute(
                "UPDATE kitchen_print_jobs SET status = ?, last_error = ?, updated_at = ? WHERE status = ?",
                (FAILED, "interrupted while printing (app closed or crashed)", self._ts(), PRINTING)).rowcount
            stale = self._db.execute(
                "UPDATE kitchen_print_jobs SET status = ?, last_error = ?, updated_at = ? "
                "WHERE status = ? AND created_at < ?",
                (FAILED, "not printed before the app closed", self._ts(), PENDING, stale_before)).rowcount
        if interrupted or stale:
            logger.warning("Kitchen queue recovery: %d interrupted, %d stale jobs need a manual resend",
                           interrupted, stale)
        return {"interrupted": interrupted, "stale": stale}

    # ------------------------------------------------------------------
    # Submitting
    # ------------------------------------------------------------------

    def submit(self, order: dict[str, Any], kind: str = "new",
               changes: list[dict[str, Any]] | None = None, max_attempts: int | None = None) -> str:
        """Queue one ticket and wait briefly for its first attempt.

        Returns ``printed``, ``failed`` (first attempt failed and no retry is
        left) or ``pending`` (still printing, or failed and will be retried).
        """
        payload = json.dumps({"order": order, "changes": changes}, ensure_ascii=False, default=str)
        with self._db.transaction():
            job_id = self._db.execute(
                "INSERT INTO kitchen_print_jobs (order_id, invoice_no, kind, payload, status, attempts, "
                "max_attempts, next_attempt_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?)",
                (order.get("id"), order.get("invoice_no"), kind, payload, PENDING,
                 max_attempts or self._max_attempts, self._ts(), self._ts(), self._ts())).lastrowid
        backlog = self._db.fetch_one(
            "SELECT 1 FROM kitchen_print_jobs WHERE id < ? AND status IN (?, ?)", (job_id, PENDING, PRINTING))
        if self._thread is None:
            # No worker (tests, or a caller that wants it inline): attempt now.
            self.run_job(job_id)
        elif backlog:
            # Older tickets are still waiting: the printer is in trouble, so do not
            # make the cashier wait for this one too.
            with self._wake:
                self._wake.notify_all()
        else:
            with self._wake:
                self._wake.notify_all()
            deadline = time.monotonic() + self._wait_s
            with self._done:
                while True:
                    row = self._db.fetch_one(
                        "SELECT status, attempts FROM kitchen_print_jobs WHERE id = ?", (job_id,))
                    if row["attempts"] >= 1 and row["status"] != PRINTING:
                        break  # first attempt finished
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break  # printer too slow: keep the screen free, the worker carries on
                    self._done.wait(min(left, 0.1))
        status = self._status(job_id)
        return status if status in (PRINTED, FAILED) else PENDING

    def resend(self, order: dict[str, Any]) -> str:
        """Manual resend from the orders screen: one attempt, marked REPRINT.

        Raises ``RuntimeError`` while a ticket of this order is printing, so a
        resend can never cross an automatic retry.
        """
        order_id = order.get("id")
        with self._db.transaction():
            busy = self._db.fetch_one(
                "SELECT 1 FROM kitchen_print_jobs WHERE order_id = ? AND status = ?", (order_id, PRINTING))
            if busy:
                raise RuntimeError("busy")
            # This full ticket replaces every open one of the order.
            self._db.execute(
                "UPDATE kitchen_print_jobs SET status = ?, last_error = ?, updated_at = ? "
                "WHERE order_id = ? AND status IN (?, ?)",
                (SUPERSEDED, "replaced by a manual resend", self._ts(), order_id, PENDING, FAILED))
        return self.submit({**order, "is_reprint": True}, kind="resend", max_attempts=1)

    # ------------------------------------------------------------------
    # Status for the UI
    # ------------------------------------------------------------------

    def open_status(self, order_ids: list[int]) -> dict[int, str]:
        """Per order: ``failed`` if any open job failed, else ``pending`` while one is open."""
        if not order_ids:
            return {}
        marks = ",".join("?" * len(order_ids))
        rows = self._db.fetch_all(
            f"SELECT order_id, status FROM kitchen_print_jobs WHERE order_id IN ({marks}) "
            f"AND status IN ('pending', 'printing', 'failed')", tuple(order_ids))
        out: dict[int, str] = {}
        for r in rows:
            st = FAILED if r["status"] == FAILED else PENDING
            if out.get(r["order_id"]) != FAILED:
                out[r["order_id"]] = st
        return out

    def failed_jobs(self) -> list[dict]:
        return [dict(r) for r in self._db.fetch_all(
            "SELECT id, order_id, invoice_no, kind, attempts, last_error, updated_at "
            "FROM kitchen_print_jobs WHERE status = ? ORDER BY id", (FAILED,))]

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------

    def run_due(self) -> int:
        """Attempt every job that is due now. Returns how many were attempted."""
        now = self._ts()
        due = self._db.fetch_all(
            "SELECT id FROM kitchen_print_jobs WHERE status = ? AND next_attempt_at <= ? ORDER BY id",
            (PENDING, now))
        for row in due:
            self.run_job(row["id"])
        return len(due)

    def _loop(self) -> None:
        while not self._stop:
            try:
                self.run_due()
            except Exception:
                logger.exception("Kitchen print queue pass failed")
            with self._wake:
                self._wake.wait(1.0)

    def run_job(self, job_id: int) -> str:
        """Claim one pending job and print it once. Returns its new status."""
        with self._db.transaction():
            claimed = self._db.execute(
                "UPDATE kitchen_print_jobs SET status = ?, attempts = attempts + 1, updated_at = ? "
                "WHERE id = ? AND status = ?", (PRINTING, self._ts(), job_id, PENDING)).rowcount
        if claimed != 1:
            return self._status(job_id) or ""
        job = dict(self._db.fetch_one("SELECT * FROM kitchen_print_jobs WHERE id = ?", (job_id,)))
        data = json.loads(job["payload"])
        order = data["order"]

        cancelled = job["order_id"] and self._db.fetch_one(
            "SELECT 1 FROM orders WHERE id = ? AND status = 'cancelled'", (job["order_id"],))
        if cancelled:
            return self._finish(job, CANCELLED, "order cancelled", False)

        if job["partial"] and job["kind"] != "resend":
            order = {**order, "is_reprint": True}  # the kitchen may hold half of the first ticket
        try:
            outcome = self._print(job["kind"], order, data.get("changes") or [])
            ok, reached, error = bool(outcome), getattr(outcome, "reached", bool(outcome)), \
                getattr(outcome, "error", "") or ("" if outcome else "print failed")
        except Exception as exc:  # never let one ticket stop the queue
            logger.exception("Kitchen job %s crashed", job_id)
            ok, reached, error = False, False, f"error: {exc}"

        if ok:
            return self._finish(job, PRINTED, "", reached)
        if job["attempts"] >= job["max_attempts"]:
            return self._finish(job, FAILED, error, reached)
        delay = self._backoff[min(job["attempts"] - 1, len(self._backoff) - 1)]
        retry_at = self._ts(delay)
        with self._db.transaction():
            self._db.execute(
                "UPDATE kitchen_print_jobs SET status = ?, last_error = ?, partial = partial OR ?, "
                "next_attempt_at = ?, updated_at = ? WHERE id = ?",
                (PENDING, error, 1 if reached else 0, retry_at, self._ts(), job_id))
        logger.warning("Kitchen ticket #%s attempt %d failed (%s); retry in %ss",
                       job["invoice_no"], job["attempts"], error, delay)
        self._signal_done()
        return PENDING

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _finish(self, job: dict, status: str, error: str, reached: bool) -> str:
        with self._db.transaction():
            self._db.execute(
                "UPDATE kitchen_print_jobs SET status = ?, last_error = ?, partial = partial OR ?, "
                "printed_at = CASE WHEN ? = 'printed' THEN ? ELSE printed_at END, updated_at = ? WHERE id = ?",
                # partial = a FAILED attempt got bytes out; a good print says nothing about that
                (status, error, 1 if reached and status != PRINTED else 0, status, self._ts(), self._ts(),
                 job["id"]))
        if status == FAILED:
            logger.error("Kitchen ticket #%s not printed after %d attempts: %s",
                         job["invoice_no"], job["attempts"], error)
        self._signal_done()
        event = {**{k: job[k] for k in ("id", "order_id", "invoice_no", "kind", "attempts")},
                 "status": status, "error": error}
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                logger.exception("Kitchen queue listener failed")
        return status

    def _print(self, kind: str, order: dict, changes: list):
        """Print through the printer manager; honours a replaced simple job method (test fakes)."""
        pm = self._pm
        if kind == "amend":
            if "print_amendment_ticket_job" in vars(pm) or not hasattr(pm, "amendment_ticket_outcome"):
                return bool(pm.print_amendment_ticket_job(order, changes))
            return pm.amendment_ticket_outcome(order, changes)
        if "print_kitchen_ticket_job" in vars(pm) or not hasattr(pm, "kitchen_ticket_outcome"):
            return bool(pm.print_kitchen_ticket_job(order))
        return pm.kitchen_ticket_outcome(order)

    def _ts(self, delta_s: float = 0) -> str:
        """Local device time (project rule), from the injectable clock."""
        return (self._clock() + timedelta(seconds=delta_s)).strftime("%Y-%m-%d %H:%M:%S")

    def _signal_done(self) -> None:
        with self._done:
            self._done.notify_all()

    def _status(self, job_id: int) -> str | None:
        row = self._db.fetch_one("SELECT status FROM kitchen_print_jobs WHERE id = ?", (job_id,))
        return row["status"] if row else None

    def _attempts(self, job_id: int) -> int:
        row = self._db.fetch_one("SELECT attempts FROM kitchen_print_jobs WHERE id = ?", (job_id,))
        return row["attempts"] if row else 0
