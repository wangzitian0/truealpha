"""Focused tests for Wave 3A supply-chain partner and shock-scenario breakdowns (#1743)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from data_engine.datahub.standards.supply_chain_extraction import (
    SupplyChainPartner,
    _build_supply_chain_breakdowns,
    materialize_supply_chain_exposure,
)
from truealpha_runtime.issuer_modules_mart import AnalystRatings, SupplyChainExposure

pytestmark = pytest.mark.contract


def test_build_supply_chain_breakdowns_computes_partners_and_shock_scenarios() -> None:
    cutoff = datetime(2026, 6, 30, tzinfo=UTC)
    partners = [
        SupplyChainPartner(
            partner_id="p-tsmc",
            partner_name="TSMC",
            relation_type="supplier",
            revenue_share=Decimal("0.40"),
            confidence=Decimal("0.85"),
        ),
        SupplyChainPartner(
            partner_id="p-msft",
            partner_name="Microsoft",
            relation_type="customer",
            revenue_share=Decimal("0.20"),
            confidence=Decimal("0.75"),
        ),
    ]
    evidence = {
        ("supplier", "p-tsmc"): ("TSMC manufactures our wafers.", "sec:10k:0001"),
        ("customer", "p-msft"): ("Microsoft represented 20% of revenue.", "sec:10k:0001"),
    }
    partners_json, scenarios_json = _build_supply_chain_breakdowns(
        partners,
        evidence,
        entity_id="issuer:cik:0001045810",
        as_of=cutoff,
        supplies_to_edges_exist=True,
    )
    assert [p["partner_id"] for p in partners_json] == ["p-tsmc", "p-msft"]
    assert partners_json[0]["evidence_quote"] == "TSMC manufactures our wafers."
    assert partners_json[0]["revenue_share"] == "0.40"
    assert [s["scenario_id"] for s in scenarios_json] == [
        "supplier_disruption_20pct",
        "customer_demand_20pct",
        "broad_network_stress_30pct",
    ]
    assert all(s["claim_class"] == "scenario_only" for s in scenarios_json)
    assert scenarios_json[0]["propagated_shock"] is not None
    assert Decimal(scenarios_json[0]["propagated_shock"]) > Decimal("0")


def test_materialize_supply_chain_exposure_persists_breakdowns() -> None:
    executed: list[tuple[str, Any]] = []

    class _FakeCur:
        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

        def fetchone(self) -> tuple[bool]:
            return (True,)

        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _FakeConn:
        def cursor(self) -> _FakeCur:
            return _FakeCur()

        def execute(self, sql: str, params: Any = None) -> None:
            executed.append((sql, params))

    cutoff = datetime(2026, 6, 30, tzinfo=UTC)
    issuer_uuid = str(uuid.UUID("22222222-2222-2222-2222-222222222222"))
    partner = SupplyChainPartner(
        partner_id="p-asml",
        partner_name="ASML",
        relation_type="supplier",
        revenue_share=Decimal("0.30"),
        confidence=Decimal("0.82"),
    )
    written = materialize_supply_chain_exposure(
        _FakeConn(),  # type: ignore[arg-type]
        run_id="capture-run:" + "b" * 64,
        cutoff=cutoff,
        exposure_data=[
            {
                "issuer_id": issuer_uuid,
                "partners": [partner],
                "supplies_to_edges_exist": True,
            }
        ],
    )
    assert written == 1
    insert_sql, row = next(
        (sql, params) for sql, params in executed if "insert into mart.issuer_supply_chain_exposure" in sql
    )
    assert "partners_json" in insert_sql
    assert "scenario_exposures_json" in insert_sql
    partners_obj = row[-2].obj
    scenarios_obj = row[-1].obj
    assert len(partners_obj) == 1 and partners_obj[0]["partner_name"] == "ASML"
    assert [s["scenario_id"] for s in scenarios_obj] == [
        "supplier_disruption_20pct",
        "broad_network_stress_30pct",
    ]


def test_issuer_module_mart_models_accept_breakdowns() -> None:
    sc = SupplyChainExposure.model_validate(
        {
            "run_id": "run:1",
            "cutoff": "2026-06-30T00:00:00Z",
            "confidence": "0.80",
            "reason_codes": [],
            "extractor": "graph:entity-relations:v1",
            "availability_status": "available",
            "source_evidence_status": "verified",
            "exposure_score": "0.16",
            "direct_partners": 1,
            "suppliers_count": 1,
            "customers_count": 0,
            "max_partner_share": "0.40",
            "partners": [
                {
                    "partner_id": "p-1",
                    "partner_name": "TSMC",
                    "relation_type": "supplier",
                    "revenue_share": "0.40",
                    "confidence": "0.80",
                }
            ],
            "scenario_exposures": [
                {
                    "scenario_id": "supplier_disruption_20pct",
                    "shock_label": "Supplier disruption (-20%)",
                    "target_role": "supplier",
                    "shock_magnitude": "-0.20",
                    "exposure_score": "0.16",
                    "propagated_shock": "0.016",
                    "affected_partners": 1,
                }
            ],
        }
    )
    assert len(sc.partners) == 1 and sc.partners[0].partner_name == "TSMC"
    assert len(sc.scenario_exposures) == 1 and sc.scenario_exposures[0].claim_class == "scenario_only"

    ar = AnalystRatings.model_validate(
        {
            "run_id": "run:1",
            "cutoff": "2026-06-30T00:00:00Z",
            "confidence": "0.70",
            "reason_codes": ["vendor_timestamp"],
            "extractor": "origin:moomoo:v1",
            "availability_status": "available",
            "source_evidence_status": "verified",
            "consensus_rating": "4.5",
            "target_price": "200",
            "track_record_score": "0.75",
            "analysts_count": 1,
            "buy_count": 1,
            "hold_count": 0,
            "sell_count": 0,
            "analysts": [
                {
                    "analyst_id": "a-1",
                    "analyst_name": "Jane Doe",
                    "institution": "Acme Research",
                    "latest_rating": 5,
                    "latest_date": "2026-05-01",
                    "latest_target_price": "200",
                    "matured_calls": 2,
                    "hit_rate": "0.5000",
                    "avg_realized_return": "0.1200",
                    "confidence": "0.70",
                }
            ],
        }
    )
    assert len(ar.analysts) == 1 and ar.analysts[0].institution == "Acme Research"
