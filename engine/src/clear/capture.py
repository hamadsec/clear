"""Capture and retract: the only writers of items, and the audited reads beside them.

The HTTP routes call these, and so will MCP (Architecture 6.7): one set of rules for every door.
"""

import hashlib
import logging
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from clear.artifacts import CHUNK, TooLarge
from clear.audit import AuditLog
from clear.config import Config
from clear.help.route import flag_word_list, matches_risk, word_list_flagged
from clear.interpret.apply import current_readings
from clear.items import Item, ItemStore, Kind
from clear.layers import Actor, Form, assign_layer
from clear.search.words import index_locked_text
from clear.stores import Store
from clear.tidy import Display, display

log = logging.getLogger("clear.capture")

TEXT_MEDIA_TYPE = "text/plain; charset=utf-8"
MAX_CLIENT_CAPTURE_ID = 64
MIB = 1024 * 1024


class InvalidCapture(Exception):
    """The capture is not well formed; the message says what to change."""


class UnsupportedType(Exception):
    """A file whose declared media type is not image/* or audio/*."""


def _stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _risk(text: str) -> bool:
    """The word-list check, which never fails a capture (NFR-5.4). If it cannot run, the
    text counts as a match: an unneeded panel costs less than a missed disclosure (FR-16.8).
    Only the error's class name is logged; its message could quote the text."""
    try:
        return matches_risk(text)
    except Exception as e:
        log.error("the word-list check could not run (%s); treated as a match", type(e).__name__)
        return True


def max_upload_bytes(cfg: Config) -> int:
    return cfg.max_upload_mb * MIB


def form_of(media_type: str | None) -> Form:
    main = (media_type or "").split(";", 1)[0].strip().lower()
    if main.startswith("image/") and len(main) > len("image/"):
        return "image"
    if main.startswith("audio/") and len(main) > len("audio/"):
        return "audio"
    shown = media_type or "no media type"
    raise UnsupportedType(f"Clear keeps photos (image/*) and voice notes (audio/*), not {shown}.")


def _check(
    *,
    text: str | None,
    has_file: bool,
    media_type: str | None,
    captured_at: datetime | None,
    client_capture_id: str | None,
) -> Form:
    if text is not None and has_file:
        raise InvalidCapture("Send either text or a file, not both.")
    if text is None and not has_file:
        raise InvalidCapture("Send some text or a file.")
    if client_capture_id is not None and not 1 <= len(client_capture_id) <= MAX_CLIENT_CAPTURE_ID:
        raise InvalidCapture(
            f"client_capture_id must be 1 to {MAX_CLIENT_CAPTURE_ID} characters long."
        )
    if captured_at is not None:
        if captured_at.tzinfo is None:
            raise InvalidCapture(
                "captured_at must include a time zone, for example 2027-01-01T09:00Z."
            )
        try:
            _stamp(captured_at)
        except OverflowError, ValueError:
            raise InvalidCapture("captured_at is outside the range of dates Clear keeps.") from None
    if text is not None:
        if not text.strip():
            raise InvalidCapture("The text is empty.")
        return "text"
    return form_of(media_type)


def _drain(file: BinaryIO, *, max_bytes: int) -> None:
    """Read a resent file to its end without keeping it; past max_bytes it is TooLarge."""
    seen = 0
    while chunk := file.read(CHUNK):
        seen += len(chunk)
        if seen > max_bytes:
            raise TooLarge(f"more than {max_bytes} bytes")


def find_resent(stores: dict[Store, ItemStore], client_capture_id: str) -> Item | None:
    for store in (Store.HOLDINGS, Store.LOCKED):
        found = stores[store].by_client_capture_id(client_capture_id)
        if found is not None:
            return found
    return None


