"""The Terraform plan check. Terraform itself wrote the plans in tests/plans/."""

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner, Result

from spendsweep.cli import app
from spendsweep.plan import FREE, PlanError, Review, as_table, review
from spendsweep.prices import built_in_prices

PLANS = Path(__file__).parent / "plans"
CREATE = PLANS / "create.json"
CHANGE = PLANS / "change.json"
IN_MODULE = 'module.m["a]b"].aws_ebs_volume.v[0]'


def _run(*args: str, stdin: bytes | None = None) -> Result:
    return CliRunner().invoke(app, ["plan", *args], input=stdin)


def _review(data: Any, *tags: str) -> Review:
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    return review(raw, tags, built_in_prices())


def _found(result: Review, rule: str) -> set[str]:
    return {p.address for p in result.problems if p.id == rule}


def _costs(result: Review) -> dict[str, Decimal]:
    return {c.address: c.monthly_usd for c in result.costs}


def _plan(
    kind: str,
    after: dict[str, Any] | None,
    *,
    before: dict[str, Any] | None = None,
    actions: tuple[str, ...] = ("create",),
    unknown: dict[str, Any] | None = None,
    code: dict[str, Any] | None = None,
    provider: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """A plan with one resource."""
    return {
        "format_version": "1.2",
        "planned_values": {},
        "variables": {"where": {"value": "ap-south-1"}},
        "resource_changes": [
            {
                "address": f"{kind}.x",
                "mode": "managed",
                "type": kind,
                "name": "x",
                "change": {
                    "actions": list(actions),
                    "before": before,
                    "after": after,
                    "after_unknown": unknown or {},
                },
            }
        ],
        "configuration": {
            "provider_config": {"aws": {"name": "aws", "expressions": provider or {}}},
            "root_module": {
                "resources": [{"type": kind, "name": "x", "expressions": code or {}}],
            },
        },
    }


def _disk(**settings: Any) -> dict[str, Any]:
    tags = {"tags": {"a": "b"}, "tags_all": {"a": "b"}}
    return {"region": "ap-south-1", "type": "gp2", "size": 100, **tags, **settings}


# Plans from Terraform


def test_new_resources() -> None:
    result = _review(CREATE.read_bytes())
    # The gp2 disk in the module has 200 GB: gp3 of the same speed is not cheaper.
    assert _found(result, "PLAN-001") == {"aws_ebs_volume.no_type", "aws_instance.blocks"}
    assert _found(result, "PLAN-002") == {
        "aws_ebs_volume.no_type",
        "aws_eip.a",
        "aws_instance.plain",
        "aws_lb.l",
        "aws_nat_gateway.n",
        IN_MODULE,
    }
    assert _costs(result) == {
        "aws_instance.blocks": Decimal("83.08"),  # server 73.73, disk 5.70, address 3.65
        "aws_nat_gateway.n": Decimal("40.88"),
        IN_MODULE: Decimal("22.8"),
        "aws_lb.l": Decimal("17.447"),
        "aws_instance.plain": Decimal("8.176"),
        "aws_eip.a": Decimal("3.65"),
        "aws_ebs_volume.no_type": Decimal("1.14"),
        "aws_ebs_volume.gp3": Decimal("0.912"),
    }
    assert result.unpriced == {
        "aws_instance.blocks": "first disk: volume_type is not set; "
        "disk /dev/sd1: iops is not set, or not known yet",
        "aws_instance.plain": "root_block_device is not set",
    }
    assert result.unjudged == {"aws_instance.blocks": "its tags are not known yet"}


def test_changed_and_deleted_resources() -> None:
    result = _review(CHANGE.read_bytes())
    # old_gp2_grows was gp2 and untagged before this plan, so that is for `scan`.
    assert _found(result, "PLAN-001") == {"aws_ebs_volume.becomes_gp2"}
    assert _found(result, "PLAN-002") == {"aws_ebs_volume.loses_tags", "aws_eip.empty_tags[0]"}
    # `moves` is replaced by the same disk in another zone, `only_tags` has no price but stays.
    assert _costs(result) == {
        "aws_ebs_volume.goes[0]": Decimal("-91.2"),
        "aws_eip.empty_tags[0]": Decimal("3.65"),
        "aws_ebs_volume.becomes_gp2": Decimal("2.28"),
        "aws_ebs_volume.becomes_gp3": Decimal("-2.28"),
        "aws_ebs_volume.old_gp2_grows": Decimal("1.14"),
    }
    assert result.total == Decimal("-86.41")
    assert not result.unpriced


def test_required_tags() -> None:
    result = _review(CHANGE.read_bytes(), "owner", "team")
    texts = {p.address: p.text for p in result.problems if p.id == "PLAN-002"}
    assert texts == {
        "aws_ebs_volume.loses_tags": "no owner tag",  # it had no team tag before either
        "aws_eip.empty_tags[0]": "no owner tag, no team tag",
    }


# Single cases


@pytest.mark.parametrize(("size", "problem"), [(170, True), (171, False), (200, False)])
def test_gp2_is_a_problem_only_if_gp3_is_cheaper(size: int, problem: bool) -> None:
    result = _review(_plan("aws_ebs_volume", _disk(size=size)))
    assert bool(_found(result, "PLAN-001")) is problem


def test_ignore_tag_hides_the_problem_but_not_the_cost() -> None:
    tags = {"spendsweep-ignore": "true"}
    result = _review(_plan("aws_ebs_volume", _disk(tags=tags, tags_all=tags)))
    assert (list(result.problems), result.total) == ([], Decimal("11.4"))


def test_a_type_that_is_written_but_not_known_yet_is_not_guessed() -> None:
    after = _disk()
    del after["type"]
    code = {"type": {"references": ["x.y"]}, "size": {}}
    result = _review(_plan("aws_ebs_volume", after, unknown={"type": True}, code=code))
    assert not result.problems
    assert result.total == 0
    assert result.unpriced == {"aws_ebs_volume.x": "disk: type is not known yet"}


@pytest.mark.parametrize(
    ("kind", "after", "why"),
    [
        ("aws_db_instance", {}, "this type is not priced"),
        ("aws_ebs_volume", _disk(type="io2"), "no price for a io2 disk in ap-south-1"),
        ("aws_ebs_volume", _disk(region="eu-west-1"), "no price for a gp2 disk in eu-west-1"),
        ("aws_ebs_volume", _disk(region=None), "the plan does not show its region"),
        ("aws_ebs_volume", _disk(size=None), "disk: size is not set"),
        ("aws_lb", {"load_balancer_type": "network"}, "only application load balancers are priced"),
        ("aws_nat_gateway", {"availability_mode": "regional"}, "only zonal NAT gateways"),
        ("aws_instance", {"launch_template": [{}]}, "its launch template decides what it is"),
        ("aws_instance", {"instance_type": "z9.huge"}, "no price for ec2:z9.huge"),
        ("aws_instance", {"tenancy": "dedicated"}, "dedicated hardware is not priced"),
        ("aws_instance", {"instance_market_options": [{}]}, "Spot prices change all the time"),
    ],
)
def test_an_unknown_price_is_never_zero(kind: str, after: dict[str, Any], why: str) -> None:
    result = _review(_plan(kind, {"region": "ap-south-1", **after}))
    assert why in result.unpriced[f"{kind}.x"]
    assert "for what could be priced" in as_table(result)


@pytest.mark.parametrize("kind", ["aws_vpc", "aws_iam_role", "random_id", "null_resource"])
def test_free_types_are_silent(kind: str) -> None:
    result = _review(_plan(kind, {}))
    assert not result.unpriced
    assert all(name.startswith("aws_") for name in FREE)


@pytest.mark.parametrize(
    "provider",
    [
        {"region": {"constant_value": "ap-south-1"}},
        {"region": {"references": ["var.where"]}},
    ],
)
def test_region_from_an_older_provider(provider: dict[str, Any]) -> None:
    result = _review(_plan("aws_eip", {"domain": "vpc"}, provider=provider))
    assert result.total == Decimal("3.65")


def test_default_tags_that_are_not_known_yet() -> None:
    plan = _plan(
        "aws_eip", {"tags": None}, unknown={"tags_all": True}, provider={"default_tags": 1}
    )
    result = _review(plan)
    assert (list(result.problems), list(result.unjudged)) == ([], ["aws_eip.x"])


def test_forgetting_a_resource_saves_nothing() -> None:
    result = _review(_plan("aws_ebs_volume", None, before=_disk(), actions=("forget",)))
    assert not result.costs


def test_data_sources_are_skipped() -> None:
    plan = _plan("aws_ebs_volume", _disk())
    plan["resource_changes"][0]["mode"] = "data"
    assert not _review(plan).costs


# Files that cannot be checked


@pytest.mark.parametrize(
    ("data", "why"),
    [
        (b"PK\x03\x04\xff\xfe", "not JSON"),
        (b"[" * 200_000, "not JSON"),
        (b"[]", "not a Terraform plan"),
        (b'{"format_version": "1.0", "values": {}}', "not a Terraform plan"),
        (b'{"format_version": "2.0", "planned_values": {}}', "format 2.0"),
        (b'{"format_version": "1.2", "planned_values": {}, "errored": true}', "stopped"),
    ],
)
def test_not_a_plan(data: bytes, why: str, tmp_path: Path) -> None:
    file = tmp_path / "plan.json"
    file.write_bytes(data)
    result = _run(str(file))
    assert result.exit_code == 2
    assert why in result.output


def test_unexpected_shape_is_an_error_without_values() -> None:
    plan = _plan("aws_instance", {"region": "ap-south-1", "root_block_device": ["hunter2"]})
    with pytest.raises(PlanError) as error:
        _review(plan)
    assert "hunter2" not in str(error.value)


# The command


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ([], 1),
        (["--fail-over", "50"], 3),  # wins over 1
        (["--fail-over", "50", "--allow-unpriced"], 1),
    ],
)
def test_exit_codes(options: list[str], code: int) -> None:
    assert _run(str(CREATE), *options).exit_code == code


