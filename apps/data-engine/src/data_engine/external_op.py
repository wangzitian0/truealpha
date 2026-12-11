"""Dagster op decorator binding `gateway.run_scope`."""

from __future__ import annotations

import functools
import sys
from collections.abc import Callable
from typing import Any, overload

import dagster as dg
from infra2_sdk.telemetry import bind_log_context

from data_engine.sources import gateway

OpFunction = Callable[..., object]

#: The attribute that marks the body of an `external_op`, read by the registry test.
EXTERNAL_OP_MARK = "__external_op__"


def run_key_of(context: dg.OpExecutionContext) -> str:
    return f"dagster:{context.run_id}"


@overload
def external_op(function: OpFunction, /, *, name: str | None = None) -> dg.OpDefinition: ...


@overload
def external_op(function: None = None, /, *, name: str | None = None) -> Callable[[OpFunction], dg.OpDefinition]: ...


def external_op(
    function: OpFunction | None = None, /, *, name: str | None = None
) -> dg.OpDefinition | Callable[[OpFunction], dg.OpDefinition]:
    """`@dg.op` binding `gateway.run_scope` around execution."""

    def build(body: OpFunction) -> dg.OpDefinition:
        @functools.wraps(body)
        def attributed(context: dg.OpExecutionContext, *args: object, **kwargs: object) -> object:
            op_name = name
            if op_name is None:
                try:
                    op_name = context.op.name
                except Exception:  # noqa: BLE001
                    op_name = getattr(body, "__name__", None)
            ctx_fields: dict[str, Any] = {"infra.dagster.run_id": context.run_id}
            if op_name:
                ctx_fields["infra.dagster.op"] = op_name
            with gateway.run_scope(run_key_of(context)), bind_log_context(**ctx_fields):
                try:
                    return body(context, *args, **kwargs)
                finally:
                    tele = getattr(sys.modules.get("data_engine.dagster_defs"), "_TELEMETRY", None)
                    if tele is not None and getattr(tele, "enabled", False):
                        tele.force_flush(timeout_millis=1_000)

        setattr(attributed, EXTERNAL_OP_MARK, True)
        return dg.op(name=name)(attributed)

    return build if function is None else build(function)
