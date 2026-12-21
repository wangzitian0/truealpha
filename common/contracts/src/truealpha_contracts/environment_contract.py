"""SSOT for environment scope, sentinels, and vendor accounts (#1416)."""

from __future__ import annotations

import functools
import math
import re
from collections.abc import Mapping
from decimal import Decimal
from importlib import resources
from typing import Annotated, Any, Literal, Self, get_args

from pydantic import BeforeValidator, Field, field_validator, model_validator

from truealpha_contracts.common import CanonicalHash, StrictFrozenModel

ENVIRONMENT_CONTRACT_RESOURCE = "environment_contract.v1.json"
EnvironmentKey = Literal["preview", "staging", "production"]
ENVIRONMENT_ALIASES: Mapping[str, str] = {"prod": "production"}
UniverseStatus = Literal["scheduled", "stopped"]
UniverseRole = Literal["strategy", "fund_consolidation", "sentinel"]
EvidenceKind = Literal["published", "measured", "self_imposed", "none_published", "not_known"]
VendorHolder = Literal["api_key", "host_ip", "account"]
LimitCountsPer = Literal["api_key", "host_ip", "account", "not_stated"]
LimitUnit = Literal["request", "distinct_stock"]
MembershipKind = Literal["frozen_corpus", "nport", "static"]
DAY_SECONDS, UTILIZATION_CEILING, DEFAULT_DECODING_VERSION = 86_400, 0.7, "v1"
_ENVS: tuple[str, ...] = get_args(EnvironmentKey)
_NE = Annotated[str, Field(min_length=1)]
_DT = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]


def _float_num(v: Any) -> Any:
    if isinstance(v, bool):
        raise ValueError("bool is not a float")
    return float(v) if isinstance(v, int) else v


_FloatParam = Annotated[float, BeforeValidator(_float_num)]
_EV_NEED: dict[str, set[str]] = {
    "published": {"source", "checked_at"},
    "measured": {"method", "checked_at"},
    "none_published": {"reason"},
    "not_known": {"reason"},
    "self_imposed": {"reason", "checked_at"},
}
_EV_OPT: dict[str, set[str]] = {"measured": {"source"}, "none_published": {"source", "checked_at"}}
_MEM_REQ: dict[str, str | None] = {"frozen_corpus": None, "nport": "nport_ticker", "static": "members"}
_MEM_USE: dict[str, set[str]] = {
    "frozen_corpus": set(),
    "nport": {"nport_ticker", "mic"},
    "static": {"members", "mic"},
}


class UnknownUniverse(LookupError):
    pass


class UnknownVendorAccount(LookupError):
    pass


def _uniq(items: Any, msg: str) -> None:
    if len(set(items)) != len(items):
        raise ValueError(f"{msg}: {items}")


def _pct(owner: str, pct: Mapping[str, Any]) -> None:
    if set(pct) != set(_ENVS):
        raise ValueError(f"{owner}: percent table names {sorted(pct)}")
    if any(not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 100 for v in pct.values()):
        raise ValueError(f"{owner}: percents 0 to 100")
    if sum(pct.values()) > 100:
        raise ValueError(f"{owner}: sum past 100")


class EnvironmentUniverse(StrictFrozenModel):
    key: _NE
    status: UniverseStatus
    #: False keeps the universe out of the weekly 36-month `standard_history_schedule` here; the run stays
    #: reachable by hand and its single-cutoff backfills are unchanged (#2158).
    standard_history: bool = True


class UniverseMembership(StrictFrozenModel):
    kind: MembershipKind
    url: str | None = None
    mic: str | None = None
    nport_ticker: str | None = None
    members: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_membership(self) -> Self:
        req = _MEM_REQ[self.kind]
        stray = sorted(
            n for n in ("url", "mic", "nport_ticker", "members") if getattr(self, n) and n not in _MEM_USE[self.kind]
        )
        if stray or (req and not getattr(self, req)):
            raise ValueError(f"a {self.kind} membership needs {req or 'no field'} and holds {stray}")
        return self


