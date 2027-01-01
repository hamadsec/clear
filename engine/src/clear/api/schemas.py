"""The shapes contract v1 sends and receives."""

import sqlite3
from collections.abc import Sequence
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from clear.actions.store import ActionView
from clear.help.route import HelpRoute
from clear.imports.revert import batch_state
from clear.interpret.settings import (
    POINTS,
    InterpretSettings,
    KeySlot,
    Point,
    PointSetting,
    ProviderPolicy,
)
from clear.items import Item
from clear.tidy import Display

RunResult = Literal["ok", "failed", "skipped", "nothing", "unfinished"]


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorBody(BaseModel):
    error: ErrorDetail


class Health(BaseModel):
    ok: bool


class Meta(BaseModel):
    contract: str
    engine: str
    # The IANA zone from clear.toml: the page shows every date in it (FR-20.16, review M7).
    timezone: str


class SignIn(BaseModel):
    passphrase: str = Field(max_length=1024)


class SessionInfo(BaseModel):
    actor: Literal["owner"]
    expires_at: str


class ItemOut(BaseModel):
    id: str
    form: Literal["text", "image", "audio", "document", "file"]
    layer: Literal["locked", "own", "external"]
    layer_basis: str
    layer_confirmed: bool
    origin: str
    actor: str
    captured_at: str
    recorded_at: str
    media_type: str
    byte_size: int
    client_capture_id: str | None
    title: str | None = Field(
        default=None,
        description="the tidy title, computed and never stored (at most 80 characters, cut "
        "at a word with an ellipsis, markdown symbols taken away): a note's front-matter "
        "title, else its first heading, else its first meaningful line; external data held "
        "as text (CSV, HTML, a script) and other imported files are named by their file name; "
        'a photo by the first line read from it; else the kind in words, e.g. "Photo"',
    )
    preview: str | None = Field(
        default=None,
        description="up to 140 characters of the cleaned text after the title, or null; "
        "plain text, never HTML",
    )

    @classmethod
    def of(cls, item: Item, shown: Display | None = None) -> ItemOut:
        return cls(
            id=item.id,
            form=item.form,
            layer=item.layer,
            layer_basis=item.layer_basis,
            layer_confirmed=item.layer_confirmed,
            origin=item.origin,
            actor=item.actor,
            captured_at=item.captured_at,
            recorded_at=item.recorded_at,
            media_type=item.media_type,
            byte_size=item.byte_size,
            client_capture_id=item.client_capture_id,
            title=None if shown is None else shown.title,
            preview=None if shown is None else shown.preview,
        )


class HelpContactOut(BaseModel):
    label: str
    number: str


class HelpRouteOut(BaseModel):
    """Where to get help (FR-16.8). `contacts` is empty when none are set: the page then
    says "If you are in danger now, call your local emergency number." instead."""

    contacts: list[HelpContactOut]
    reviewed_on: str | None
    stale: bool = Field(description="reviewed_on is more than 92 days ago")

    @classmethod
    def of(cls, route: HelpRoute | None) -> HelpRouteOut:
        if route is None:
            return cls(contacts=[], reviewed_on=None, stale=False)
        return cls(
            contacts=[HelpContactOut(label=c.label, number=c.number) for c in route.contacts],
            reviewed_on=route.reviewed_on,
            stale=route.stale,
        )


class CaptureOut(ItemOut):
    help_route: HelpRouteOut | None = Field(
        description=(
            "Present when typed text matched the word list (FR-16.8): show the route to help "
            'before "Saved". null otherwise.'
        )
    )


class HelpRouteState(BaseModel):
    show: bool = Field(description="a sign of risk is waiting: show the route before anything")
    route: HelpRouteOut | None = Field(description="null when no contacts are set")


class PictureOut(BaseModel):
    name: str = Field(description="the picture's file name, as it was imported")
    item_id: str


class ItemWithText(ItemOut):
    text: str | None
    pictures: list[PictureOut] = Field(
        default_factory=list,
        description="the pictures this note links to that Clear holds, by file name; a "
        "picture the note names that is not here is not in Clear",
    )

    @classmethod
    def with_text(
        cls, item: Item, shown: Display | None = None, pictures: Sequence[tuple[str, str]] = ()
    ) -> ItemWithText:
        return cls(
            **ItemOut.of(item, shown).model_dump(),
            text=item.text,
            pictures=[PictureOut(name=n, item_id=i) for n, i in pictures],
        )


class ItemPage(BaseModel):
    items: list[ItemOut]
    next_before: str | None
    hidden: int | None = Field(
        default=None,
        description="how many items the kind filter hides (FR-20.13); null with no filter",
    )