def record_capture(
    stores: dict[Store, ItemStore],
    audit: AuditLog,
    cfg: Config,
    *,
    actor: Actor,
    text: str | None,
    file: BinaryIO | None,
    media_type: str | None,
    locked: bool,
    captured_at: datetime | None,
    client_capture_id: str | None,
) -> tuple[Item, bool]:
    """Store one capture durably and return (item, created).

    Order: check; file bytes on disk; audit line; item committed. A crash between the audit
    line and the item leaves an audit line with no item, never an item with no audit line.
    A `client_capture_id` already stored in either store returns that item, created=False,
    and writes nothing (a file is read to its end and discarded).

    Typed text that matches the word list (FR-16.8), locked text included, is kept exactly as
    sent and marked with a risk flag in the same transaction as the item (`shows_help_route`
    tells the caller to show the route). Nothing about it is audited or sent anywhere.
    """
    form = _check(
        text=text,
        has_file=file is not None,
        media_type=media_type,
        captured_at=captured_at,
        client_capture_id=client_capture_id,
    )
    if text is not None and len(text.encode("utf-8")) > max_upload_bytes(cfg):
        raise TooLarge(f"the text is over {cfg.max_upload_mb} MB")
    if client_capture_id is not None:
        resent = find_resent(stores, client_capture_id)
        if resent is not None:
            if file is not None:
                _drain(file, max_bytes=max_upload_bytes(cfg))
            return resent, False

    layer, basis = assign_layer(locked=locked, actor=actor)
    target = stores[Store.LOCKED if layer == "locked" else Store.HOLDINGS]
    digest: str | None = None
    if file is not None:
        digest, size = target.artifacts.put(file, max_bytes=max_upload_bytes(cfg))
        stored_type = (media_type or "").strip()
    else:
        assert text is not None  # noqa: S101 - _check guarantees one of the two
        size = len(text.encode("utf-8"))
        stored_type = TEXT_MEDIA_TYPE

    # FR-16.8, checked here so nothing slow runs between the audit line and the item.
    risk = text is not None and _risk(text)
    recorded = _stamp(datetime.now(UTC))
    item = Item(
        id=str(uuid.uuid7()),
        form=form,
        layer=layer,
        layer_basis=basis,
        layer_confirmed=False,
        origin="capture",
        actor=actor.name,
        captured_at=_stamp(captured_at) if captured_at is not None else recorded,
        recorded_at=recorded,
        text=text if file is None else None,
        artifact_digest=digest,
        media_type=stored_type,
        byte_size=size,
        client_capture_id=client_capture_id,
    )
    audit.append(
        actor=actor.name, purpose="capture", op="capture.create", item_id=item.id, digest=digest
    )

    def also(conn: sqlite3.Connection) -> None:
        if risk:
            flag_word_list(conn, item.id)
        if layer == "locked" and item.text is not None:
            # Locked text is found by its words only, by the api (FR-11.4), in locked.db.
            index_locked_text(conn, item.id, item.text)

    try:
        target.insert(item, also=also)
    except sqlite3.IntegrityError:
        # The same client_capture_id was stored by a parallel resend in the meantime.
        if client_capture_id is not None:
            resent = find_resent(stores, client_capture_id)
            if resent is not None:
                return resent, False
        raise
    return item, True


def shows_help_route(stores: dict[Store, ItemStore], item: Item) -> bool:
    """True if a capture's answer carries the route to help: its typed text matched the word
    list when it was kept. A resend answers the same as the first send, so a lost first answer
    still shows it."""
    store = stores[Store.LOCKED if item.layer == "locked" else Store.HOLDINGS]
    return word_list_flagged(store.conn, item.id)


def _locate(stores: dict[Store, ItemStore], item_id: str) -> tuple[ItemStore, Item] | None:
    for store in (Store.HOLDINGS, Store.LOCKED):
        found = stores[store].get(item_id)
        if found is not None:
            return stores[store], found
    return None


def retract(stores: dict[Store, ItemStore], audit: AuditLog, *, actor: Actor, item_id: str) -> bool:
    """Remove an item and, if nothing else uses it, its file. False if there is no such item."""
    located = _locate(stores, item_id)
    if located is None:
        return False
    store, item = located
    audit.append(
        actor=actor.name,
        purpose="retract",
        op="item.retract",
        item_id=item_id,
        digest=item.artifact_digest,
    )
    return store.retract(item_id, actor)


def read_item(
    stores: dict[Store, ItemStore], audit: AuditLog, *, actor: Actor, item_id: str
) -> Item | None:
    located = _locate(stores, item_id)
    if located is None:
        return None
    item = located[1]
    audit.append(actor=actor.name, purpose="view", op="item.read", item_id=item.id)
    return item