@pytest.mark.parametrize(("limit", "code"), [("9.11", 1), ("9.12", 0), ("9.13", 0)])
def test_the_limit(limit: str, code: int, tmp_path: Path) -> None:
    file = tmp_path / "plan.json"
    file.write_text(json.dumps(_plan("aws_ebs_volume", _disk(type="gp3"))), encoding="utf-8")
    assert _run(str(file), "--fail-over", limit).exit_code == code


@pytest.mark.parametrize(("action", "code"), [("create", 3), ("delete", 0)])
def test_only_something_new_can_block_the_limit(action: str, code: int, tmp_path: Path) -> None:
    database = {"region": "ap-south-1"}
    before, after = (None, database) if action == "create" else (database, None)
    plan = _plan("aws_db_instance", after, before=before, actions=(action,))
    file = tmp_path / "plan.json"
    file.write_text(json.dumps(plan), encoding="utf-8")
    result = _run(str(file), "--fail-over", "0")
    assert result.exit_code == code
    assert "No full price: aws_db_instance.x" in result.output


def test_powershell_file_and_standard_input(tmp_path: Path) -> None:
    file = tmp_path / "plan.json"
    file.write_text(CHANGE.read_text(encoding="utf-8"), encoding="utf-16")
    expected = _run(str(CHANGE)).output
    assert "$86.41 a month less" in expected
    assert _run(str(file)).output == expected
    assert _run("-", stdin=CHANGE.read_bytes()).output == expected


