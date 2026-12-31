"""Meaning entries: the sqlite-vec table in index.db. Only the worker loads the extension.

Vectors are unit length (OpenRouter.embed makes them so), so the table's straight-line distance
orders them as cosine similarity would. The layer and working-set filters are metadata columns
used inside the KNN query, so a filtered search still returns up to k rows.
"""

import sqlite3
from collections.abc import Collection, Iterable

import sqlite_vec

DIMENSIONS = 768
_LAYERS = ("own", "external")


def load(conn: sqlite3.Connection) -> None:
    """Load sqlite-vec into this connection; extension loading is off again afterwards."""
    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS passage_vec USING vec0("
        f"passage_id INTEGER PRIMARY KEY, embedding float[{DIMENSIONS}], "
        "layer TEXT, live INTEGER)"
    )


def has_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'passage_vec'"
        ).fetchone()
        is not None
    )


def _check(vector: list[float]) -> None:
    if len(vector) != DIMENSIONS:
        raise ValueError(f"a meaning entry has {DIMENSIONS} numbers, not {len(vector)}")


def put(
    conn: sqlite3.Connection, passage_id: int, vector: list[float], layer: str, live: bool
) -> None:
    """Store one passage's vector (replacing any). The caller holds write_tx."""
    _check(vector)
    put_raw(conn, passage_id, sqlite_vec.serialize_float32(vector), layer, live)


def put_raw(conn: sqlite3.Connection, passage_id: int, blob: bytes, layer: str, live: bool) -> None:
    conn.execute("DELETE FROM passage_vec WHERE passage_id = ?", (passage_id,))
    conn.execute(
        "INSERT INTO passage_vec (passage_id, embedding, layer, live) VALUES (?, ?, ?, ?)",
        (passage_id, blob, layer, int(live)),
    )


def raw(conn: sqlite3.Connection, passage_id: int) -> bytes | None:
    row = conn.execute(
        "SELECT embedding FROM passage_vec WHERE passage_id = ?", (passage_id,)
    ).fetchone()
    return None if row is None else bytes(row[0])


def drop(conn: sqlite3.Connection, passage_ids: Iterable[int]) -> int:
    n = 0
    for pid in passage_ids:
        n += conn.execute("DELETE FROM passage_vec WHERE passage_id = ?", (pid,)).rowcount
    return n


def set_live(conn: sqlite3.Connection, passage_ids: Iterable[int], live: bool) -> None:
    for pid in passage_ids:
        conn.execute("UPDATE passage_vec SET live = ? WHERE passage_id = ?", (int(live), pid))


def nearest(
    conn: sqlite3.Connection,
    vector: list[float],
    *,
    layers: Collection[str],
    live_only: bool,
    k: int,
) -> list[tuple[int, float]]:
    """(passage_id, distance), nearest first, within the layers (and the working set)."""
    _check(vector)
    allowed = sorted(set(layers) & set(_LAYERS))
    if not allowed or k <= 0:
        return []
    marks = ",".join("?" for _ in allowed)
    live = " AND live = 1" if live_only else ""
    rows = conn.execute(
        "SELECT passage_id, distance FROM passage_vec "  # noqa: S608 - fixed text and marks
        f"WHERE embedding MATCH ? AND k = ? AND layer IN ({marks}){live} "
        "ORDER BY distance",
        (sqlite_vec.serialize_float32(vector), k, *allowed),
    )
    # Ties broken by id here: vec0 takes only "ORDER BY distance".
    return sorted(((int(r[0]), float(r[1])) for r in rows), key=lambda p: (p[1], p[0]))
