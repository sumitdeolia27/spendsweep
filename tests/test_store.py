import re
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from spendsweep.engine import CheckRun, Scan, compare
from spendsweep.rules.base import Finding, Fix
from spendsweep.store import SCHEMA, Store, StoreError
from tests.fakes import NOW, REGION

ROOT = Path(__file__).parent.parent
DAY = timedelta(days=1)
KEY = ("NET-001", REGION, "eipalloc-1")


def address(name: str = "eipalloc-1", usd: str = "3.65") -> Finding:
    return Finding(
        rule_id="NET-001",
        region=REGION,
        resource_id=name,
        title="Elastic IP not in use",
        facts={"in_use": False},
        measurements={"note": "x"},
        savings={name: Decimal(usd)},
        fix=Fix.RELEASE_EIP,
    )


def make_scan(
    day: int, *findings: Finding, error: str | None = None, unknown: dict[str, str] | None = None
) -> Scan:
    return Scan(
        account_id="123456789012",
        regions=[REGION],
        started_at=NOW + day * DAY,
        checks=[
            CheckRun("NET-001", REGION, None if error else 5, unknown or {}, error),
            CheckRun("EBS-001", REGION, 0),
        ],
        findings=findings,
        price_source="test",
        lab=False,
        id=f"scan-{day}",
    )


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    with Store(tmp_path / "test.db") as opened:
        yield opened


def save(store: Store, scan: Scan) -> None:
    store.start_scan(scan.id, scan.account_id, scan.started_at, {})
    store.finish_scan(scan, scan.started_at)


def resolved_at(tmp_path: Path) -> str | None:
    db = sqlite3.connect(tmp_path / "test.db")
    try:
        (value,) = db.execute("SELECT resolved_at FROM lifecycle").fetchone()
    finally:
        db.close()
    assert value is None or isinstance(value, str)
    return value


def test_schema_is_the_one_in_the_spec() -> None:
    spec = (ROOT / "SPEC.md").read_text(encoding="utf-8")
    block = re.search(r"```sql\n(.*?)```", spec, re.DOTALL)
    assert block

    def columns(sql: str) -> dict[str, list[tuple[object, ...]]]:
        db = sqlite3.connect(":memory:")
        try:
            db.executescript(sql)
            names = [r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")]
            return {n: db.execute(f"PRAGMA table_info({n})").fetchall() for n in names}
        finally:
            db.close()

    assert columns(SCHEMA) == columns(block[1])


def test_saved_scan_comes_back_the_same(store: Store) -> None:
    scan = make_scan(0, address("b", "3.65"), address("a", "3.65"), unknown={"c": "no data"})
    save(store, scan)
    loaded = store.load_scan()
    assert loaded is not None
    assert {f.fingerprint for f in loaded.findings} == {f.fingerprint for f in scan.findings}
    assert loaded == replace(scan, findings=loaded.findings, notes=[])
    assert store.load_scan("nothing") is None


def test_unfinished_scan_is_never_shown(store: Store) -> None:
    store.start_scan("scan-0", "1", NOW, {})
    assert store.load_scan() is None


def test_problem_is_resolved_and_reopened(store: Store, tmp_path: Path) -> None:
    save(store, make_scan(0, address()))
    save(store, make_scan(1, address()))
    assert store.first_seen("123456789012") == {KEY: NOW}

    save(store, make_scan(2))
    assert resolved_at(tmp_path) is not None

    save(store, make_scan(3, address()))
    assert resolved_at(tmp_path) is None
    assert store.first_seen("123456789012") == {KEY: NOW + 3 * DAY}


@pytest.mark.parametrize(
    "scan",
    [
        make_scan(1, error="DescribeAddresses: permission denied"),
        make_scan(1, unknown={"eipalloc-1": "not enough data"}),
    ],
    ids=["check failed", "resource unknown"],
)
def test_problem_stays_open_when_nobody_could_look(
    store: Store, tmp_path: Path, scan: Scan
) -> None:
    save(store, make_scan(0, address()))
    save(store, scan)
    assert resolved_at(tmp_path) is None


def test_compare_counts_new_and_gone() -> None:
    change = compare(make_scan(0, address("a")), make_scan(1, address("b"), address("c")))
    assert change is not None
    assert (change.new, change.gone, change.usd, change.checks) == (2, 1, Decimal("3.65"), 2)


def test_failed_check_does_not_look_like_a_saving() -> None:
    change = compare(make_scan(0, address()), make_scan(1, error="denied"))
    assert change is not None
    assert (change.gone, change.usd, change.checks) == (0, Decimal(0), 1)


def test_status() -> None:
    assert make_scan(0).status == "complete"
    assert make_scan(0, error="x").status == "partial"
    everything = replace(make_scan(0), checks=[CheckRun("A", REGION, error="x")])
    assert everything.status == "failed"


def test_price_cache_expires(store: Store) -> None:
    store.save_price(REGION, "nat:hour", Decimal("0.056"), NOW)

    def cached(newer_than: datetime) -> Decimal | None:
        return store.cached_price(REGION, "nat:hour", newer_than)

    assert cached(NOW - DAY) == Decimal("0.056")
    assert cached(NOW) is None


def test_newer_database_is_refused(tmp_path: Path) -> None:
    db = sqlite3.connect(tmp_path / "new.db")
    db.execute("PRAGMA user_version = 99")
    db.close()
    with pytest.raises(StoreError, match="another version"):
        Store(tmp_path / "new.db")


def test_queries_run(store: Store, tmp_path: Path) -> None:
    save(store, make_scan(0, address()))
    save(store, make_scan(1, address(), address("b")))
    db = sqlite3.connect(tmp_path / "test.db")
    try:
        text = (ROOT / "docs" / "queries.sql").read_text(encoding="utf-8")
        text = re.sub(r"--.*", "", text)
        results = [db.execute(q).fetchall() for q in text.split(";") if q.strip()]
    finally:
        db.close()
    assert len(results) == 5
    assert results[2] == [("scan-1", (NOW + DAY).isoformat(timespec="microseconds"), 3.65)]
