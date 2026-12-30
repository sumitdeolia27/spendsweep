"""Checks a Terraform plan before anything is built. Never contacts AWS (SPEC.md section 13.1)."""

import json
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ValidationError

from spendsweep.prices import GP3_FREE_IOPS, GP3_FREE_MIBPS, PriceBook
from spendsweep.report import money
from spendsweep.rules.ebs_gp2 import matching_gp3

HOW_TO = (
    "Make one with `terraform plan -out=tfplan`, then `terraform show -json tfplan > plan.json`"
)
NOT_COUNTED = (
    "Not counted: traffic, requests, public addresses that AWS assigns itself, "
    "and extra disks in a server's image."
)

# AWS asks nothing for these. A type that is on no list is reported as not priced.
FREE = frozenset(
    f"aws_{name}"
    for name in (
        "default_network_acl",
        "default_route_table",
        "default_security_group",
        "ec2_instance_connect_endpoint",
        "ec2_instance_state",
        "eip_association",
        "iam_group",
        "iam_instance_profile",
        "iam_openid_connect_provider",
        "iam_policy",
        "iam_role",
        "iam_role_policy",
        "iam_role_policy_attachment",
        "iam_user",
        "internet_gateway",
        "key_pair",
        "launch_template",
        "lb_listener",
        "lb_listener_rule",
        "lb_target_group",
        "lb_target_group_attachment",
        "network_acl",
        "network_acl_rule",
        "network_interface",
        "network_interface_attachment",
        "placement_group",
        "route",
        "route_table",
        "route_table_association",
        "security_group",
        "security_group_rule",
        "subnet",
        "volume_attachment",
        "vpc",
        "vpc_dhcp_options",
        "vpc_security_group_egress_rule",
        "vpc_security_group_ingress_rule",
    )
)
NOT_CLOUD = ("local_", "null_", "random_", "terraform_data", "time_", "tls_")


class PlanError(Exception):
    """This is not a plan that can be checked."""


class _UnclearError(Exception):
    """The plan does not show something that the price depends on."""


# Reading the file


class _Change(BaseModel):
    actions: list[str]
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    after_unknown: dict[str, Any] | bool = False


class _Resource(BaseModel):
    address: str
    module_address: str = ""
    mode: str
    type: str
    name: str
    change: _Change


class _File(BaseModel):
    format_version: str
    planned_values: dict[str, Any]  # a saved state does not have it
    errored: bool = False
    complete: bool = True
    resource_changes: list[_Resource] = []
    configuration: dict[str, Any] = {}
    variables: dict[str, dict[str, Any]] = {}


def _read(data: bytes) -> _File:
    try:
        document = json.loads(data, parse_float=Decimal)  # also reads PowerShell's UTF-16
    except (ValueError, RecursionError):
        raise PlanError(f"this is not JSON. {HOW_TO}") from None
    try:
        plan = _File.model_validate(document)
    except ValidationError:  # its message would show values from the plan
        raise PlanError(f"this is not a Terraform plan. {HOW_TO}") from None
    if plan.format_version.split(".")[0] != "1":
        raise PlanError(f"plan format {_printable(plan.format_version)} is not supported, only 1.x")
    if plan.errored:
        raise PlanError("Terraform stopped before this plan was finished. Fix its error first")
    return plan


def _printable(text: str) -> str:
    return "".join(c if c.isprintable() else "?" for c in text)


# What a resource is made of


@dataclass(frozen=True)
class _Disk:
    name: str
    region: str
    type: str
    size_gb: int
    iops: int | None
    mibps: int | None
    by_default: bool = field(default=False, compare=False)  # nobody chose the type

    def price(self, prices: PriceBook) -> Decimal | None:
        return prices.disk_month(self.region, self.type, self.size_gb, self.iops, self.mibps)

    @property
    def no_price(self) -> str:
        return f"no price for a {self.type} disk in {self.region}"


@dataclass(frozen=True)
class _Hourly:
    region: str
    key: str

    def price(self, prices: PriceBook) -> Decimal | None:
        return prices.hourly_month(self.region, self.key)

    @property
    def no_price(self) -> str:
        return f"no price for {self.key.removesuffix(':hour')} in {self.region}"