def test_missing_file() -> None:
    assert _run("nowhere.json").exit_code == 2


def test_json_report() -> None:
    document = json.loads(_run(str(CHANGE), "--format", "json").output)
    assert document["total_monthly_usd"] == "-86.4100"
    assert document["problems"][0]["id"] == "PLAN-001"


def test_other_values_of_the_plan_are_never_shown() -> None:
    plan = _plan("aws_db_instance", {"password": "hunter2", "region": "ap-south-1"})
    plan["resource_changes"][0]["address"] = "aws_db_instance.x\n::error::"
    text = as_table(_review(plan))
    assert "hunter2" not in text
    assert "\n::error" not in text


def test_a_plan_that_leaves_something_out_says_so() -> None:
    plan = {**_plan("aws_ebs_volume", _disk(type="gp3")), "complete": False}
    text = as_table(_review(plan))
    assert "Terraform left something out of this plan" in text
    assert _run(str(CREATE)).output.count("left something out") == 0


# scripts/plan-test.sh, which CI trusts. It must not take a crash for a refusal.

ROOT = Path(__file__).parent.parent
CAREFUL, WASTEFUL = PLANS / "example-careful.json", PLANS / "example-wasteful.json"
REAL = 'while [[ "$1" != spendsweep ]]; do shift; done; shift; exec "$SPENDSWEEP" "$@"'