def list_items(
    stores: dict[Store, ItemStore],
    audit: AuditLog,
    *,
    actor: Actor,
    before: str | None,
    limit: int,
    kind: Kind | None = None,
) -> tuple[list[Item], str | None, int | None]:
    """Newest first across both stores; returns (items, next_before, hidden).

    `hidden` is how many items the kind filter hides (FR-20.13), None with no filter. Every
    item has exactly one form, so no item is hidden for lacking a kind (FR-20.12)."""
    merged = sorted(
        (
            i
            for store in (Store.HOLDINGS, Store.LOCKED)
            for i in stores[store].list(before=before, limit=limit + 1, kind=kind)
        ),
        key=lambda i: i.id,
        reverse=True,
    )
    page = merged[:limit]
    hidden: int | None = None
    if kind is not None:
        hidden = sum(
            stores[s].count(kind=None) - stores[s].count(kind=kind)
            for s in (Store.HOLDINGS, Store.LOCKED)
        )
    audit.append(actor=actor.name, purpose="view", op="item.list")
    next_before = page[-1].id if len(merged) > limit else None
    return page, next_before, hidden


def _import_name(conn: sqlite3.Connection, item_id: str) -> str | None:
    row = conn.execute(
        "SELECT rel_path FROM import_entry WHERE item_id = ? AND outcome = 'imported' "
        "ORDER BY rowid LIMIT 1",
        (item_id,),
    ).fetchone()
    if row is None:
        return None
    name = str(row[0]).rsplit("/", 1)[-1].strip()
    return name or None


def item_display(conn: sqlite3.Connection, item: Item) -> Display:
    """What a list row shows: the tidy title and preview (see `clear.tidy.display`). Computed
    each time, never stored; a locked item follows the same rule from its own store. `conn` is
    the item's own store."""
    name = _import_name(conn, item.id) if item.import_batch_id is not None else None
    reading: str | None = None
    if item.text is None:
        reading = next(
            (str(r["text"]) for r in current_readings(conn, item.id) if str(r["text"]).strip()),
            None,
        )
    return display(
        item.text, media_type=item.media_type, form=item.form, file_name=name, reading=reading
    )


def note_pictures(conn: sqlite3.Connection, item: Item) -> list[tuple[str, str]]:
    """(file name, item id) of each picture this note links to that Clear holds: the import
    kept the link as an attachment (Phase 2). Sorted by name, each name once."""
    if item.import_batch_id is None or item.text is None:
        return []
    rows = conn.execute(
        "SELECT e.rel_path, l.to_item FROM item_link l "
        "JOIN item i ON i.id = l.to_item AND i.form = 'image' "
        "JOIN import_entry e ON e.outcome = 'imported' "
        "  AND (e.item_id = l.to_item OR e.same_as_item = l.to_item) "
        "WHERE l.from_item = ? AND l.kind = 'attachment' ORDER BY e.rowid",
        (item.id,),
    ).fetchall()
    found: dict[str, str] = {}
    for rel, to in rows:
        name = str(rel).rsplit("/", 1)[-1].strip()
        if name and name not in found:
            found[name] = str(to)
    return sorted(found.items())


@dataclass(frozen=True)
class Original:
    """Where an original's bytes are: a verified file, or the item's text."""

    media_type: str
    etag: str
    path: Path | None
    data: bytes | None


def read_original(
    stores: dict[Store, ItemStore], audit: AuditLog, *, actor: Actor, item_id: str
) -> Original | None:
    """Verify the file first (ArtifactMissing / ArtifactDamaged), then audit the read."""
    located = _locate(stores, item_id)
    if located is None:
        return None
    store, item = located
    if item.artifact_digest is not None:
        store.artifacts.verify(item.artifact_digest)
        original = Original(
            media_type=item.media_type,
            etag=item.artifact_digest,
            path=store.artifacts.path(item.artifact_digest),
            data=None,
        )
    else:
        data = (item.text or "").encode("utf-8")
        original = Original(
            media_type=item.media_type,
            etag=hashlib.sha256(data).hexdigest(),
            path=None,
            data=data,
        )
    audit.append(
        actor=actor.name,
        purpose="view",
        op="original.read",
        item_id=item.id,
        digest=item.artifact_digest,
    )
    return original
