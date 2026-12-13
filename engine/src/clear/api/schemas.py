"""The shapes contract v1 sends and receives."""

import sqlite3
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from clear.imports.revert import batch_state
from clear.items import Item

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

    @classmethod
    def of(cls, item: Item) -> ItemOut:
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
        )


class ItemWithText(ItemOut):
    text: str | None

    @classmethod
    def with_text(cls, item: Item) -> ItemWithText:
        return cls(**ItemOut.of(item).model_dump(), text=item.text)


class ItemPage(BaseModel):
    items: list[ItemOut]
    next_before: str | None


class ServiceOut(BaseModel):
    service: str
    state: Literal["running", "stopped", "never started"]
    last_beat: str | None
    version: str | None


class LastRun(BaseModel):
    started_at: str
    finished_at: str | None
    result: RunResult


class Status(BaseModel):
    services: list[ServiceOut]
    last_backup: LastRun | None
    last_restore_drill: LastRun | None
    interrupted_import: str | None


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
