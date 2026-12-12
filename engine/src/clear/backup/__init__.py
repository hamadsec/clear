"""Encrypted nightly backup, the weekly restore drill, and restore (NFR-2.3, NFR-2.4).

A backup is readable with the standard `age` tool and no part of Clear (CON-1.3).
"""


class NotABackupTarget(Exception):
    """The folder has no `.clear-backup-target` marker: the owner did not make it a target."""


class NoCompleteBackup(Exception):
    """There is no finished set (one with COMPLETE) to read."""


class RestoreRefused(Exception):
    """Restoring would overwrite existing data, so nothing was written."""


class RestoreIncomplete(Exception):
    """The set could not be read back whole; the message names what is wrong."""


class BackupBusy(Exception):
    """Another backup or drill is using the scratch folder right now."""