class UniverseRecord(StrictFrozenModel):
    region: str = Field(pattern=r"^[a-z]{2}$")
    id_prefix: str = Field(pattern=r"^universe:[a-z0-9]+-[a-z]{2}-$")
    lane_name: _NE
    label: _NE
    membership: UniverseMembership
    roles: tuple[UniverseRole, ...]
    price_series: bool
    report_sample: tuple[str, ...]
    cron: Mapping[EnvironmentKey, str] = Field(min_length=1)

    def cron_for(self, env: str) -> str | None:
        return next((c for n, c in self.cron.items() if n == env), None)

    is_sentinel = property(lambda self: "sentinel" in self.roles)
    runs_strategy = property(lambda self: "strategy" in self.roles)
    consolidates_funds = property(lambda self: "fund_consolidation" in self.roles)


class VendorLimitEvidence(StrictFrozenModel):
    kind: EvidenceKind
    source: tuple[str, ...] = ()
    checked_at: str | None = None
    method: str | None = None
    reason: str | None = None

    @field_validator("source", mode="before")
    @classmethod
    def _coerce_source(cls, value: Any) -> Any:
        if isinstance(value, str):
            return (value,)
        if value is None:
            return ()
        return tuple(value) if isinstance(value, (list, tuple)) else value

    @model_validator(mode="after")
    def _validate_evidence(self) -> Self:
        need = _EV_NEED[self.kind]
        held = {n for n in ("source", "checked_at", "method", "reason") if getattr(self, n)}
        if (need - held) or (held - need - _EV_OPT.get(self.kind, set())):
            raise ValueError(f"{self.kind} evidence needs {sorted(need)}, stray {sorted(held - need)}")
        bad_dt = self.checked_at is not None and not re.fullmatch(r"^\d{4}-\d{2}-\d{2}$", self.checked_at)
        if bad_dt or any(not u.startswith("https://") for u in self.source):
            raise ValueError(f"{self.kind} date pattern or no https URL")
        return self


class VendorLimit(StrictFrozenModel):
    id: _NE
    unit: LimitUnit
    amount: int | None = None
    window_seconds: int | None = None
    counts_per: LimitCountsPer
    applies_to: str | None = None
    evidence: VendorLimitEvidence

    @model_validator(mode="after")
    def _validate_limit(self) -> Self:
        hf = self.evidence.kind in ("published", "measured", "self_imposed")
        if hf != (self.amount is not None):
            raise ValueError(f"{self.id}: {'needs an amount' if hf else 'carries no amount'}")
        bad_num = (self.amount is not None and (self.amount <= 0 or self.window_seconds is None)) or (
            self.window_seconds is not None and self.window_seconds <= 0
        )
        if bad_num or not re.fullmatch(r"^[a-z0-9_]+$", self.id):
            raise ValueError(f"{self.id}: greater than 0 / needs a window")
        return self

    @property
    def divided(self) -> bool:
        return self.amount is not None and self.evidence.kind != "self_imposed"


