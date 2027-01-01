"""The worker's loop and the Gmail connector's idle loop.

Both prove they are alive with a heartbeat each cycle. The worker then reads and interprets new
items (Phase 3, `clear.interpret.loop`) and brings the search index up to date (Phase 4,
`clear.search.indexer`), gates proposed actions into the action space (Phase 5,
`clear.actions.gate`), sends the owner's test message and the daily reminder (`clear.remind`),
and answers the api's questions on askline (`clear.search.server`);
the connector does no other work yet. The worker names the stores it
uses one by one; it never iterates over all stores.
"""

import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.asymmetric import ec

from clear import __version__
from clear.actions import gate
from clear.artifacts import ArtifactStore
from clear.audit import AuditLog
from clear.config import Config
from clear.db import check_filesystem, open_db
from clear.interpret.loop import Worker
from clear.interpret.openrouter import OpenRouter, Transport
from clear.interpret.settings import InterpretSettings, load_settings
from clear.migrate import SchemaMismatch, migrate, require_schema
from clear.remind import daily, push, vapid
from clear.remind import settings as reminder
from clear.runs import beat, record_run
from clear.search import indexer, server, vectors
from clear.stores import Store, artifact_root, db_path


@contextmanager
def _open_migrated(cfg: Config, store: Store) -> Iterator[sqlite3.Connection]:
    """Open a store the api has already set up, read-only, and check its schema."""
    path: Path = db_path(cfg, store)
    if not path.exists():
        raise SchemaMismatch(
            f"The {store.value} store does not exist yet: the api has not set it up. "
            "Start the api first."
        )
    conn = open_db(path, readonly=True)
    try:
        require_schema(conn, store)
        yield conn
    finally:
        conn.close()


def open_ops(cfg: Config) -> sqlite3.Connection:
    """The ops store, read-write, once the api has set it up (SchemaMismatch otherwise)."""
    with _open_migrated(cfg, Store.OPS):
        pass
    return open_db(db_path(cfg, Store.OPS))


def _beat_safely(ops: sqlite3.Connection, cfg: Config, service: str) -> None:
    """A failed heartbeat is reported in one line and retried next cycle; it never ends the loop."""
    try:
        beat(ops, service, cfg.cycle_seconds, __version__)
    except Exception as e:
        print(
            f"The {service} heartbeat could not be recorded ({type(e).__name__}); "
            "trying again next cycle.",
            file=sys.stderr,
        )


def _beat_until_stopped(
    ops: sqlite3.Connection, cfg: Config, service: str, stop: threading.Event
) -> None:
    _beat_safely(ops, cfg, service)
    while not stop.wait(cfg.cycle_seconds):
        _beat_safely(ops, cfg, service)


def _open_writable(cfg: Config, store: Store) -> sqlite3.Connection:
    """A store the api has already set up, read-write (SchemaMismatch otherwise)."""
    with _open_migrated(cfg, store):
        pass
    return open_db(db_path(cfg, store))


def _index_safely(
    cfg: Config,
    holdings: sqlite3.Connection,
    index: sqlite3.Connection,
    ops: sqlite3.Connection,
    audit: AuditLog,
    *,
    stop: threading.Event,
    transport: Transport | None,
    secrets: Path,
) -> None:
    """One index pass after interpretation (Phase 4 Task 2): the daily check when due, then
    batches until nothing is left or a cycle's time has passed. One run row when it did
    anything, counts only. It never ends the loop: a failure is one line, tried next cycle."""
    started = datetime.now(UTC)
    try:
        s = load_settings(ops)
    except Exception as e:
        print(
            f"The index pass could not read the settings ({type(e).__name__}); "
            "trying again next cycle.",
            file=sys.stderr,
        )
        return

    def client(settings: InterpretSettings) -> OpenRouter:
        return OpenRouter(cfg, ops, audit, settings, transport=transport, secrets=secrets)

    try:
        report, check = indexer.index_pass(
            holdings,
            index,
            ops,
            audit,
            client,
            s,
            seconds=cfg.cycle_seconds,
            stop=stop.is_set,
            beat=lambda: _beat_safely(ops, cfg, "worker"),
            clock=time.monotonic,
        )
        if report.items or report.passages or report.vectors or report.removed:
            with record_run(ops, "worker", "index", started=started) as run:
                run.result(
                    "ok",
                    items=report.items,
                    passages=report.passages,
                    vectors=report.vectors,
                    removed=report.removed,
                    cost_usd=report.cost_usd,
                )
                run.cost_usd = report.cost_usd
        if check is not None and (
            check.orphans_removed
            or check.versions_fixed
            or check.missing_added
            or check.words_recreated
        ):
            with record_run(ops, "worker", "index_check", started=started) as run:
                run.result(
                    "ok",
                    orphans_removed=check.orphans_removed,
                    versions_fixed=check.versions_fixed,
                    missing_added=check.missing_added,
                    words_recreated=check.words_recreated,
                )
    except Exception as e:
        print(
            f"The index pass stopped early ({type(e).__name__}); trying again next cycle.",
            file=sys.stderr,
        )


