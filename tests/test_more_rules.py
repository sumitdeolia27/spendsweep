from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from spendsweep.config import Thresholds
from spendsweep.engine import add_up
from spendsweep.inventory import (
    Address,
    Instance,
    InstanceUsage,
    LoadBalancer,
    NatGateway,
    NatTraffic,
    Snapshot,
)
from spendsweep.prices import built_in_prices
from spendsweep.report import money
from spendsweep.rules import ALL_RULES, Rule
from spendsweep.rules.base import Finding, Fix, RuleResult
from tests.fakes import NOW, REGION, FakeInventory, volume

SECOND = timedelta(seconds=1)
OLD = NOW - timedelta(days=400)
POINTS = 336  # one per hour for 14 days
RULES = {rule.id: rule for rule in ALL_RULES}


def run(rule_id: str, inv: FakeInventory) -> RuleResult:
    return RULES[rule_id].run(inv, Thresholds(), built_in_prices(), NOW)


def only(result: RuleResult) -> Finding:
    (finding,) = result.findings
    return finding


def dollars(finding: Finding) -> str:
    assert finding.monthly_usd is not None
    return money(finding.monthly_usd)


SNAPSHOT = Snapshot(
    id="snap-1", region=REGION, state="completed", size_gb=100, volume_id="vol-gone", created_at=OLD
)
SERVER = Instance(id="i-1", region=REGION, state="running", type="t3.micro", launched_at=OLD)
STOPPED = replace(SERVER, state="stopped", state_reason="User initiated (2026-01-01 10:00:00 GMT)")
ADDRESS = Address(id="eipalloc-1", region=REGION, public_ip="203.0.113.1")
NAT = NatGateway(id="nat-1", region=REGION, state="available", created_at=OLD)
BALANCER = LoadBalancer(id="lb", region=REGION, arn="arn:lb", type="application", created_at=OLD)
QUIET = InstanceUsage(POINTS, 1.2, POINTS, 1_000_000)


@pytest.mark.parametrize("rule", ALL_RULES, ids=lambda rule: str(rule.id))
def test_ignored_resources_are_skipped(rule: Rule) -> None:
    tags = {"spendsweep-ignore": "true"}
    inv = FakeInventory(
        [volume(100, "gp2", tags=tags)],
        snaps=[replace(SNAPSHOT, tags=tags)],
        servers=[replace(SERVER, tags=tags), replace(STOPPED, tags=tags)],
        ips=[replace(ADDRESS, tags=tags)],
        nats=[replace(NAT, tags=tags)],
        balancers=[replace(BALANCER, tags=tags)],
        usage=QUIET,
        traffic=NatTraffic(POINTS, 0),
    )
    result = rule.run(inv, Thresholds(), built_in_prices(), NOW)
    assert (result.examined, list(result.findings), dict(result.unknown)) == (0, [], {})


# EBS-003


def test_snapshot_saving_is_only_an_upper_limit() -> None:
    finding = only(run("EBS-003", FakeInventory(snaps=[SNAPSHOT])))
    assert (dollars(finding), finding.basis, finding.fix) == ("5.00", "upper_bound", None)


@pytest.mark.parametrize(
    ("extra", "flagged"), [(-SECOND, False), (0 * SECOND, True), (SECOND, True)]
)
def test_snapshot_age(extra: timedelta, flagged: bool) -> None:
    young = replace(SNAPSHOT, created_at=NOW - timedelta(days=90) - extra)
    assert bool(run("EBS-003", FakeInventory(snaps=[young])).findings) is flagged


def test_snapshot_is_kept_while_something_needs_it() -> None:
    disk = volume(volume_id="vol-gone")
    assert not run("EBS-003", FakeInventory([disk], snaps=[SNAPSHOT])).findings
    in_image = FakeInventory(snaps=[SNAPSHOT], in_images=frozenset({"snap-1"}))
    assert not run("EBS-003", in_image).findings