class VendorAccount(StrictFrozenModel):
    holder: VendorHolder
    seats: tuple[str, ...] = Field(min_length=1)
    outside_consumers: bool
    percent: Mapping[str, int] | None = None
    percent_reason: str | None = None
    note: str | None = None
    limits: tuple[VendorLimit, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_account(self) -> Self:
        _uniq(self.seats, "duplicate seat")
        if (self.percent is None) != (self.percent_reason is None):
            raise ValueError("percent_reason go together")
        if self.percent is not None:
            if self.outside_consumers:
                raise ValueError("outside consumers has no percent")
            _pct("override", self.percent)
        _uniq([x.id for x in self.limits], "limit id is listed twice")
        _uniq(
            [x.window_seconds for x in self.limits if x.unit == "request" and x.amount is not None], "share one window"
        )
        return self


class VendorAccounts(StrictFrozenModel):
    description: _NE
    default_percent: Mapping[str, int]
    accounts: Mapping[str, VendorAccount] = Field(min_length=1)

    @model_validator(mode="after")
    def _validate_accounts(self) -> Self:
        _pct("default", self.default_percent)
        seats = [s for row in self.accounts.values() for s in row.seats]
        _uniq(seats, "belongs to two accounts")
        return self

    def account_of_seat(self, seat: str) -> str:
        for n, r in self.accounts.items():
            if seat in r.seats:
                return str(n)
        raise UnknownVendorAccount(f"{seat!r}: no vendor account")

    def percent_of(self, acc: str, env: str) -> int | None:
        pcts = self.accounts[acc].percent or self.default_percent
        return next((int(v) for k, v in pcts.items() if k == env), None)


class AccountLimitShare(StrictFrozenModel):
    limit_id: str
    unit: LimitUnit
    window_seconds: int | None
    amount: int | None
    divided: bool
    share: int | None


class AccountShare(StrictFrozenModel):
    account: str
    environment: str
    percent: int
    limits: tuple[AccountLimitShare, ...]

    def share_in_window(self, ws: int) -> int | None:
        return next(
            (x.share for x in self.limits if x.unit == "request" and x.window_seconds == ws and x.share is not None),
            None,
        )

    admits_a_call = property(
        lambda self: all(x.share >= 1 for x in self.limits if x.unit == "request" and x.share is not None)
    )


class CodeServerMeasured(StrictFrozenModel):
    at: _NE
    environment: _NE
    method: _NE
    grpc_server_hwm_mib: _FloatParam = Field(gt=0)
    fresh_import_hwm_mib: _FloatParam = Field(gt=0)
    working_run_hwm_mib: _FloatParam = Field(gt=0)
    source: _NE


class CodeServerCapacity(StrictFrozenModel):
    description: _NE
    ceiling_mib: int = Field(ge=1)
    ceiling_source: _NE
    server_margin: float = Field(gt=0)
    concurrent_runs: int = Field(ge=1)
    server_processes: int = Field(ge=1)
    processes_per_run: int = Field(ge=1)
    measured: CodeServerMeasured

    @model_validator(mode="after")
    def _check_budget(self) -> Self:
        if self.measured.working_run_hwm_mib < self.measured.fresh_import_hwm_mib:
            raise ValueError("below a fresh import")
        if self.concurrent_runs < 2 or self.run_mib < self.measured.working_run_hwm_mib:
            raise ValueError("capacity below concurrent runs")
        return self

    usable_mib = property(lambda self: math.floor(Decimal(self.ceiling_mib) * Decimal(str(UTILIZATION_CEILING))))
    server_mib = property(
        lambda self: math.ceil(Decimal(str(self.measured.grpc_server_hwm_mib)) * (1 + Decimal(str(self.server_margin))))
    )
    run_mib = property(
        lambda self: max(
            (self.usable_mib - self.server_processes * self.server_mib)
            // (self.concurrent_runs * self.processes_per_run),
            0,
        )
    )
    max_concurrent_runs = property(lambda self: self.concurrent_runs)
    max_waiting_runs = property(lambda self: self.concurrent_runs - 1)


class ModelRetrySpec(StrictFrozenModel):
    transient_http_statuses: tuple[int, ...] = Field(min_length=1)
    transient_provider_codes: tuple[str, ...]
    terminal_provider_codes: tuple[str, ...]
    max_attempts: int = Field(ge=2)
    initial_backoff_seconds: int = Field(ge=1)
    backoff_factor: int = Field(ge=1)
    max_backoff_seconds: int = Field(ge=1)
    jitter_percent: int = Field(ge=0, le=100)
    min_total_wait_seconds: int = Field(ge=1)
    deadline_seconds: int = Field(ge=1)

    def base_backoff_seconds(self, retry: int) -> int:
        if retry < 1:
            raise ValueError(f"retry {retry} < 1")
        return min(self.initial_backoff_seconds * self.backoff_factor ** (retry - 1), self.max_backoff_seconds)

    @property
    def base_total_wait_seconds(self) -> int:
        return sum(self.base_backoff_seconds(r) for r in range(1, self.max_attempts))

    @model_validator(mode="after")
    def _check_wait(self) -> Self:
        if set(self.transient_provider_codes) & set(self.terminal_provider_codes):
            raise ValueError("transient and terminal")
        if self.base_total_wait_seconds < self.min_total_wait_seconds:
            raise ValueError("below min_total_wait_seconds")
        if self.deadline_seconds < self.min_total_wait_seconds:
            raise ValueError(f"deadline_seconds {self.deadline_seconds} is below min_total_wait_seconds")
        return self


class ModelSeatEnvironmentLimits(StrictFrozenModel):
    max_concurrent_calls: int = Field(ge=1)
    calls_per_minute: int = Field(ge=1)
    probe_offset_minutes: int = Field(ge=0, le=59)
    decoding_version: str = Field(default=DEFAULT_DECODING_VERSION, pattern=r"^v[0-9]+$")


class ModelSeatProbe(StrictFrozenModel):
    hour_utc: int = Field(ge=0, le=23)
    slot_minutes: int = Field(ge=1)
    attempt_timeout_seconds: int = Field(ge=1)
    launch_margin_seconds: int = Field(ge=0)


class ModelSeatContract(StrictFrozenModel):
    description: _NE
    seat: _NE
    shared_credential: _NE
    measured_at: _DT
    source: _NE
    retry: ModelRetrySpec
    probe: ModelSeatProbe
    environments: Mapping[str, ModelSeatEnvironmentLimits] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_slots(self) -> Self:
        fl = math.ceil((self.launch_margin_and_deadline_seconds + self.probe.attempt_timeout_seconds) / 60)
        offs = sorted(x.probe_offset_minutes for x in self.environments.values())
        if self.probe.slot_minutes < fl:
            raise ValueError(f"below the longest probe of {fl} minutes")
        if any(b - a < self.probe.slot_minutes for a, b in zip(offs, offs[1:], strict=False)):
            raise ValueError("closer than slot_minutes")
        return self

    @property
    def launch_margin_and_deadline_seconds(self) -> int:
        return self.probe.launch_margin_seconds + self.retry.deadline_seconds

    def limits_for(self, env: str) -> ModelSeatEnvironmentLimits | None:
        return self.environments.get(env)

    def decoding_version_for(self, env: str) -> str:
        return DEFAULT_DECODING_VERSION if (x := self.limits_for(env)) is None else x.decoding_version

    def probe_offset_minutes(self, env: str) -> int:
        return 0 if (x := self.limits_for(env)) is None else x.probe_offset_minutes

    def probe_cron(self, env: str) -> str:
        return f"{self.probe_offset_minutes(env)} {self.probe.hour_utc} * * *"


class SentinelMember(StrictFrozenModel):
    ticker: _NE
    issuer_id: str = Field(pattern=r"^issuer:cik:\d{10}$")
    listing_id: str = Field(pattern=r"^listing:x(?:nas|nys):[a-z0-9.]+$")
    trait: _NE
    defect_refs: tuple[str, ...] = Field(min_length=1)


class EmptyTickMarker(StrictFrozenModel):
    pass


class EnvironmentSpec(StrictFrozenModel):
    environment: _NE
    trigger: _NE
    live_vendor_calls: bool
    universes: tuple[EnvironmentUniverse, ...]
    list_refresh: tuple[str, ...] = ()
    ticks: Mapping[str, EmptyTickMarker]


class RunTimeBounds(StrictFrozenModel):
    description: _NE | None = None
    margin: _FloatParam = Field(gt=1.0)
    floor_minutes: _FloatParam = Field(gt=0.0)
    window_days: int = Field(ge=1)


class NightlyVerdictCheckSpec(StrictFrozenModel):
    cadence_hours: float = Field(gt=0)
    job: _NE
    kind: Literal["critical", "fact"] = "fact"


class NightlyVerdictsContract(StrictFrozenModel):
    description: _NE | None = None
    checks: Mapping[str, NightlyVerdictCheckSpec] = Field(min_length=1)
    per_universe: Mapping[str, NightlyVerdictCheckSpec] = Field(min_length=1)


class StandardsScheduleSpec(StrictFrozenModel):
    cron: _NE
    status: Mapping[str, UniverseStatus]

    @field_validator("cron")
    @classmethod
    def _validate_cron(cls, value: str) -> str:
        cleaned = value.strip()
        if len(cleaned.split()) != 5:
            raise ValueError(f"invalid cron {value!r}")
        return cleaned

    @field_validator("status")
    @classmethod
    def _validate_status(cls, value: Mapping[str, UniverseStatus]) -> Mapping[str, UniverseStatus]:
        if set(value) != set(_ENVS):
            raise ValueError(f"status must cover {sorted(_ENVS)}")
        return value


class StandardsPlaneSchedulesContract(StrictFrozenModel):
    description: _NE
    schedules: Mapping[str, StandardsScheduleSpec] = Field(min_length=1)


class MetricApplicabilityExclusion(StrictFrozenModel):
    metric: Literal["gppe"]
    universe: _NE
    ticker: _NE
    cik: str = Field(pattern=r"^\d{10}$")
    lei: str = Field(pattern=r"^[0-9A-Z]{20}$")
    legacy_ids: tuple[str, ...] = Field(min_length=1)
    status: Literal["not_applicable"] = "not_applicable"
    reason: _NE
    approved_by: Literal["owner"]
    approved_at: _NE
    tracking_issue: str = Field(pattern=r"^#\d+$")

    @field_validator("legacy_ids")
    @classmethod
    def _validate_legacy_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        pat = re.compile(r"^issuer:(?:cik:\d{10}|lei:[0-9A-Z]{20})$")
        if any(not pat.match(item) for item in value):
            raise ValueError("legacy_id must match issuer:cik:<10d> or issuer:lei:<20c>")
        _uniq(value, "duplicate legacy_ids")
        return value


class EnvironmentContract(CanonicalHash, StrictFrozenModel):
    schema_version: Literal[1]
    contract_version: _NE
    description: _NE
    sentinels: tuple[SentinelMember, ...]
    universes: Mapping[str, UniverseRecord] = Field(min_length=1)
    environments: Mapping[str, EnvironmentSpec]
    vendor_accounts: VendorAccounts
    run_time_bounds: RunTimeBounds
    code_server_capacity: CodeServerCapacity
    model_seat: ModelSeatContract
    nightly_verdicts: NightlyVerdictsContract
    standards_plane_schedules: StandardsPlaneSchedulesContract
    lane_schedules: Mapping[str, str] = Field(default_factory=dict)
    metric_applicability: tuple[MetricApplicabilityExclusion, ...] = ()

    @field_validator("lane_schedules")
    @classmethod
    def _validate_lane_schedules(cls, value: Mapping[str, str]) -> Mapping[str, str]:
        cleaned: dict[str, str] = {}
        for name, cron in value.items():
            c = cron.strip()
            if len(c.split()) != 5:
                raise ValueError(f"invalid cron {cron!r} for lane schedule {name!r}")
            cleaned[name] = c
        return cleaned

    def lane_cron(self, schedule_name: str) -> str:
        return self.lane_schedules[schedule_name]

    @model_validator(mode="after")
    def _validate_metric_applicability(self) -> Self:
        seen: set[tuple[str, str, str]] = set()
        for e in self.metric_applicability:
            if e.universe not in self.universes:
                raise ValueError(f"metric_applicability names unknown universe {e.universe!r}")
            if (key := (e.metric, e.universe, e.ticker)) in seen:
                raise ValueError(f"duplicate metric_applicability entry {key!r}")
            seen.add(key)
        return self

    def not_applicable_identities(
        self, metric: str, universe: str = "topt"
    ) -> tuple[MetricApplicabilityExclusion, ...]:
        return tuple(e for e in self.metric_applicability if e.metric == metric and e.universe == universe)

    def not_applicable_for_universe_id(
        self, metric: str, universe_id: str | None
    ) -> tuple[MetricApplicabilityExclusion, ...]:
        if universe_id is None:
            return self.not_applicable_identities(metric, "topt")
        matches = [k for k, r in self.universes.items() if universe_id.startswith(r.id_prefix)]
        return (
            self.not_applicable_identities(metric, max(matches, key=lambda k: len(self.universes[k].id_prefix)))
            if matches
            else ()
        )

    @model_validator(mode="after")
    def _validate_contract(self) -> Self:
        if (
            len(self.sentinels) != 10
            or len({m.issuer_id for m in self.sentinels}) != 9
            or not set(_ENVS) <= set(self.environments)
        ):
            raise ValueError("invalid sentinel/env")
        for f in ("id_prefix", "lane_name"):
            _uniq([getattr(r, f) for r in self.universes.values()], f"share a {f}")
        for env, rs in self.environments.items():
            if rs.environment != env:
                raise ValueError(f"{env}: environment field {rs.environment!r} mismatch")
            _uniq([u.key for u in rs.universes], f"{env}: listed twice")
            _uniq(list(rs.list_refresh), f"{env}: list_refresh listed twice")
            listed = {u.key for u in rs.universes}
            if unknown := sorted((listed | set(rs.list_refresh) | set(rs.ticks)) - set(self.universes)):
                raise ValueError(f"{env}: {unknown} have no record")
            if set(rs.ticks) != {k for k, r in self.universes.items() if env in r.cron} or listed != {
                k for k in rs.ticks if not self.universes[k].is_sentinel
            }:
                raise ValueError(f"{env}: differ")
            if any(self.universes[rk].membership.kind != "nport" for rk in rs.list_refresh):
                raise ValueError(f"{env}: invalid list_refresh")
            if rs.live_vendor_calls and self.model_seat.limits_for(env) is None:
                raise ValueError(f"{env} calls live vendors and declares no model seat limits")
        if unknown := sorted(set(self.model_seat.environments) - set(self.environments)):
            raise ValueError(f"name unknown environments: {unknown}")
        if self.model_seat.seat not in self.vendor_seats:
            raise ValueError("belongs to no vendor account")
        return self

    def _spec(self, env: str | None) -> EnvironmentSpec | None:
        return self.environments.get(self.normalize_environment(env))

    @property
    def job_runtime_bounds(self) -> RunTimeBounds:
        return self.run_time_bounds

    def derive_max_runtime_seconds(self, longest_seconds: float) -> int:
        scaled = Decimal(str(self.run_time_bounds.margin)) * Decimal(str(longest_seconds)) / Decimal("60")
        return math.ceil(max(scaled, Decimal(str(self.run_time_bounds.floor_minutes))) * 60)

    def normalize_environment(self, env: str | None) -> str:
        return ENVIRONMENT_ALIASES.get(n := (env or "").strip().lower(), n)

    def environment_names(self, env: str) -> tuple[str, ...]:
        return (env, *(a for a, t in ENVIRONMENT_ALIASES.items() if t == env))

    def record(self, key: str) -> UniverseRecord:
        if key not in self.universes:
            raise UnknownUniverse(f"{key!r} is no universe")
        return self.universes[key]

    def universe_of_id(self, universe_id: str) -> str:
        matches = [k for k, r in self.universes.items() if universe_id.startswith(r.id_prefix)]
        if not matches:
            raise UnknownUniverse(f"{universe_id!r} starts with no universe id prefix")
        return max(matches, key=lambda k: len(self.universes[k].id_prefix))

    def universe_of_lane(self, lane_name: str) -> str:
        for k, r in self.universes.items():
            if r.lane_name == lane_name:
                return k
        raise UnknownUniverse(f"{lane_name!r} is the lane name of no universe")

    def universe_status(self, universe: str, env: str | None) -> UniverseStatus | None:
        self.record(universe)
        return (
            None if (s := self._spec(env)) is None else next((e.status for e in s.universes if e.key == universe), None)
        )

    def scheduled_universes(self, env: str | None) -> tuple[str, ...]:
        return () if (s := self._spec(env)) is None else tuple(e.key for e in s.universes if e.status == "scheduled")

    def standard_history_universes(self, env: str | None) -> tuple[str, ...]:
        return (
            ()
            if (s := self._spec(env)) is None
            else tuple(e.key for e in s.universes if e.status == "scheduled" and e.standard_history)
        )

    def standards_plane_crons(self) -> dict[str, str]:
        return {name: spec.cron for name, spec in self.standards_plane_schedules.schedules.items()}

    def is_standards_schedule_scheduled(self, schedule_name: str, env: str | None) -> bool:
        spec = self.standards_plane_schedules.schedules.get(schedule_name)
        if spec is None:
            return False
        return spec.status.get(self.normalize_environment(env), "stopped") == "scheduled"

    def expects_verdict(self, check: str, env: str | None) -> bool:
        p, at, ln = check.partition("@")
        if not at:
            return p in self.nightly_verdicts.checks
        if p not in self.nightly_verdicts.per_universe:
            return False
        try:
            k = self.universe_of_lane(ln)
        except UnknownUniverse:
            return False
        return True if self._spec(env) is None else self.universe_status(k, env) == "scheduled"

    def is_universe_scheduled(self, universe: str, env: str) -> bool:
        rec = self.record(universe)
        return (
            (s := self._spec(env)) is not None
            and universe in s.ticks
            and (rec.is_sentinel or self.universe_status(universe, env) == "scheduled")
        )

    def is_universe_list_refresh_scheduled(self, universe: str, env: str) -> bool:
        self.record(universe)
        return self.is_universe_scheduled(universe, env) or (
            (s := self._spec(env)) is not None and universe in s.list_refresh
        )

    def unscheduled_id_prefixes(self) -> Mapping[str, tuple[str, ...]]:
        return {
            e: tuple(r.id_prefix for k, r in self.universes.items() if not self.is_universe_scheduled(k, e))
            for e in self.environments
            if e != "preview"
        }

    def is_head_scheduled(self, universe_id: str, env: str | None) -> bool:
        p = self.unscheduled_id_prefixes().get(self.normalize_environment(env))
        return p is None or not universe_id.startswith(p)

    @property
    def vendor_seats(self) -> tuple[str, ...]:
        return tuple(s for row in self.vendor_accounts.accounts.values() for s in row.seats)

    def account_of_seat(self, seat: str) -> str:
        return self.vendor_accounts.account_of_seat(seat)

    def account_share(self, account: str, env: str | None) -> AccountShare:
        if (row := self.vendor_accounts.accounts.get(account)) is None:
            raise UnknownVendorAccount(f"{account!r} is no vendor account")
        named = self.normalize_environment(env)
        p0 = self.vendor_accounts.percent_of(account, named)
        pct = (100 if row.holder == "host_ip" else 0) if p0 is None else p0
        lims = tuple(
            AccountLimitShare(
                limit_id=x.id,
                unit=x.unit,
                window_seconds=x.window_seconds,
                amount=x.amount,
                divided=x.divided,
                share=x.amount * pct // 100 if x.amount is not None and x.divided else x.amount,
            )
            for x in row.limits
        )
        return AccountShare(account=account, environment=named, percent=pct, limits=lims)


@functools.cache
def load_environment_contract() -> EnvironmentContract:
    return EnvironmentContract.model_validate_json(
        resources.files("truealpha_contracts.data").joinpath(ENVIRONMENT_CONTRACT_RESOURCE).read_text(encoding="utf-8")
    )
