"""The restore drill (NFR-2.4): read the newest set back in scratch and check every part of it.

It never touches live data, and scratch is empty when it returns.
"""

from dataclasses import dataclass, replace
from pathlib import Path

from clear.backup.restore import read_set
from clear.backup.run import empty_folder, exclusive, pick_set
from clear.config import Config
from clear.loops import open_ops
from clear.runs import record_run


@dataclass(frozen=True)
class DrillReport:
    set_name: str
    items: int
    artifacts_checked: int
    problems: list[str]


def restore_drill(cfg: Config, target: Path, identity_file: Path, scratch: Path) -> DrillReport:
    """Record a `restore_drill` run: `ok` only if nothing is wrong. Failures raise after that."""
    ops = open_ops(cfg)
    try:
        with record_run(ops, "backup", "restore_drill") as run:
            with exclusive(scratch):
                try:
                    empty_folder(scratch)
                    set_dir = pick_set(target, None)
                    back = read_set(
                        target, set_dir, identity_file, replace(cfg, data_root=scratch / "drill")
                    )
                finally:
                    empty_folder(scratch)
            report = DrillReport(
                set_name=back.set_name,
                items=back.items,
                artifacts_checked=back.artifacts_checked,
                problems=back.problems,
            )
            detail = {
                "set": report.set_name,
                "items": report.items,
                "artifacts_checked": report.artifacts_checked,
            }
            if report.problems:
                run.result("failed", problems=report.problems, **detail)
            else:
                run.result("ok", **detail)
        return report
    finally:
        ops.close()