@dataclass(frozen=True)
class _Unclear:
    why: str


_Part = _Disk | _Hourly | _Unclear


@dataclass(frozen=True)
class _Block:
    """The settings of a resource, or of a block inside it, before or after the change."""

    values: Mapping[str, Any]
    unknown: Mapping[str, Any]
    written: frozenset[str] | None  # the settings that the code mentions; None: cannot tell

    def left_out(self, name: str) -> bool:
        return (
            self.unknown.get(name) is True and self.written is not None and name not in self.written
        )

    def read(self, name: str, default: Any = None) -> Any:
        if self.left_out(name):
            if default is None:
                raise _UnclearError(f"{name} is not set")
            return default
        if self.unknown.get(name) is True:
            raise _UnclearError(
                f"{name} is not set, or not known yet"
                if self.written is None
                else f"{name} is not known yet"
            )
        value = self.values.get(name)
        return default if value is None or value == "" else value

    def number(self, name: str, default: int | None = None) -> int:
        value = self.read(name, default)
        if type(value) is not int:
            raise _UnclearError(f"{name} is not set")
        return value


def _blocks(resource: _Block, name: str, code: Mapping[str, Any] | None) -> list[_Block]:
    """The blocks of one kind, such as every ebs_block_device of a server."""
    if resource.unknown.get(name) is True:
        if resource.left_out(name):
            return []
        raise _UnclearError(f"{name} is not known yet")
    values = resource.values.get(name) or []
    unknown = resource.unknown.get(name) or []
    # Terraform sorts some blocks, so they cannot be matched one by one with the code. A setting
    # counts as written if any of them has it. A `dynamic` block is not shown in the code at all.
    in_code = (code or {}).get(name)
    written = frozenset(key for block in in_code for key in block) if in_code else None
    return [
        _Block(block, unknown[i] if i < len(unknown) else {}, written)
        for i, block in enumerate(values)
    ]


def _region(resource: _Block, provider_region: str | None) -> str:
    region = resource.values.get("region")
    if region:
        return str(region)
    zone = re.fullmatch(
        r"([a-z]{2}(?:-[a-z]+)+-\d)[a-z]", str(resource.values.get("availability_zone"))
    )
    found = zone[1] if zone else provider_region
    if found is None:
        raise _UnclearError("the plan does not show its region")
    return found


def _disk(block: _Block, region: str, name: str, prefix: str, default_type: str | None) -> _Disk:
    try:
        kind = block.read(f"{prefix}type", default_type)
        if kind is None:
            raise _UnclearError(f"{prefix}type is not set")
        gp3 = kind == "gp3"
        return _Disk(
            name=name,
            region=region,
            type=str(kind),
            size_gb=block.number(f"{prefix}size"),
            iops=block.number("iops", GP3_FREE_IOPS) if gp3 else None,
            mibps=block.number("throughput", GP3_FREE_MIBPS) if gp3 else None,
            by_default=block.left_out(f"{prefix}type"),
        )
    except _UnclearError as error:
        raise _UnclearError(f"{name}: {error}") from None


_Makers = Iterator[Callable[[], _Part]]


def _server(resource: _Block, region: str, code: Mapping[str, Any] | None) -> _Makers:
    def server() -> _Part:
        if resource.read("tenancy", "default") != "default":
            raise _UnclearError("dedicated hardware is not priced")
        if resource.read("instance_market_options", []):
            raise _UnclearError("Spot prices change all the time")
        return _Hourly(region, f"ec2:{resource.read('instance_type')}:hour")

    def root() -> _Part:
        found = _blocks(resource, "root_block_device", code)
        if not found:
            raise _UnclearError("root_block_device is not set")
        return _disk(found[0], region, "first disk", "volume_", None)

    yield server
    yield root
    try:
        more = _blocks(resource, "ebs_block_device", code)
    except _UnclearError as error:
        more, why = [], str(error)
        yield lambda: _Unclear(why)
    for block in more:
        name = f"disk {_printable(str(block.values.get('device_name')))}"
        yield lambda block=block, name=name: _disk(block, region, name, "volume_", None)  # type: ignore[misc]
    if resource.values.get("associate_public_ip_address") is True:
        yield lambda: _Hourly(region, "ipv4:hour")