def _gate_safely(
    cfg: Config,
    holdings: sqlite3.Connection,
    ops: sqlite3.Connection,
    audit: AuditLog,
    *,
    stop: threading.Event,
) -> None:
    """The gate after the index pass (Phase 5 Task 3): cycles until nothing is left or a
    cycle's time has passed, then the recheck once per local day. One run row when it did
    anything, counts only. It never ends the loop: a failure is one line, tried next cycle."""
    started = datetime.now(UTC)
    deadline = time.monotonic() + cfg.cycle_seconds
    totals = {"items": 0, "created": 0, "updated": 0, "withdrawn": 0, "left": 0, "late": 0}
    did = False

    def add(report: gate.GateReport) -> None:
        nonlocal did
        did = did or report.did_anything()
        for name in ("items", "created", "updated", "withdrawn", "left"):
            totals[name] += getattr(report, name)
        totals["late"] = report.late

    try:
        while not stop.is_set():
            report = gate.gate_cycle(holdings, ops, audit, datetime.now(UTC), cfg.timezone)
            add(report)
            if report.items == 0 or time.monotonic() >= deadline:
                break
        now = datetime.now(UTC)
        today = now.astimezone(ZoneInfo(cfg.timezone)).date().isoformat()
        if not stop.is_set() and gate.rechecked_on(ops) != today:
            add(gate.recheck_all(holdings, ops, audit, now, cfg.timezone))
        if did:
            with record_run(ops, "worker", "actions", started=started) as run:
                run.result("ok", **totals)
    except Exception as e:
        print(
            f"The action gate stopped early ({type(e).__name__}); trying again next cycle.",
            file=sys.stderr,
        )


def _push_key(ops: sqlite3.Connection, secrets: Path) -> ec.EllipticCurvePrivateKey | None:
    """The push key, read once at the worker's start, and its public half written to ops for
    the api (or removed when there is no key). A bad key file means reminders off, in one line
    that never repeats the file."""
    try:
        key = vapid.load_key(secrets)
    except vapid.BadKey as e:
        print(f"Reminders are off: {e}.", file=sys.stderr)
        key = None
    try:
        reminder.set_public_key(ops, None if key is None else vapid.public_key_b64(key))
    except Exception as e:
        print(
            f"The push key's public half could not be recorded ({type(e).__name__}).",
            file=sys.stderr,
        )
    return key


def _beating_wait(
    stop: threading.Event, beat: Callable[[], None], *, every: float
) -> Callable[[float], bool]:
    """A wait for the reminder's Retry-After that beats every `every` seconds, so a long wait
    never makes the status show the worker as stopped (review M7). True when stopping."""

    def wait(seconds: float) -> bool:
        left = seconds
        while left > 0:
            step = min(every, left)
            if stop.wait(step):
                return True
            left -= step
            beat()
        return False

    return wait