def _plan_test(tmp_path: Path, careful: Path, wasteful: Path, uv: str = REAL) -> tuple[int, str]:
    """Runs it with `uv` replaced, so that it needs no network."""
    fake = tmp_path / "bin" / "uv"
    fake.parent.mkdir()
    fake.write_text(f"#!/usr/bin/env bash\n{uv}\n", encoding="utf-8")
    fake.chmod(0o755)
    program = Path(sys.executable).parent / "spendsweep"
    done = subprocess.run(  # noqa: S603 - our own script
        ["/usr/bin/env", "bash", str(ROOT / "scripts/plan-test.sh"), str(careful), str(wasteful)],
        env={
            **os.environ,
            "PATH": f"{fake.parent}:{os.environ['PATH']}",
            "SPENDSWEEP": str(program),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout + done.stderr


def test_the_example_plans_give_the_promised_answers(tmp_path: Path) -> None:
    assert _plan_test(tmp_path, CAREFUL, WASTEFUL) == (0, "plan-test: OK\n")


@pytest.mark.parametrize(
    ("content", "code"),
    [(b"{", 2), (b'{"format_version": "1.2", "planned_values": {}, "errored": true}', 2)],
)
def test_a_broken_plan_is_no_proof(tmp_path: Path, content: bytes, code: int) -> None:
    broken = tmp_path / "broken.json"
    broken.write_bytes(content)
    result = _plan_test(tmp_path, CAREFUL, broken)
    assert (result[0], f"gave exit code {code}, not 1" in result[1]) == (1, True)


def test_a_crash_is_no_proof(tmp_path: Path) -> None:
    """Python also ends with 1 after a crash, so the exit code alone proves nothing."""
    crash = 'if [[ "$*" == *wasteful* ]]; then echo Traceback; exit 1; fi; ' + REAL
    code, text = _plan_test(tmp_path, CAREFUL, WASTEFUL, crash)
    assert (code, "no line starts with '5 problems" in text) == (1, True)


def test_a_refusal_for_the_cost_alone_is_no_proof(tmp_path: Path) -> None:
    plan = json.loads(CAREFUL.read_text(encoding="utf-8"))
    for resource in plan["resource_changes"]:
        if resource["type"] == "aws_instance":
            resource["change"]["after"]["instance_type"] = "m5.xlarge"
    costly = tmp_path / "costly.json"
    costly.write_text(json.dumps(plan), encoding="utf-8")
    assert _run(str(costly), "--fail-over", "50").exit_code == 1
    assert "no line starts with" in _plan_test(tmp_path, CAREFUL, costly)[1]


def test_a_missing_setup_is_no_proof(tmp_path: Path) -> None:
    code, text = _plan_test(tmp_path, CAREFUL, WASTEFUL, "echo no uv >&2; exit 127")
    assert (code, "gave exit code 127, not 0" in text) == (1, True)