def _parts(
    kind: str, resource: _Block, code: Mapping[str, Any] | None, provider_region: str | None
) -> list[_Part]:
    """Everything that costs money in one resource, in the order it is shown."""
    if kind in FREE or kind.startswith(NOT_CLOUD):
        return []
    try:
        region = _region(resource, provider_region)
    except _UnclearError as error:
        return [_Unclear(str(error))]

    def load_balancer() -> _Part:
        if resource.read("load_balancer_type", "application") != "application":
            raise _UnclearError("only application load balancers are priced")
        return _Hourly(region, "alb:hour")

    def nat_gateway() -> _Part:
        if resource.read("availability_mode", "zonal") != "zonal":
            raise _UnclearError("only zonal NAT gateways are priced")
        return _Hourly(region, "nat:hour")

    if kind == "aws_instance" and resource.values.get("launch_template"):
        return [_Unclear("its launch template decides what it is")]
    makers: list[Callable[[], _Part]]
    match kind:
        case "aws_instance":
            makers = list(_server(resource, region, code))
        case "aws_ebs_volume":
            makers = [lambda: _disk(resource, region, "disk", "", "gp2")]
        case "aws_eip":
            makers = [lambda: _Hourly(region, "ipv4:hour")]
        case "aws_nat_gateway":
            makers = [nat_gateway]
        case "aws_lb" | "aws_alb":
            makers = [load_balancer]
        case _:
            return [_Unclear("this type is not priced")]
    parts: list[_Part] = []
    for make in makers:
        try:
            parts.append(make())
        except _UnclearError as error:
            parts.append(_Unclear(str(error)))
    return parts


# Judging it


@dataclass(frozen=True)
class Problem:
    id: str
    address: str
    text: str
    monthly_usd: Decimal | None = None  # what could be saved


@dataclass(frozen=True)
class CostChange:
    address: str
    action: str
    monthly_usd: Decimal


@dataclass(frozen=True)
class Review:
    problems: Sequence[Problem]
    costs: Sequence[CostChange]
    unpriced: Mapping[str, str]  # address -> why
    may_cost_more: frozenset[str]  # those in `unpriced` that add something
    unjudged: Mapping[str, str]  # address -> why its tags could not be read
    complete: bool
    price_source: str

    @property
    def total(self) -> Decimal:
        """How much more it costs a month. Without anything in `unpriced`."""
        return sum((c.monthly_usd for c in self.costs), Decimal(0))


def _action(actions: Sequence[str]) -> str:
    return "replace" if {"create", "delete"} <= set(actions) else actions[0]


def _tag_names(values: Mapping[str, Any], unknown: Mapping[str, Any]) -> set[str]:
    """Tags that have a value, or will have one that is not known yet."""
    return {
        name
        for source in (values, unknown)
        for tags in (source.get("tags"), source.get("tags_all"))
        if isinstance(tags, dict)
        for name, value in tags.items()
        if value
    }


def _missing_tags(names: set[str], required: Sequence[str]) -> list[str]:
    if required:
        return [f"no {tag} tag" for tag in required if tag not in names]
    return [] if names else ["no tags"]


def _same_but_for_tags(change: _Change) -> bool:
    def rest(values: Mapping[str, Any] | None) -> dict[str, Any]:
        return {k: v for k, v in (values or {}).items() if k not in ("tags", "tags_all")}

    unknown = change.after_unknown if isinstance(change.after_unknown, dict) else {}
    return rest(change.before) == rest(change.after) and not any(
        value is True for value in rest(unknown).values()
    )