class ServiceOut(BaseModel):
    service: str
    state: Literal["running", "stopped", "never started"]
    last_beat: str | None
    version: str | None


class LastRun(BaseModel):
    started_at: str
    finished_at: str | None
    result: RunResult


_INTERPRETATION_STATUS = (
    'A plain sentence: "off: …" or "paused: …" (why nothing is read: no key, a key refused, '
    "no credit, no monthly limit or none left, a damaged setting, every reading point off), "
    '"running" (an item is due to be read now), "waiting: …" (items wait only for a later '
    'try) or "idle"'
)


_SEARCH_STATUS = (
    'A plain sentence: "words and meaning", "words only: …" (why meaning search is paused), '
    '"catching up" (recent changes are not all searchable yet) or "meaning entries waiting for '
    'your yes"'
)


class Status(BaseModel):
    services: list[ServiceOut]
    last_backup: LastRun | None
    last_restore_drill: LastRun | None
    interrupted_import: str | None
    help_contacts: Literal["ok", "not set", "due for review"]
    interpretation: str = Field(description=_INTERPRETATION_STATUS)
    search: str = Field(description=_SEARCH_STATUS)
    actions: Literal["up to date", "catching up"] = Field(
        description="whether every changed item has been through the action gate"
    )
    reminders: str = Field(
        description='"on at HH:MM", "off", "no push key", "no phone has turned them on" or '
        '"the phone refused the last reminder"'
    )


# --- search and Ask (Phase 4) ------------------------------------------------------------------

SearchKind = Literal["note", "photo", "voice", "document", "imported"]
QUESTION_MAX = 2_000


class SearchMatch(BaseModel):
    item: ItemOut
    source: Literal["original", "reading", "fact"]
    reading_kind: str | None
    derived: bool = Field(
        description="true for a reading or a fact: Clear's, never the owner's words (FR-3.4)"
    )
    excerpt: str = Field(description="cut from the item as it is now, never from the index")
    highlights: list[tuple[int, int]] = Field(
        description="[start, end) of each word found, in the excerpt"
    )


class SearchResults(BaseModel):
    matches: list[SearchMatch]
    locked_matches: list[SearchMatch] = Field(
        description="locked items, found by their words only, shown in their own group"
    )
    state: Literal["ok", "catching_up"] = Field(
        description="catching_up: recent changes are not all searchable yet"
    )
    hidden: int = Field(description="matches the kind or period filter hides (FR-20.13)")


def _has_words(value: str) -> str:
    if not value.strip():
        raise ValueError("the question is empty")
    return value


class EntityOut(BaseModel):
    """A person or place found by Clear (FR-4.1): facts of that kind grouped by their spelling,
    folded (case, width and surrounding punctuation set aside). Found by Clear, never the
    owner's own grouping; "Anna" and "Anna K." stay two (merging is not in the MVP)."""

    id: int
    kind: Literal["person", "place"]
    name: str = Field(description="the most frequent spelling in the items, read from them now")
    items: int = Field(description="how many items mention it")
    derived: Literal[True] = True


class EntityList(BaseModel):
    entities: list[EntityOut]
    state: Literal["ok", "catching_up"] = Field(
        description="catching_up while some items are not indexed yet: then an empty list "
        'is not "nobody" (FR-6.3, FR-13.5)'
    )


class EntityMention(BaseModel):
    item: ItemOut
    fact_id: str
    happened_at: str = Field(description="when it happened: the item's captured_at")


class EntityView(BaseModel):
    """One person or place, and the items that mention it in the order they happened
    (FR-4.4)."""

    entity: EntityOut
    history: list[EntityMention]


class AskIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    question: str = Field(min_length=1, max_length=QUESTION_MAX)
    _question = field_validator("question")(_has_words)
    from_: date | None = Field(default=None, alias="from", description="first day, inclusive")
    to: date | None = Field(default=None, description="last day, inclusive")


class Quote(BaseModel):
    item: ItemOut
    passage_id: int
    text: str = Field(description="cut from the item as it is now: verbatim")
    source: Literal["original", "reading"]
    reading_kind: str | None
    derived: bool = Field(description="true for a reading: Clear's, never the owner's words")
    start: int
    end: int


class AskOut(BaseModel):
    outcome: Literal["answered", "nothing", "unavailable", "catching_up"]
    reason: str | None = Field(
        description='a plain sentence, e.g. "Clear holds nothing that '
        'answers this."; null for a plain answer'
    )
    quotes: list[Quote]


class SummaryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=QUESTION_MAX)
    _question = field_validator("question")(_has_words)
    passage_ids: list[int] = Field(min_length=1, max_length=50)


class SummaryOut(BaseModel):
    """Never stored. Shown as plain text, labelled "Written by AI from the quotes below. Check
    them.", above the quotes."""

    text: str | None
    withheld_reason: str | None
    written_by: Literal["AI"]


class ImportOut(BaseModel):
    id: str
    name: str
    layer: Literal["own", "external"]
    state: Literal["running", "verifying", "complete", "reverting", "reverted", "interrupted"]
    started_at: str
    finished_at: str | None
    outcome: str | None
    found: int
    imported: int
    skipped: int
    failed: int
    attention: int
    sample_size: int | None
    sample_mismatches: int | None

    @classmethod
    def of(cls, row: sqlite3.Row, now: datetime) -> ImportOut:
        return cls(
            id=row["id"],
            name=row["name"],
            layer=row["layer"],
            state=batch_state(row, now),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            outcome=row["outcome"],
            found=row["found"],
            imported=row["imported"],
            skipped=row["skipped"],
            failed=row["failed"],
            attention=row["attention"],
            sample_size=row["sample_size"],
            sample_mismatches=row["sample_mismatches"],
        )


class ImportWithReport(ImportOut):
    report: str | None


class ImportList(BaseModel):
    imports: list[ImportOut]


class Reverted(BaseModel):
    items_removed: int
    artifacts_removed: int


class RunOut(BaseModel):
    id: str
    service: str
    kind: str
    started_at: str
    finished_at: str | None
    result: RunResult
    detail: dict[str, object] | None
    cost_usd: float | None


class Runs(BaseModel):
    runs: list[RunOut]


# --- interpretation (Phase 3) ----------------------------------------------------------------

InterpretationState = Literal[
    "locked: never sent to AI",
    "not started",
    "held",
    "waiting",
    "done",
    "nothing_to_read",
    "failed",
]


class ReadingView(BaseModel):
    """Text read out of a photo, a scan, a recording or a document. Derived, never the owner's
    own words (FR-3.4)."""

    id: str
    kind: Literal["pdf-text", "docx-text", "image-text", "scan-text", "transcript"]
    mechanism: Literal["code", "judgement"]
    model: str | None
    provider: str | None
    confidence: float | None
    language: str | None
    pages: int | None
    text: str
    created_at: str
    derived: Literal[True]


class FactView(BaseModel):
    """A fact derived by a model and checked by code (FR-3.2 to FR-3.4). The span is in the
    item's text, or in the reading named by reading_id."""

    id: str
    type: Literal["date", "amount", "person", "place", "commitment"]
    value: str
    iso_date: str | None
    amount: str | None
    currency: str | None
    span_start: int
    span_end: int
    reading_id: str | None
    proposal_id: str
    confidence: float
    language: str | None
    model: str
    derived_at: str
    derived: Literal[True]
    entity_id: int | None = Field(
        default=None,
        description="for a person or place: the id of the group Clear found it in (GET "
        "/v1/entities/{entity_id}); null for other facts, or until the worker has grouped it",
    )


class ProposalView(BaseModel):
    """What a model proposed for one chunk, and what code made of it. Its body is never sent."""

    id: str
    chunk: int
    reading_id: str | None
    status: Literal["applied", "rejected", "superseded", "reverted"]
    reason: str | None
    model: str
    provider: str | None
    language: str | None
    created_at: str


class FlagView(BaseModel):
    kind: Literal["risk", "instruction_attempt"]
    source: Literal["word_list", "derive"]
    at: str
    seen: bool


class Interpretation(BaseModel):
    """One item's interpretation. A locked item has none: its state is "locked: never sent to
    AI" and every list is empty (FR-19.5)."""

    item_id: str
    state: InterpretationState
    reason: str | None
    language: str | None = Field(description="the item's language, as its newest pass found it")
    readings: list[ReadingView]
    facts: list[FactView]
    proposals: list[ProposalView]
    flags: list[FlagView]


class Reinterpreting(BaseModel):
    item_id: str
    state: Literal["waiting"]


class ProposalReverted(BaseModel):
    facts_removed: int


class QueueIn(BaseModel):
    """Exactly one of: every held item (all), the held items of one import batch, the items
    that failed or were rejected (failed), or the items with a promise or a date whose next
    actions are not proposed yet (actions, Phase 5)."""

    model_config = ConfigDict(extra="forbid")
    all: bool = False
    failed: bool = False
    actions: bool = False
    batch_id: str | None = Field(default=None, max_length=64)


