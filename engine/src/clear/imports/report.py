"""The import report (FR-14.10): Markdown in plain words, dates in the install timezone.

Built only from the database: the batch row, its entries and its items. Paths appear here and in
`import_entry`, nowhere else.
"""

import re
import sqlite3
from collections import Counter, defaultdict
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from clear.imports.batch import NOT_SELECTED
from clear.imports.source import group_of
from clear.imports.verify import DAMAGED, MISSING, NOT_COMPARED, TEXT_DAMAGED

SAME_CONTENT = "same content as an item already held"
_FAILED = re.compile(r"([A-Za-z_][A-Za-z0-9_]*): (.*)", re.DOTALL)
_KINDS = {
    "note": ("note", "notes"),
    "text": ("text file", "text files"),
    "document": ("document", "documents"),
    "image": ("picture", "pictures"),
    "audio": ("audio file", "audio files"),
    "file": ("other file", "other files"),
}
_KIND_ORDER = list(_KINDS)


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one}" if n == 1 else f"{n} {many or one + 's'}"


def _local(stamp: str | None, zone: ZoneInfo) -> str:
    if stamp is None:
        return "not yet"
    moment = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
    return moment.astimezone(zone).strftime("%Y-%m-%d %H:%M:%S")


def _kind(form: str, media_type: str) -> str:
    if form == "text":
        return "note" if media_type.startswith("text/markdown") else "text"
    return form if form in _KINDS else "file"


def _reason_key(outcome: str, reason: str) -> tuple[str, str | None]:
    """A reason's heading and the per-file detail, so that alike reasons share a heading."""
    if reason.startswith(SAME_CONTENT):
        detail = reason[len(SAME_CONTENT) :].strip()
        held = detail.removeprefix("(").removesuffix(")")
        return SAME_CONTENT, f"same as {held}" if held else None
    if outcome == "failed":
        m = _FAILED.fullmatch(reason)
        if m is not None:
            return f"could not be read ({m.group(1)})", m.group(2)
    return reason, None


