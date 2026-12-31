"""Every scan, in one SQLite file. Money is stored as whole micro-dollars."""

import fcntl
import json
import sqlite3
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from spendsweep.engine import CheckRun, ProblemKey, Scan, problem_key, sort_findings
from spendsweep.rules.base import Finding

SCHEMA_VERSION = 1

# SPEC.md section 6.2
SCHEMA = """
CREATE TABLE scans (
  id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL CHECK (status IN ('running', 'complete', 'partial', 'failed')),
  config_json TEXT NOT NULL,
  total_microusd INTEGER,
  unpriced INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE checks (
  scan_id TEXT NOT NULL REFERENCES scans(id),
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('ok', 'failed')),
  examined INTEGER,
  unknown_json TEXT,
  error TEXT,
  PRIMARY KEY (scan_id, rule_id, region)
);
CREATE TABLE findings (
  scan_id TEXT NOT NULL REFERENCES scans(id),
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  resource_id TEXT NOT NULL,
  monthly_microusd INTEGER,
  basis TEXT NOT NULL,
  confidence TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  savings_json TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  PRIMARY KEY (scan_id, rule_id, region, resource_id)
);
CREATE TABLE lifecycle (
  account_id TEXT NOT NULL,
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  resource_id TEXT NOT NULL,
  first_seen_at TEXT NOT NULL,
  last_seen_at TEXT NOT NULL,
  resolved_at TEXT,
  PRIMARY KEY (account_id, rule_id, region, resource_id)
);
CREATE TABLE actions (
  id TEXT PRIMARY KEY,
  scan_id TEXT NOT NULL REFERENCES scans(id),
  rule_id TEXT NOT NULL,
  region TEXT NOT NULL,
  resource_id TEXT NOT NULL,
  fix TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN
    ('planned', 'backed_up', 'applied', 'verified', 'blocked', 'failed', 'undone')),
  actor TEXT NOT NULL,
  undo_json TEXT,
  reason TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE prices (
  region TEXT NOT NULL,
  key TEXT NOT NULL,
  usd TEXT NOT NULL,
  fetched_at TEXT NOT NULL,
  PRIMARY KEY (region, key)
);
"""


class StoreError(Exception):
    """The database cannot be opened or was made by a newer SpendSweep."""


def time_text(when: datetime) -> str:
    """Always UTC and always the same length, so that text sorts by time."""
    return when.astimezone(UTC).isoformat(timespec="microseconds")


def _micro(usd: Decimal) -> int:
    return int((usd * 1_000_000).to_integral_value(ROUND_HALF_UP))


@dataclass(frozen=True)
class Action:
    """One attempt to change something, including a refused one."""

    id: str
    scan_id: str
    rule_id: str
    region: str
    resource_id: str
    fix: str
    status: str
    actor: str
    undo: Mapping[str, Any]  # what an undo needs, and how far the fix got
    reason: str | None
    created_at: datetime


# A file lock only keeps other programs out, not another thread of this one (the dashboard).
_fixing = threading.Lock()


@contextmanager
def only_one_fixer(database: Path) -> Iterator[None]:
    """Two fixes at once could each take the other one for a stopped program."""
    if not _fixing.acquire(blocking=False):
        raise StoreError("another fix is running")
    try:
        with _file_lock(database):
            yield
    finally:
        _fixing.release()


@contextmanager
def _file_lock(database: Path) -> Iterator[None]:
    path = database.with_name(database.name + "-fix-lock")
    try:
        with path.open("w") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # freed when the program ends
            yield
    except (BlockingIOError, PermissionError) as error:
        raise StoreError(f"another fix is running (or {path} is not writable)") from error