class _Reviewer:
    def __init__(self, plan: _File, required: Sequence[str], prices: PriceBook) -> None:
        self.required = required
        self.prices = prices
        self.root = plan.configuration.get("root_module") or {}
        providers = [
            provider.get("expressions") or {}
            for provider in (plan.configuration.get("provider_config") or {}).values()
            if provider.get("name") == "aws"
        ]
        self.default_tags = any("default_tags" in provider for provider in providers)
        regions = {self._provider_region(provider, plan.variables) for provider in providers}
        # Two providers with different regions: the plan does not say which one a resource uses.
        self.region = regions.pop() if len(regions) == 1 else None
        self.problems: list[Problem] = []
        self.costs: list[CostChange] = []
        self.unpriced: dict[str, str] = {}
        self.may_cost_more: set[str] = set()
        self.unjudged: dict[str, str] = {}

    @staticmethod
    def _provider_region(
        provider: Mapping[str, Any], variables: Mapping[str, Mapping[str, Any]]
    ) -> str | None:
        """Version 6 of the AWS provider writes the region on each resource. Older ones do not."""
        region = provider.get("region") or {}
        value = region.get("constant_value")
        for name in region.get("references") or []:
            value = value or variables.get(name.removeprefix("var."), {}).get("value")
        return value if isinstance(value, str) else None

    def _code(self, resource: _Resource) -> Mapping[str, Any] | None:
        """The settings as written in the .tf files, or None if they cannot be found."""
        path = re.sub(r'\["(?:[^"\\]|\\.)*"\]|\[\d+\]', "", resource.module_address)
        module = self.root
        for name in path.split(".")[1::2]:  # module.a.module.b
            module = ((module.get("module_calls") or {}).get(name) or {}).get("module") or {}
        for item in module.get("resources") or []:
            if (item.get("type"), item.get("name")) == (resource.type, resource.name):
                expressions: Mapping[str, Any] | None = item.get("expressions") or {}
                return expressions
        return None

    def look_at(self, resource: _Resource) -> None:
        change = resource.change
        actions = set(change.actions)
        if resource.mode != "managed" or not actions & {"create", "update", "delete"}:
            return
        code = self._code(resource)
        unknown = change.after_unknown if isinstance(change.after_unknown, dict) else {}
        after = _Block(change.after or {}, unknown, None if code is None else frozenset(code))
        before = _Block(change.before or {}, {}, None)
        new = _parts(resource.type, after, code, self.region) if change.after is not None else []
        old = _parts(resource.type, before, None, self.region) if change.before is not None else []

        address = _printable(resource.address)
        self._cost(address, change, old, new)
        if change.after is not None:
            self._old_disks(address, after, old, new)
            self._tags(address, change, after)

    def _cost(self, address: str, change: _Change, old: list[_Part], new: list[_Part]) -> None:
        actions = set(change.actions)
        removed = list(old) if actions & {"update", "delete"} else []
        added = list(new) if actions & {"update", "create"} else []
        if change.actions == ["update"] and _same_but_for_tags(change):
            return
        for part in list(added):  # what stays the same needs no price
            if part in removed and not isinstance(part, _Unclear):
                added.remove(part)
                removed.remove(part)
        usd = Decimal(0)
        why: list[str] = []
        for sign, parts in ((1, added), (-1, removed)):
            for part in parts:
                if isinstance(part, _Unclear):
                    why.append(part.why)
                    continue
                price = part.price(self.prices)
                if price is None:
                    why.append(part.no_price)
                else:
                    usd += sign * price
            if why and sign > 0:
                self.may_cost_more.add(address)
        if why:
            self.unpriced[address] = "; ".join(dict.fromkeys(why))
        if usd:
            self.costs.append(CostChange(address, _action(change.actions), usd))

    def _old_disks(self, address: str, after: _Block, old: list[_Part], new: list[_Part]) -> None:
        tags = after.values.get("tags_all") or after.values.get("tags") or {}
        if tags.get("spendsweep-ignore") == "true":
            return
        before = {disk.name for disk in old if isinstance(disk, _Disk) and disk.type == "gp2"}
        for disk in new:
            if not isinstance(disk, _Disk) or disk.type != "gp2" or disk.name in before:
                continue
            iops, mibps = matching_gp3(disk.size_gb)
            today = disk.price(self.prices)
            as_gp3 = self.prices.disk_month(disk.region, "gp3", disk.size_gb, iops, mibps)
            if today is None or as_gp3 is None or as_gp3 >= today:
                continue  # without a price it is already in `unpriced`
            saving = today - as_gp3
            what = (
                "disk without a type, so AWS makes it gp2"
                if disk.by_default
                else f"gp2 {disk.name}"
            )
            text = f"{what}: ${money(saving)} less a month as gp3"
            self.problems.append(Problem("PLAN-001", address, text, saving))

    def _tags(self, address: str, change: _Change, after: _Block) -> None:
        if "tags_all" not in after.values and "tags_all" not in after.unknown:
            return  # this type cannot have tags
        missing = _missing_tags(_tag_names(after.values, after.unknown), self.required)
        if change.before is not None:
            already = _missing_tags(_tag_names(change.before, {}), self.required)
            missing = [text for text in missing if text not in already]
        if not missing:
            return
        # Without tags Terraform says "known after apply", even though nothing will come.
        if after.unknown.get("tags") is True or (
            after.unknown.get("tags_all") is True and self.default_tags
        ):
            self.unjudged[address] = "its tags are not known yet"
            return
        self.problems.append(Problem("PLAN-002", address, ", ".join(missing)))