def _remind_safely(
    cfg: Config,
    holdings: sqlite3.Connection,
    ops: sqlite3.Connection,
    audit: AuditLog,
    key: ec.EllipticCurvePrivateKey | None,
    client: push.Client,
    *,
    stop: threading.Event,
) -> None:
    """The owner's test message, then the daily reminder once its time has come (Phase 5 Task
    5). It never ends the loop: a failure is one line, with no endpoint, tried next cycle."""
    wait = _beating_wait(stop, lambda: _beat_safely(ops, cfg, "worker"), every=cfg.cycle_seconds)
    try:
        now = datetime.now(UTC)
        daily.run_tests(ops, key, client, cfg, now, wait=wait)
        if not stop.is_set():
            daily.run_daily(holdings, ops, audit, key, client, cfg, now, wait=wait)
    except Exception as e:
        print(
            f"The reminder step stopped early ({type(e).__name__}); trying again next cycle.",
            file=sys.stderr,
        )


def run_worker(
    cfg: Config,
    *,
    stop: threading.Event,
    transport: Transport | None = None,
    secrets: Path = Path("/run/secrets"),
    push_transport: push.Transport | None = None,
) -> None:
    """Each cycle: a heartbeat, then interpretation (`Worker.cycle`), the index pass, the
    action gate and the reminder step.
    `transport`, `secrets` and `push_transport` are for tests; production passes none.
    Holdings is opened read-write (read-only in Phase 1): readings, proposals and facts are
    written there. The index is opened read-write, with sqlite-vec loaded, for the whole loop.
    The push key is read once, at the start."""
    for store in (Store.HOLDINGS, Store.INDEX, Store.AUDIT, Store.OPS):
        check_filesystem(db_path(cfg, store).parent)
    holdings = _open_writable(cfg, Store.HOLDINGS)
    try:
        audit_conn = _open_writable(cfg, Store.AUDIT)
        try:
            ops = open_ops(cfg)
            try:
                index = open_db(db_path(cfg, Store.INDEX))
                try:
                    migrate(index, Store.INDEX)
                    vectors.load(index)
                    vectors.ensure_table(index)
                    audit = AuditLog(audit_conn, "worker")
                    push_key = _push_key(ops, secrets)
                    push_client = push.new_client(push_transport)
                    worker = Worker(
                        cfg,
                        holdings,
                        ArtifactStore(artifact_root(cfg, Store.HOLDINGS), readonly=True),
                        ops,
                        audit,
                        transport=transport,
                        secrets=secrets,
                        between_items=lambda: _beat_safely(ops, cfg, "worker"),
                    )

                    def one_cycle() -> None:
                        worker.cycle(stop)
                        if not stop.is_set():
                            _index_safely(
                                cfg,
                                holdings,
                                index,
                                ops,
                                audit,
                                stop=stop,
                                transport=transport,
                                secrets=secrets,
                            )
                        if not stop.is_set():
                            _gate_safely(cfg, holdings, ops, audit, stop=stop)
                        if not stop.is_set():
                            _remind_safely(
                                cfg, holdings, ops, audit, push_key, push_client, stop=stop
                            )

                    # The askline server (Phase 4 Task 3): its own thread and connections,
                    # stopped with the loop.
                    threading.Thread(
                        target=server.serve,
                        args=(cfg, stop),
                        kwargs={
                            "token_reader": lambda: server.read_token(cfg),
                            "transport": transport,
                            "secrets": secrets,
                        },
                        name="clear-askline",
                        daemon=True,
                    ).start()
                    try:
                        _beat_safely(ops, cfg, "worker")
                        one_cycle()
                        while not stop.wait(cfg.cycle_seconds):
                            _beat_safely(ops, cfg, "worker")
                            one_cycle()
                    finally:
                        push_client.close()
                finally:
                    index.close()
            finally:
                ops.close()
        finally:
            audit_conn.close()
    finally:
        holdings.close()


def run_connector(cfg: Config, *, stop: threading.Event) -> None:
    ops = open_ops(cfg)
    try:
        with record_run(ops, "connector-gmail", "fetch") as run:
            run.result("skipped", reason="not configured")
        _beat_until_stopped(ops, cfg, "connector-gmail", stop)
    finally:
        ops.close()