class Queued(BaseModel):
    queued: int


class StateCounts(BaseModel):
    held: int
    waiting: int
    done: int
    nothing_to_read: int
    failed: int


class PointOut(BaseModel):
    model: str
    scan_model: str | None
    key_slot: KeySlot
    enabled: bool


KeySlotState = Literal["absent", "ok", "invalid", "out_of_credit", "unreachable", "unknown"]


class InterpretationOverview(BaseModel):
    status: str = Field(description=_INTERPRETATION_STATUS)
    counts: StateCounts
    month_spent_usd: float = Field(
        description="this calendar month, in the install time zone; show it rounded to cents"
    )
    cap_usd: float | None = Field(description="null: no monthly limit set, so nothing is sent")
    enabled: bool = Field(description="at least one point is switched on")
    points: dict[Point, PointOut]
    key_slots: dict[KeySlot, KeySlotState]
    last_error_kind: str | None
    problems: list[str] = Field(
        description="damaged settings and unusable keys, in plain sentences; never a key"
    )


_STRICT = ConfigDict(extra="forbid", strict=True)


class PointSettingIn(BaseModel):
    model_config = _STRICT
    model: str = Field(max_length=200)
    key_slot: KeySlot
    enabled: bool
    scan_model: str | None = Field(default=None, max_length=200)


class PolicyIn(BaseModel):
    model_config = _STRICT
    zdr: bool
    data_collection: Literal["allow", "deny"]
    ignore: list[str] = Field(max_length=100)


class InterpretSettingsIn(BaseModel):
    """Every setting, whole: what is sent is what is stored, after `save_settings` checks it.
    Anything unknown, missing or of the wrong type is refused and nothing is changed."""

    model_config = _STRICT
    points: dict[Point, PointSettingIn]
    policy: PolicyIn
    cap_usd: float | None = Field(description="US dollars a calendar month; null sends nothing")
    layers: list[Literal["own", "external"]] = Field(max_length=2)

    def to_settings(self, interpret_from: str) -> InterpretSettings:
        return InterpretSettings(
            points={
                p: PointSetting(
                    model=v.model, key_slot=v.key_slot, enabled=v.enabled, scan_model=v.scan_model
                )
                for p, v in self.points.items()
            },
            policy=ProviderPolicy(
                zdr=self.policy.zdr,
                data_collection=self.policy.data_collection,
                ignore=tuple(self.policy.ignore),
            ),
            cap_usd=self.cap_usd,
            layers=frozenset(self.layers),
            interpret_from=interpret_from,
        )


class PolicyOut(BaseModel):
    zdr: bool
    data_collection: Literal["allow", "deny"]
    ignore: list[str]


class InterpretSettingsOut(BaseModel):
    points: dict[Point, PointOut]
    policy: PolicyOut
    cap_usd: float | None
    layers: list[Literal["own", "external"]]
    interpret_from: str = Field(description="items recorded before it are held until queued")
    damaged: list[str] = Field(
        description="stored settings found damaged: each fails closed until saved again"
    )

    @classmethod
    def of(cls, s: InterpretSettings) -> InterpretSettingsOut:
        return cls(
            points={
                p: PointOut(
                    model=s.points[p].model,
                    scan_model=s.points[p].scan_model,
                    key_slot=s.points[p].key_slot,
                    enabled=s.points[p].enabled,
                )
                for p in POINTS
            },
            policy=PolicyOut(
                zdr=s.policy.zdr,
                data_collection=s.policy.data_collection,
                ignore=list(s.policy.ignore),
            ),
            cap_usd=s.cap_usd,
            layers=sorted(s.layers),
            interpret_from=s.interpret_from,
            damaged=list(s.damaged),
        )


class OpCount(BaseModel):
    op: str
    mechanism: Literal["code", "judgement"]
    count: int


class ChangeSummary(BaseModel):
    """CON-5.14: changes to the holdings in a period, by how they were made."""

    code: int
    judgement: int
    judgement_share: float | None = Field(description="judgement / (code + judgement); null: none")
    by_op: list[OpCount]


# --- actions, Today and the calendar (Phase 5) ---------------------------------------------------
# No count anywhere (FR-20.34): Today says only whether there are more; a calendar day holds its
# actions, never a number of them. Days are YYYY-MM-DD local days in the configured zone.

ActionState = Literal["proposed", "open", "waiting_gate", "wish", "closed", "left"]
ActionKind = Literal["must_do", "good_for_me", "decide", "errand", "waiting_on", "just_know"]