def review(data: bytes, required_tags: Sequence[str], prices: PriceBook) -> Review:
    """Check what `terraform show -json` printed. PlanError if that is not possible."""
    plan = _read(data)
    reviewer = _Reviewer(plan, required_tags, prices)
    try:
        for resource in plan.resource_changes:
            reviewer.look_at(resource)
    except (AttributeError, TypeError):  # a list where a block should be, and so on
        raise PlanError(f"this plan has an unexpected shape. {HOW_TO}") from None
    return Review(
        problems=sorted(reviewer.problems, key=lambda p: (p.id, p.address)),
        costs=sorted(reviewer.costs, key=lambda c: (-abs(c.monthly_usd), c.address)),
        unpriced=reviewer.unpriced,
        may_cost_more=frozenset(reviewer.may_cost_more),
        unjudged=reviewer.unjudged,
        complete=plan.complete,
        price_source=prices.source,
    )


# Showing it


def _signed(usd: Decimal) -> str:
    return f"{'-' if usd < 0 else '+'}{money(abs(usd))}"


def summary(result: Review) -> str:
    count = len(result.problems)
    if result.total:
        direction = "more" if result.total > 0 else "less"
        cost = f"${money(abs(result.total))} a month {direction}"
    else:
        cost = "no change in cost"
    partly = " for what could be priced" if result.unpriced else ""
    return f"{count} problem{'' if count == 1 else 's'}. This plan: {cost}{partly}."


def as_table(result: Review) -> str:
    lines = ["SpendSweep   Terraform plan", ""]
    addresses = [p.address for p in result.problems] + [c.address for c in result.costs]
    width = max(8, *map(len, addresses), 0)
    if result.problems:
        lines.append(f"{'CHECK':<8}  {'RESOURCE':<{width}}  PROBLEM")
        lines += [f"{p.id:<8}  {p.address:<{width}}  {p.text}" for p in result.problems]
        lines.append("")
    if result.costs:
        lines.append(f"{'CHANGE':<8}  {'RESOURCE':<{width}}  {'USD/MONTH':>10}")
        lines += [
            f"{c.action:<8}  {c.address:<{width}}  {_signed(c.monthly_usd):>10}"
            for c in result.costs
        ]
        lines.append("")
    lines.append(f"{summary(result)} Prices: {result.price_source}.")
    lines += [f"No full price: {address} ({why})." for address, why in result.unpriced.items()]
    lines += [f"Not judged: {address} ({why})." for address, why in result.unjudged.items()]
    if not result.complete:
        lines.append("Terraform left something out of this plan, for example because of -target.")
    lines.append(NOT_COUNTED)
    return "\n".join(lines) + "\n"


def as_json(result: Review) -> str:
    document = {
        "problems": [
            {
                "id": p.id,
                "address": p.address,
                "problem": p.text,
                "monthly_usd": None if p.monthly_usd is None else str(p.monthly_usd),
            }
            for p in result.problems
        ],
        "costs": [
            {"address": c.address, "action": c.action, "monthly_usd": str(c.monthly_usd)}
            for c in result.costs
        ],
        "total_monthly_usd": str(result.total),
        "unpriced": dict(result.unpriced),
        "unjudged": dict(result.unjudged),
        "complete": result.complete,
        "price_source": result.price_source,
    }
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"