@pytest.mark.parametrize(
    ("tags", "flagged"),
    [
        ({"aws:dlm:lifecycle-policy-id": "policy-1"}, False),
        ({"aws:backup:source-resource": "x"}, False),
        ({"spendsweep-backup-of": "vol-1", "spendsweep-expires": "2026-12-30"}, False),
        ({"spendsweep-backup-of": "vol-1", "spendsweep-expires": "2026-12-29"}, False),
        ({"spendsweep-backup-of": "vol-1", "spendsweep-expires": "2026-12-28"}, True),
        ({"spendsweep-backup-of": "vol-1"}, False),
    ],
)
def test_snapshots_with_an_owner(tags: dict[str, str], flagged: bool) -> None:
    result = run("EBS-003", FakeInventory(snaps=[replace(SNAPSHOT, tags=tags)]))
    assert bool(result.findings) is flagged


def test_copied_snapshot_has_low_confidence() -> None:
    copy = replace(SNAPSHOT, copied=True, volume_id="vol-ffffffff")
    finding = only(run("EBS-003", FakeInventory(snaps=[copy])))
    assert finding.confidence == "low"
    assert add_up([finding]).usd == 0


# EC2-001


def test_stopped_server_pays_for_disk_and_address() -> None:
    inv = FakeInventory(
        [volume(8, state="in-use")],
        servers=[replace(STOPPED, volume_ids=["vol-1"])],
        ips=[replace(ADDRESS, association_id="eipassoc-1", instance_id="i-1")],
    )
    assert dollars(only(run("EC2-001", inv))) == "4.38"
    assert not run("NET-001", inv).findings


def test_gp2_disk_of_a_stopped_server_is_counted_once() -> None:
    disks = [
        volume(8, state="in-use", volume_id="vol-a"),
        volume(10, "gp2", state="in-use", volume_id="vol-b"),
    ]
    inv = FakeInventory(disks, servers=[replace(STOPPED, volume_ids=["vol-a", "vol-b"])])
    findings = [*run("EC2-001", inv).findings, *run("EBS-002", inv).findings]
    assert len(findings) == 2
    assert money(add_up(findings).usd) == "1.87"


@pytest.mark.parametrize(
    ("stopped", "flagged"),
    [("2026-11-29 12:00:01", False), ("2026-11-29 12:00:00", True), ("2026-11-29 11:59:59", True)],
)
@pytest.mark.parametrize("zone", ["GMT", "UTC"])
def test_stop_date(stopped: str, flagged: bool, zone: str) -> None:
    server = replace(
        STOPPED, state_reason=f"User initiated ({stopped} {zone})", volume_ids=["vol-1"]
    )
    inv = FakeInventory([volume(8, state="in-use")], servers=[server])
    assert bool(run("EC2-001", inv).findings) is flagged


def test_unknown_stop_date_has_low_confidence() -> None:
    server = replace(STOPPED, state_reason="", volume_ids=["vol-1"])
    finding = only(run("EC2-001", FakeInventory([volume(8, state="in-use")], servers=[server])))
    assert finding.confidence == "low"
    assert finding.measurements["stopped_days"] == "unknown"


# EC2-002


def idle(
    server: Instance = SERVER, usage: InstanceUsage = QUIET, **more: bool | None
) -> RuleResult:
    store = more.get("instance_store", False)
    return run("EC2-002", FakeInventory(servers=[server], usage=usage, instance_store=store))


def test_idle_server_saves_compute_only() -> None:
    finding = only(idle())
    assert (dollars(finding), finding.fix) == ("8.18", Fix.STOP_INSTANCE)
    assert "peak_cpu_percent" not in finding.facts


@pytest.mark.parametrize(("cpu", "flagged"), [(4.9, True), (5.0, False), (5.1, False)])
def test_idle_cpu(cpu: float, flagged: bool) -> None:
    assert bool(idle(usage=replace(QUIET, cpu_peak=cpu)).findings) is flagged


@pytest.mark.parametrize(("mb", "flagged"), [(69, True), (70, False), (71, False)])
def test_idle_network_is_per_day(mb: int, flagged: bool) -> None:
    # 14 days at 5 MB a day is 70 MB
    assert bool(idle(usage=replace(QUIET, network_bytes=mb * 1_000_000)).findings) is flagged