class ActionOut(BaseModel):
    id: str
    item: ItemOut
    kind: ActionKind
    kind_words: str = Field(description='the kind in words, e.g. "Must do" (FR-20.18)')
    title: str = Field(description="the owner's next action, else the proposed one, else the quote")
    title_proposed: bool = Field(description='true: show it as "Proposed by Clear" (FR-7.9)')
    next_action: str | None
    trigger: str | None
    trigger_on: str | None
    due_on: str | None
    ends_on: str | None
    deferred_to: str | None
    consequence: str | None
    other_party: str | None
    since: str | None = Field(
        description="Waiting on: the local day the item was captured (FR-18.13); else null"
    )
    options: list[str]
    state: ActionState
    late: bool
    under_way: bool
    quote: str = Field(description="cut from the item as it is now, at read time")
    quote_source: Literal["original", "reading"]
    derived: bool = Field(description="true for a quote from a reading: Clear's, not the owner's")
    why: str = Field(description="the rule in words and the words it matched (FR-20.6)")
    promoted: Literal["by the date someone else set", "by you", "not yet"]
    reason: str | None = Field(description="the owner's reason for a drop or a rejection")
    version: int = Field(description="send it back with a decision; a stale one is refused")

    @classmethod
    def of(cls, v: ActionView, item: ItemOut) -> ActionOut:
        return cls(
            id=v.id,
            item=item,
            kind=v.kind,
            kind_words=v.kind_words,
            title=v.title,
            title_proposed=v.title_proposed,
            next_action=v.next_action,
            trigger=v.trigger,
            trigger_on=v.trigger_on,
            due_on=v.due_on,
            ends_on=v.ends_on,
            deferred_to=v.deferred_to,
            consequence=v.consequence,
            other_party=v.other_party,
            since=v.since,
            options=list(v.options),
            state=v.state,
            late=v.late,
            under_way=v.under_way,
            quote=v.quote,
            quote_source=v.quote_source,
            derived=v.quote_source == "reading",
            why=v.why,
            promoted=v.promoted,
            reason=v.reason,
            version=v.version,
        )


class TodayOut(BaseModel):
    line: str = Field(
        description='FR-20.10: "Next: <title> by <day in words>." or, with nothing due, '
        '"Nothing is due in the next three days." (FR-20.36)'
    )
    actions: list[ActionOut] = Field(
        description="at most four: late first (oldest due), then due soonest, then proposals"
    )
    more: bool = Field(
        description='true: offer "Work through the rest one at a time"; never a number'
    )


class ActionPage(BaseModel):
    actions: list[ActionOut]
    next_before: str | None


class ItemActions(BaseModel):
    """Every action of one item, wishes and closed ones included (FR-18.11); never a count."""

    actions: list[ActionOut]


class CalendarDay(BaseModel):
    date: str
    late: bool
    actions: list[ActionOut]


class CalendarOut(BaseModel):
    first: str
    last: str
    today: str
    days: list[CalendarDay] = Field(description="only the days with something; no counts")
    undated: Literal["Actions with no date are on Today and in Actions, not here."] | None


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op: Literal["accept", "replace", "reject", "done", "drop", "defer", "kind", "start_now"]
    next_action: str | None = Field(None, max_length=200)
    trigger: str | None = Field(None, max_length=200)
    trigger_on: str | None = Field(None, max_length=10, description="YYYY-MM-DD, with replace")
    until: str | None = Field(None, max_length=10, description="YYYY-MM-DD after today, with defer")
    kind: str | None = Field(None, max_length=20, description="one of the six kinds, with kind")
    reason: str | None = Field(None, max_length=300, description="needed with drop (FR-18.6)")
    version: int


class ReminderSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    on: bool
    time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$", description="HH:MM, local")


class PushKey(BaseModel):
    # The public half of the worker's push key, for PushManager.subscribe's
    # applicationServerKey (base64url, the uncompressed P-256 point); null when there is none.
    public_key: str | None


class PushKeys(BaseModel):
    model_config = ConfigDict(extra="ignore")  # a browser's subscription JSON, as it gives it
    p256dh: str = Field(max_length=200)
    auth: str = Field(max_length=100)


class PushSubscriptionIn(BaseModel):
    """A phone's push subscription, as PushSubscription.toJSON() gives it."""

    model_config = ConfigDict(extra="ignore")  # expirationTime and the like are not kept
    endpoint: str = Field(max_length=2048)
    keys: PushKeys


class PushEndpoint(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint: str = Field(max_length=2048)