def render_report(
    conn: sqlite3.Connection, batch_id: str, *, tz: str, outcome: str | None = None
) -> str:
    """The report of a batch. `outcome` stands in for the stored one (a failed run may not
    have been able to store it)."""
    zone = ZoneInfo(tz)
    b = conn.execute("SELECT * FROM import_batch WHERE id = ?", (batch_id,)).fetchone()
    if b is None:
        raise LookupError(f"no import {batch_id}")
    entries = conn.execute(
        "SELECT e.*, o.text IS NOT NULL AS is_text, o.artifact_digest, o.media_type, "
        "i.form, i.layer FROM import_entry e "
        "LEFT JOIN original o ON o.item_id = e.item_id LEFT JOIN item i ON i.id = e.item_id "
        "WHERE e.batch_id = ? ORDER BY e.rel_path",
        (batch_id,),
    ).fetchall()
    complete = b["status"] == "complete"
    out: list[str] = [f"# Import: {b['name']}", ""]

    # 1. status, layer, groups
    taken: set[str] = set()
    left: Counter[str] = Counter()
    for e in entries:
        reason = e["reason"] or ""
        if reason.startswith(NOT_SELECTED):
            left[reason[len(NOT_SELECTED) :].strip().strip("()")] += 1
        elif e["outcome"] != "skipped" or reason.startswith(SAME_CONTENT):
            taken.add(group_of(e["rel_path"]))
    status = "Completed and verified." if complete else f"Reverted: {outcome or b['outcome']}"
    groups = f"Took {', '.join(sorted(taken)) or 'nothing'}"
    if left:
        groups += f"; left {', '.join(sorted(left))} for another batch"
    out += [f"{status} Layer: {b['layer']}. {groups}.", ""]
    out += [
        f"Started {_local(b['started_at'], zone)}, finished {_local(b['finished_at'], zone)} "
        f"({tz}). Import {batch_id}.",
        "",
    ]

    # 2. reconciliation
    found, imported, skipped, failed = b["found"], b["imported"], b["skipped"], b["failed"]
    line = (
        f"Found {_plural(found, 'file')}: {imported} imported, {skipped} skipped, {failed} failed."
    )
    accounted = imported + skipped + failed
    if found == accounted == len(entries):
        line += " Every file is accounted for."
    else:
        line += f" {abs(found - accounted)} not accounted for: this import did not finish."
    out += [line, ""]

    # 3. what came in
    out += ["## What came in", ""]
    by_kind: Counter[tuple[str, str]] = Counter()
    bases: Counter[str] = Counter()
    for e in entries:
        if e["outcome"] == "imported" and e["form"] is not None:
            by_kind[(_kind(e["form"], e["media_type"]), e["layer"])] += 1
            bases[e["when_basis"]] += 1
    if not by_kind:
        out.append("- Nothing.")
    for (kind, layer), n in sorted(by_kind.items(), key=lambda kv: _KIND_ORDER.index(kv[0][0])):
        out.append(f"- {_plural(n, *_KINDS[kind])} ({layer})")
    if by_kind:
        out.append(
            f"- {_plural(bases['front matter'], 'date')} from front matter, "
            f"{bases['file modified time']} from file modified times."
        )
    out.append("")

    # 4. what did not come in
    out += ["## What did not come in", ""]
    groups_of: dict[tuple[str, str], list[tuple[str, str | None]]] = defaultdict(list)
    for e in entries:
        reason = e["reason"] or ""
        if e["outcome"] == "imported" or reason.startswith(NOT_SELECTED):
            continue
        key, detail = _reason_key(e["outcome"], reason)
        groups_of[(e["outcome"], key)].append((e["rel_path"], detail))
    if not groups_of and not left:
        out += ["Nothing: every file in the groups taken came in.", ""]
    if left:
        out += ["### Not selected for this batch (left for another batch)", ""]
        out += [f"- {g}: {_plural(n, 'file')}" for g, n in sorted(left.items())]
        out.append("")
    for (outcome_name, key), files in sorted(groups_of.items()):
        out += [f"### {outcome_name.capitalize()}: {key} ({len(files)})", ""]
        out += [f"- {rel}" + (f" ({detail})" if detail else "") for rel, detail in files]
        out.append("")

    # 5. needs attention
    out += ["## Needs attention", ""]
    # Grouped by an entry's whole note: notes themselves may contain "; ".
    notes: dict[str, list[str]] = defaultdict(list)
    for e in entries:
        if e["attention"]:
            notes[e["attention"]].append(e["rel_path"])
    if not notes:
        out += ["Nothing needs attention.", ""]
    for note, rels in sorted(notes.items()):
        out += [f"### {note} ({len(rels)})", ""]
        out += [f"- {rel}" for rel in rels]
        out.append("")

    # 6. what the checks found
    out += ["## What the checks found", ""]
    if b["sample_size"] is None:
        out.append("- The checks did not run: the import stopped before it was verified.")
    else:
        stored = [e for e in entries if e["outcome"] == "imported" and e["artifact_digest"]]
        bad = sum(1 for e in stored if _has(e["attention"], MISSING, DAMAGED))
        texts = [e for e in entries if e["outcome"] == "imported" and e["is_text"]]
        bad_text = sum(1 for e in texts if _has(e["attention"], TEXT_DAMAGED))
        out += [
            f"- {len(stored) - bad} of {_plural(len(stored), 'stored file')} match their digests.",
            f"- {len(texts) - bad_text} of "
            f"{_plural(len(texts), 'note or text file', 'notes and text files')} "
            "match their digests.",
            _sample_line(b["sample_size"], b["sample_mismatches"], entries),
        ]
    out.append("")

    # 7. how to undo it
    out += ["## How to undo it", ""]
    if complete:
        out += [
            "In the install folder, run:",
            "",
            f"    docker compose run --rm import revert {batch_id}",
            "",
            "It removes only what this import brought in; captures made since will stay, and so "
            "will any file a later capture shares.",
        ]
    else:
        out += [
            "Nothing to undo: Clear reverts this import itself. If that could not finish, the "
            "next `import run` finishes it first.",
        ]
    return "\n".join(out) + "\n"


def _has(attention: str | None, *notes: str) -> bool:
    return any(n in (attention or "") for n in notes)


def _sample_line(compared: int, mismatches: int, entries: list[sqlite3.Row]) -> str:
    """Only items actually compared count as read back; the rest are said so."""
    missed = sum(
        1 for e in entries if e["outcome"] == "imported" and _has(e["attention"], *NOT_COMPARED)
    )
    differences = _plural(mismatches, "difference")
    if not missed:
        return (
            f"- Sample: {_plural(compared, 'item')} read back and compared with the folder, "
            f"{differences}."
        )
    return (
        f"- Sample: {compared} of {_plural(compared + missed, 'item')} picked were read back and "
        f"compared with the folder, {differences}; {missed} could not be compared "
        "(see Needs attention)."
    )