@pytest.mark.parametrize(("points", "known"), [(302, False), (303, True), (336, True)])
def test_too_few_points_is_unknown_not_idle(points: int, known: bool) -> None:
    for usage in (replace(QUIET, cpu_points=points), replace(QUIET, network_points=points)):
        result = idle(usage=usage)
        assert bool(result.findings) is known
        assert dict(result.unknown) == ({} if known else {"i-1": "not enough data"})


@pytest.mark.parametrize(
    "server",
    [
        replace(SERVER, tags={"aws:autoscaling:groupName": "web"}),
        replace(SERVER, spot=True),
        replace(SERVER, ebs_root=False),
    ],
)
def test_servers_that_must_not_be_stopped(server: Instance) -> None:
    assert only(idle(server)).fix is None


@pytest.mark.parametrize("answer", [True, None])
def test_no_stop_when_instance_store_is_present_or_unknown(answer: bool | None) -> None:
    assert only(idle(instance_store=answer)).fix is None


@pytest.mark.parametrize(
    "server",
    [
        replace(SERVER, linux=False),
        replace(SERVER, shared_tenancy=False),
        replace(SERVER, spot=True),
        replace(SERVER, type="m7i.large"),
    ],
)
def test_no_price_is_better_than_a_wrong_one(server: Instance) -> None:
    assert only(idle(server)).monthly_usd is None


# NET-001


def test_unused_address() -> None:
    finding = only(run("NET-001", FakeInventory(ips=[ADDRESS])))
    assert (dollars(finding), finding.fix) == ("3.65", Fix.RELEASE_EIP)
    used = replace(ADDRESS, association_id="eipassoc-1")
    assert not run("NET-001", FakeInventory(ips=[used])).findings


# NET-002


def test_nat_with_real_zeros() -> None:
    finding = only(run("NET-002", FakeInventory(nats=[NAT], traffic=NatTraffic(POINTS, 0))))
    assert (dollars(finding), finding.fix) == ("40.88", None)


@pytest.mark.parametrize(
    ("traffic", "why"),
    [(NatTraffic(0, 0), "no traffic data"), (NatTraffic(302, 0), "not enough data")],
)
def test_nat_without_data_is_unknown(traffic: NatTraffic, why: str) -> None:
    result = run("NET-002", FakeInventory(nats=[NAT], traffic=traffic))
    assert not result.findings
    assert result.unknown == {"nat-1": why}


def test_nat_with_any_traffic_is_fine_even_with_little_data() -> None:
    result = run("NET-002", FakeInventory(nats=[NAT], traffic=NatTraffic(1, 1)))
    assert (list(result.findings), dict(result.unknown)) == ([], {})


def test_regional_nat_has_no_price() -> None:
    inv = FakeInventory(nats=[replace(NAT, regional=True)], traffic=NatTraffic(POINTS, 0))
    assert only(run("NET-002", inv)).monthly_usd is None


# NET-003


def test_empty_load_balancer() -> None:
    finding = only(run("NET-003", FakeInventory(balancers=[BALANCER])))
    assert (dollars(finding), finding.fix) == ("17.45", None)


def test_load_balancer_with_targets_or_redirect_is_fine() -> None:
    assert not run("NET-003", FakeInventory(balancers=[BALANCER], targets=True)).findings
    assert not run("NET-003", FakeInventory(balancers=[BALANCER], redirects=True)).findings


@pytest.mark.parametrize(
    ("created", "flagged"),
    [
        (NOW - timedelta(days=7) + SECOND, False),
        (NOW - timedelta(days=7), True),
        (NOW - timedelta(days=7) - SECOND, True),
    ],
)
def test_load_balancer_age(created: datetime, flagged: bool) -> None:
    inv = FakeInventory(balancers=[replace(BALANCER, created_at=created)])
    assert bool(run("NET-003", inv).findings) is flagged


def test_network_load_balancer_has_no_price() -> None:
    inv = FakeInventory(balancers=[replace(BALANCER, type="network")])
    assert only(run("NET-003", inv)).monthly_usd is None


def test_totals_use_exact_money() -> None:
    inv = FakeInventory(ips=[ADDRESS], balancers=[BALANCER])
    findings = [*run("NET-001", inv).findings, *run("NET-003", inv).findings]
    assert add_up(findings).usd == Decimal("21.097")