class Store:
    def __init__(self, path: Path) -> None:
        try:
            self._db = sqlite3.connect(path, isolation_level=None)
        except sqlite3.Error as error:
            raise StoreError(f"cannot open database {path}: {error}") from error
        try:
            self._db.row_factory = sqlite3.Row
            self._db.execute("PRAGMA foreign_keys = ON")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._db.executescript(
                    f"BEGIN; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;"
                )
            elif version != SCHEMA_VERSION:
                raise StoreError(f"database {path} was made by another version of SpendSweep")
        except sqlite3.Error as error:
            self._db.close()
            raise StoreError(f"cannot use database {path}: {error}") from error
        except StoreError:
            self._db.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            raise
        self._db.execute("COMMIT")

    # Scans

    def start_scan(
        self, scan_id: str, account_id: str, started_at: datetime, config: Mapping[str, Any]
    ) -> None:
        self._db.execute(
            "INSERT INTO scans (id, account_id, started_at, status, config_json)"
            " VALUES (?, ?, ?, 'running', ?)",
            (scan_id, account_id, time_text(started_at), json.dumps(config)),
        )

    def finish_scan(self, scan: Scan, finished_at: datetime) -> None:
        """All or nothing: a crash here leaves the scan marked as running."""
        total = scan.total
        report = json.dumps(
            {
                "regions": list(scan.regions),
                "lab": scan.lab,
                "price_source": scan.price_source,
                "notes": list(scan.notes),
            }
        )
        with self._transaction():
            self._db.execute(
                "UPDATE scans SET finished_at = ?, status = ?, total_microusd = ?, unpriced = ?,"
                " config_json = json_set(config_json, '$.report', json(?)) WHERE id = ?",
                (
                    time_text(finished_at),
                    scan.status,
                    _micro(total.usd),
                    total.unpriced,
                    report,
                    scan.id,
                ),
            )
            self._db.executemany(
                "INSERT INTO checks VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        scan.id,
                        c.rule_id,
                        c.region,
                        "ok" if c.error is None else "failed",
                        c.examined,
                        json.dumps(dict(c.unknown)),
                        c.error,
                    )
                    for c in scan.checks
                ],
            )
            self._db.executemany(
                "INSERT INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(scan.id, *_finding_row(f)) for f in scan.findings],
            )
            self._update_lifecycle(scan)

    def _update_lifecycle(self, scan: Scan) -> None:
        now = time_text(scan.started_at)
        self._db.executemany(
            # A problem that comes back starts counting its open days again.
            "INSERT INTO lifecycle VALUES (?, ?, ?, ?, ?, ?, NULL)"
            " ON CONFLICT DO UPDATE SET"
            " first_seen_at = CASE WHEN resolved_at IS NULL"
            " THEN first_seen_at ELSE excluded.first_seen_at END,"
            " last_seen_at = excluded.last_seen_at, resolved_at = NULL",
            [(scan.account_id, *problem_key(f), now, now) for f in scan.findings],
        )
        still_open = {problem_key(f) for f in scan.findings}
        for check in scan.checks:
            if check.error is not None:
                continue  # it did not look, so it cannot say that anything is gone
            rows = self._db.execute(
                "SELECT resource_id FROM lifecycle WHERE account_id = ? AND rule_id = ?"
                " AND region = ? AND resolved_at IS NULL",
                (scan.account_id, check.rule_id, check.region),
            ).fetchall()
            for (resource_id,) in rows:
                key = (check.rule_id, check.region, resource_id)
                if key in still_open or resource_id in check.unknown:
                    continue
                self._db.execute(
                    "UPDATE lifecycle SET resolved_at = ? WHERE account_id = ?"
                    " AND rule_id = ? AND region = ? AND resource_id = ?",
                    (now, scan.account_id, *key),
                )

    def load_scan(self, scan_id: str | None = None, account_id: str | None = None) -> Scan | None:
        """A finished scan by ID, or the newest one."""
        row = self._db.execute(
            "SELECT * FROM scans WHERE finished_at IS NOT NULL AND (? IS NULL OR id = ?)"
            " AND (? IS NULL OR account_id = ?)"
            " ORDER BY started_at DESC LIMIT 1",
            (scan_id, scan_id, account_id, account_id),
        ).fetchone()
        return self._scan(row) if row else None

    def last_scans(self, account_id: str, limit: int) -> list[Scan]:
        """Finished scans, the newest first."""
        rows = self._db.execute(
            "SELECT * FROM scans WHERE finished_at IS NOT NULL AND account_id = ?"
            " ORDER BY started_at DESC LIMIT ?",
            (account_id, limit),
        ).fetchall()
        return [self._scan(row) for row in rows]

    def scan_before(self, scan: Scan) -> Scan | None:
        row = self._db.execute(
            "SELECT * FROM scans WHERE finished_at IS NOT NULL AND account_id = ?"
            " AND started_at < ? ORDER BY started_at DESC LIMIT 1",
            (scan.account_id, time_text(scan.started_at)),
        ).fetchone()
        return self._scan(row) if row else None

    def first_seen(self, account_id: str) -> dict[ProblemKey, datetime]:
        rows = self._db.execute(
            "SELECT rule_id, region, resource_id, first_seen_at FROM lifecycle"
            " WHERE account_id = ?",
            (account_id,),
        )
        return {(r[0], r[1], r[2]): datetime.fromisoformat(r[3]) for r in rows}

    def _scan(self, row: sqlite3.Row) -> Scan:
        report = json.loads(row["config_json"])["report"]
        checks = self._db.execute(
            "SELECT * FROM checks WHERE scan_id = ? ORDER BY rowid", (row["id"],)
        )
        findings = self._db.execute("SELECT * FROM findings WHERE scan_id = ?", (row["id"],))
        return Scan(
            account_id=row["account_id"],
            regions=report["regions"],
            started_at=datetime.fromisoformat(row["started_at"]),
            checks=[
                CheckRun(
                    c["rule_id"],
                    c["region"],
                    c["examined"],
                    json.loads(c["unknown_json"] or "{}"),
                    c["error"],
                )
                for c in checks
            ],
            findings=sort_findings(_finding(f) for f in findings),
            price_source=report["price_source"],
            lab=report["lab"],
            id=row["id"],
            notes=report["notes"],
        )

    # Actions

    def add_action(self, action: Action) -> None:
        now = time_text(action.created_at)
        self._db.execute(
            "INSERT INTO actions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                action.id,
                action.scan_id,
                action.rule_id,
                action.region,
                action.resource_id,
                action.fix,
                action.status,
                action.actor,
                json.dumps(dict(action.undo)),
                action.reason,
                now,
                now,
            ),
        )

    def update_action(self, action: Action, now: datetime) -> None:
        self._db.execute(
            "UPDATE actions SET status = ?, undo_json = ?, reason = ?, updated_at = ? WHERE id = ?",
            (
                action.status,
                json.dumps(dict(action.undo)),
                action.reason,
                time_text(now),
                action.id,
            ),
        )

    def action(self, action_id: str) -> tuple[Action, str] | None:
        """The action and the account it belongs to."""
        found = self._actions("a.id = ?", action_id)
        return found[0] if found else None

    def last_actions(self, account_id: str, limit: int) -> list[Action]:
        """Every attempt to fix something, the newest first."""
        found = self._actions("s.account_id = ?", account_id)
        return [action for action, _ in reversed(found[-limit:])]

    def unfinished_actions(self, account_id: str) -> list[Action]:
        """Fixes that a stopped program left halfway."""
        found = self._actions(
            "s.account_id = ? AND a.status IN ('planned', 'backed_up', 'applied')", account_id
        )
        return [action for action, _ in found]

    def fixed_since(self, scan: Scan) -> dict[ProblemKey, Action]:
        """Fixes of this scan's problems that worked and were not undone."""
        found = self._actions("a.scan_id = ? AND a.status = 'verified'", scan.id)
        return {(a.rule_id, a.region, a.resource_id): a for a, _ in found}

    def action_with_backup(self, snapshot_id: str) -> tuple[Action, str] | None:
        found = self._actions("json_extract(a.undo_json, '$.backup') = ?", snapshot_id)
        return found[0] if len(found) == 1 else None

    def actions_on(self, account_id: str, region: str, resource_id: str) -> list[Action]:
        """Every attempt on one resource, the oldest first."""
        found = self._actions(
            "s.account_id = ? AND a.region = ? AND a.resource_id = ?",
            account_id,
            region,
            resource_id,
        )
        return [action for action, _ in found]

    def action_regions(self, account_id: str) -> set[str]:
        """Where fixes were made, which may be outside the regions in the settings."""
        return {action.region for action, _ in self._actions("s.account_id = ?", account_id)}

    def fixes_since(self, account_id: str, since: datetime) -> int:
        """Fixes that were sent to AWS. Refused attempts and undos do not count."""
        return len(
            self._actions(
                "s.account_id = ? AND json_extract(a.undo_json, '$.sent_at') > ?",
                account_id,
                time_text(since),
            )
        )

    def _actions(self, where: str, *values: str) -> list[tuple[Action, str]]:
        rows = self._db.execute(
            # S608: `where` is always a fixed text from this class.
            "SELECT a.*, s.account_id FROM actions a JOIN scans s ON s.id = a.scan_id"  # noqa: S608
            f" WHERE {where} ORDER BY a.created_at",
            values,
        )
        return [
            (
                Action(
                    id=r["id"],
                    scan_id=r["scan_id"],
                    rule_id=r["rule_id"],
                    region=r["region"],
                    resource_id=r["resource_id"],
                    fix=r["fix"],
                    status=r["status"],
                    actor=r["actor"],
                    undo=json.loads(r["undo_json"] or "{}"),
                    reason=r["reason"],
                    created_at=datetime.fromisoformat(r["created_at"]),
                ),
                r["account_id"],
            )
            for r in rows
        ]

    # Prices

    def cached_price(self, region: str, key: str, newer_than: datetime) -> Decimal | None:
        row = self._db.execute(
            "SELECT usd FROM prices WHERE region = ? AND key = ? AND fetched_at > ?",
            (region, key, time_text(newer_than)),
        ).fetchone()
        return Decimal(row["usd"]) if row else None

    def save_price(self, region: str, key: str, usd: Decimal, now: datetime) -> None:
        self._db.execute(
            "INSERT INTO prices VALUES (?, ?, ?, ?) ON CONFLICT DO UPDATE SET"
            " usd = excluded.usd, fetched_at = excluded.fetched_at",
            (region, key, str(usd), time_text(now)),
        )


def _finding_row(f: Finding) -> tuple[Any, ...]:
    evidence = {
        "title": f.title,
        "fix": f.fix,
        "facts": dict(f.facts),
        "measurements": dict(f.measurements),
    }
    savings = {unit: None if usd is None else str(usd) for unit, usd in f.savings.items()}
    return (
        *problem_key(f),
        None if f.monthly_usd is None else _micro(f.monthly_usd),
        f.basis,
        f.confidence,
        json.dumps(evidence),
        json.dumps(savings),
        f.fingerprint,
    )


def _finding(row: sqlite3.Row) -> Finding:
    return Finding(
        rule_id=row["rule_id"],
        region=row["region"],
        resource_id=row["resource_id"],
        savings=json.loads(row["savings_json"]),
        basis=row["basis"],
        confidence=row["confidence"],
        **json.loads(row["evidence_json"]),
    )
