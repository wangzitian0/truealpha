"""Focused Wave 3 verification tests for metadata, leaves, and confidence calibration (#1851)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from data_engine.datahub._helpers import calibrated_confidence_for
from data_engine.datahub.capture_core.issuer_registry import (
    IssuerClassification,
    RegistryReading,
    resolve_issuer_classifications,
)
from data_engine.datahub.capture_core.materialization import FinancialFactPayload, PostgresCoreRepository
from data_engine.datahub.capture_core.metric_node_values import _materialize_panel_leaves
from data_engine.datahub.capture_core.sec_financial_adapter import (
    _companyfacts_headcount,
    gross_profit,
)
from data_engine.datahub.share_basis import SHARES_KEY
from factors.panel import GPPE_V0_SPEC, PANEL_METRICS, IssuerClass
from factors.snapshot_inputs import (
    CoreSnapshotInput,
    GppeV0Definition,
    MetricFreshness,
)
from truealpha_contracts.execution import InputEvidenceStatus

pytestmark = pytest.mark.contract


def test_calibrated_confidence_for_routes_through_cell_confidence_evaluator() -> None:
    cal = calibrated_confidence_for(
        "headcount-confidence:v1",
        "ixbrl:dei:EntityNumberOfEmployees",
        case_id="hc:320193:acc",
        evidence_id="accession:000032019326000010",
    )
    assert Decimal("0") < cal < Decimal("0.95")


def test_sec_companyfacts_headcount_and_cogs_plus_services_gross_profit() -> None:
    cutoff = date(2026, 5, 1)
    facts: dict[str, Any] = {
        "facts": {
            "dei": {
                "EntityNumberOfEmployees": {
                    "units": {
                        "pure": [
                            {
                                "val": 8500,
                                "end": "2025-12-31",
                                "filed": "2026-02-20",
                                "accn": "000111111126000001",
                                "form": "10-K",
                            },
                            {
                                "val": 9999,
                                "end": "2026-06-30",
                                "filed": "2026-08-01",
                                "accn": "000111111126000009",
                                "form": "10-K",
                            },
                        ]
                    }
                }
            },
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 1000,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "filed": "2026-02-20",
                                "accn": "000111111126000001",
                                "form": "10-K",
                                "fp": "FY",
                            }
                        ]
                    }
                },
                "CostOfGoodsSold": {
                    "units": {
                        "USD": [
                            {
                                "val": 300,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "filed": "2026-02-20",
                                "accn": "000111111126000001",
                                "form": "10-K",
                                "fp": "FY",
                            }
                        ]
                    }
                },
                "CostOfServices": {
                    "units": {
                        "USD": [
                            {
                                "val": 250,
                                "start": "2025-01-01",
                                "end": "2025-12-31",
                                "filed": "2026-02-20",
                                "accn": "000111111126000001",
                                "form": "10-K",
                                "fp": "FY",
                            }
                        ]
                    }
                },
            },
        }
    }
    hc = _companyfacts_headcount(facts, cutoff)
    assert hc is not None
    assert hc[0] == Decimal("8500")
    gp = gross_profit(facts, cutoff)
    assert gp is not None
    assert gp.value == Decimal("450")


def test_issuer_registry_extracts_profile_fields(monkeypatch: Any) -> None:
    submissions = {
        "sic": "3571",
        "sicDescription": "Electronic Computers",
        "category": "Large accelerated filer",
        "stateOfIncorporation": "CA",
        "fiscalYearEnd": "0930",
        "exchanges": ["Nasdaq"],
        "entityType": "operating",
        "filings": {"recent": {"form": ["10-K"], "filingDate": ["2026-01-15"], "reportDate": ["2025-12-31"]}},
    }
    from contextlib import nullcontext
    from types import SimpleNamespace

    from data_engine.datahub.capture_core import issuer_registry

    monkeypatch.setattr(issuer_registry.sec, "client", lambda *_a, **_k: nullcontext(SimpleNamespace(timeout=None)))
    monkeypatch.setattr(issuer_registry, "_read_submissions", lambda *_a, **_k: issuer_registry._Read(submissions))
    reading: RegistryReading = resolve_issuer_classifications({"AAPL": 320193})
    cls: IssuerClassification = reading.classifications[320193]
    assert cls.sic == "3571"
    assert cls.sic_description == "Electronic Computers"
    assert cls.primary_exchange == "Nasdaq"
    assert cls.fiscal_year_end == "0930"
    assert cls.state_of_incorporation == "CA"


def test_shares_confidence_is_decoupled_from_financial_cell_confidence(monkeypatch: Any) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        PostgresCoreRepository,
        "_resolve_shares_on_close_basis",
        staticmethod(lambda *_a, **_k: (Decimal("1000"), datetime(2026, 2, 1, tzinfo=UTC), None)),
    )

    def _obs(oid: str, conf: Decimal, know: datetime, payload: dict[str, Any]) -> Any:
        return SimpleNamespace(
            observation_id=oid,
            content_sha256="a" * 64,
            source_vintage_id="vintage:1",
            confidence=conf,
            freshness=MetricFreshness.FRESH,
            valid_from=know,
            valid_to=None,
            knowable_at=know,
            recorded_at=know,
            payload=payload,
        )

    coords = {"issuer_id": "issuer:a", "instrument_id": "inst:a", "listing_id": "listing:xnas:aapl"}
    by_type = {
        "financial-fact": _obs(
            f"normalized-observation:{'1' * 64}",
            Decimal("0.92"),
            datetime(2026, 2, 1, tzinfo=UTC),
            {
                **coords,
                "operating_branch": "non_financial",
                "currency": "USD",
                "gross_profit": "500",
                "total_assets": "1000",
                "headcount": "10",
                "revenue": "900",
                "shares_outstanding": "1000",
                "pre_provision_profit": None,
                "operating_period_end": "2025-12-31",
                "revenue_period_end": "2025-12-31",
            },
        ),
        "market-price": _obs(
            f"normalized-observation:{'2' * 64}",
            Decimal("0.95"),
            datetime(2026, 3, 1, tzinfo=UTC),
            {**coords, "close": "50", "currency": "USD"},
        ),
        "listing-identity": _obs(
            f"normalized-observation:{'3' * 64}",
            Decimal("0.99"),
            datetime(2026, 1, 1, tzinfo=UTC),
            {**coords, "ticker": "AAPL"},
        ),
        "universe-membership": _obs(
            f"normalized-observation:{'4' * 64}",
            Decimal("0.99"),
            datetime(2026, 1, 1, tzinfo=UTC),
            {**coords, "ticker": "AAPL"},
        ),
    }
    member = PostgresCoreRepository._snapshot_member(
        "listing:xnas:aapl",
        by_type,  # type: ignore[arg-type]
        histories=(),
        listing_confidences={"gross_profit": Decimal("0.92"), "revenue": Decimal("0.91"), SHARES_KEY: Decimal("0.35")},
    )
    assert member.cell_inputs[0].confidence == Decimal("0.91")
    assert member.gross_profit is not None
    assert member.gross_profit.confidence == Decimal("0.92")
    assert member.shares_outstanding is not None
    assert member.shares_outstanding.confidence == Decimal("0.35")


def test_panel_leaves_and_market_cap_materialize_without_mutating_gppe_sha(monkeypatch: Any) -> None:
    assert "revenue" in PANEL_METRICS
    assert "market_cap" in PANEL_METRICS
    assert GPPE_V0_SPEC.pinned_sha256 == "9015a3713fd159cf5ba9014eb6ecbb14551da177c14bbd5d7acc17b1e2177906"

    inserted: list[tuple[str, Any, Decimal]] = []

    class _FakeConn:
        def execute(self, _sql: str, params: tuple[Any, ...]) -> Any:
            inserted.append((str(params[3]), params[6], params[11]))

            class _Res:
                def fetchone(self) -> tuple[Any]:
                    return (params[2],)

            return _Res()

    cutoff = datetime(2026, 3, 1, tzinfo=UTC)
    obs_fin, obs_mkt, obs_id, obs_univ = (f"normalized-observation:{ch * 64}" for ch in ("1", "2", "3", "4"))

    def _obs(oid: str, conf: Decimal, know: datetime, payload: dict[str, Any]) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            observation_id=oid,
            content_sha256="a" * 64,
            source_vintage_id="vintage:1",
            confidence=conf,
            freshness=MetricFreshness.FRESH,
            valid_from=know,
            valid_to=None,
            knowable_at=know,
            recorded_at=know,
            payload=payload,
        )

    from data_engine.datahub.capture_core.materialization import CoreSnapshot

    monkeypatch.setattr(
        PostgresCoreRepository,
        "_resolve_shares_on_close_basis",
        staticmethod(lambda *_a, **_k: (Decimal("100"), datetime(2026, 2, 1, tzinfo=UTC), None)),
    )
    coords = {"issuer_id": "issuer:a", "instrument_id": "inst:a", "listing_id": "listing:xnas:a"}
    by_type = {
        "financial-fact": _obs(
            obs_fin,
            Decimal("0.90"),
            datetime(2026, 2, 1, tzinfo=UTC),
            {
                **coords,
                "operating_branch": "non_financial",
                "currency": "USD",
                "gross_profit": "500",
                "total_assets": "1000",
                "headcount": "10",
                "revenue": "900",
                "shares_outstanding": "100",
                "pre_provision_profit": None,
                "operating_period_end": "2025-12-31",
                "revenue_period_end": "2025-12-31",
            },
        ),
        "market-price": _obs(obs_mkt, Decimal("0.95"), cutoff, {**coords, "close": "20", "currency": "USD"}),
        "listing-identity": _obs(obs_id, Decimal("0.99"), cutoff, {**coords, "ticker": "A"}),
        "universe-membership": _obs(obs_univ, Decimal("0.99"), cutoff, {**coords, "ticker": "A"}),
    }
    member = PostgresCoreRepository._snapshot_member(
        "listing:xnas:a",
        by_type,  # type: ignore[arg-type]
        histories=(),
        listing_confidences={"revenue": Decimal("0.90"), SHARES_KEY: Decimal("0.75"), "close": Decimal("0.95")},
    )
    snapshot = CoreSnapshot(
        run_id=f"capture-run:{'1' * 64}",
        release_manifest_id=f"release-manifest:{'2' * 64}",
        universe_id="universe:topt-us-2026-06-30",
        universe_version="2026-06-30",
        universe_sha256="3" * 64,
        cutoff=cutoff,
        members=(member,),
    )
    fi: CoreSnapshotInput = snapshot.factor_inputs()[0]
    count = _materialize_panel_leaves(
        _FakeConn(),  # type: ignore[arg-type]
        metrics=PANEL_METRICS,
        factor_input=fi,
        issuer_class=IssuerClass.NON_FINANCIAL,
        gppe_definition=GppeV0Definition(risk_free_rate=Decimal("0.04")),
        financial_payload={"net_income": "250"},
        periods=(date(2025, 12, 31), date(2025, 12, 31), date(2025, 12, 31)),
        freshness=MetricFreshness.FRESH,
        base_confidence=Decimal("0.80"),
        source_evidence=InputEvidenceStatus.VERIFIED,
    )
    assert count >= 7
    by_key = {k: (val, conf) for k, val, conf in inserted}
    assert by_key["revenue"][0] == Decimal("900")
    assert by_key["net_income"][0] == Decimal("250")
    assert by_key["market_cap"] == (Decimal("2000"), Decimal("0.75"))


def test_persist_issuer_profiles_populates_source_fetch_id() -> None:
    from data_engine.datahub.capture_core import issuer_registry
    from factors.snapshot_inputs import OperatingBranch

    iid = "11111111-1111-1111-1111-111111111111"
    executed: list[tuple[str, Any]] = []

    class _Cur:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def fetchone(self) -> Any:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[Any]:
            return self._rows

    class _Conn:
        def execute(self, sql: str, params: Any = None) -> _Cur:
            executed.append((sql, params))
            if "to_regclass" in sql:
                return _Cur([("staging.issuer_profiles",)])
            if "from raw.fetches" in sql:
                return _Cur([("0000320193", 98765)])
            return _Cur([])

    written = issuer_registry.persist_issuer_profiles(
        _Conn(),
        classifications={
            320193: issuer_registry.IssuerClassification(
                operating_branch=OperatingBranch.NON_FINANCIAL,
                sic="3571",
                sic_description="Electronic Computers",
                fiscal_year_end="0930",
                primary_exchange="Nasdaq",
                entity_type="operating",
            )
        },
        issuer_ids_by_cik={320193: [iid]},
        knowable_at=datetime(2026, 11, 26, tzinfo=UTC),
    )
    assert written == 1
    inserts = [(sql, params) for sql, params in executed if "insert into staging.issuer_profiles" in sql]
    assert len(inserts) == 1
    assert "source_fetch_id" in inserts[0][0]
    assert inserts[0][1][9] == 98765


def test_known_answer_outcomes_evaluates_operating_branch_and_negative_themes() -> None:
    from data_engine.datahub.oracle_outcomes import known_answer_outcomes

    hban_obs = "normalized-observation:" + ("a" * 64)
    sbux_obs = "normalized-observation:" + ("b" * 64)
    part_id = "segment-partition:" + ("c" * 64)

    class _Cur:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def fetchall(self) -> list[Any]:
            return self._rows

    class _Conn:
        def execute(self, sql: str, _params: Any = None) -> _Cur:
            if "mart.metric_node_values" in sql:
                return _Cur([])
            if "mart.issuer_theme_purity" in sql:
                return _Cur(
                    [
                        (
                            "issuer:cik:0000829224",
                            829224,
                            "semiconductors",
                            Decimal("0"),
                            part_id,
                            date(2025, 9, 28),
                            datetime(2026, 6, 30, tzinfo=UTC),
                        ),
                        (
                            "issuer:cik:0000829224",
                            829224,
                            "cloud-software",
                            Decimal("0.25"),
                            part_id,
                            date(2025, 9, 28),
                            datetime(2026, 6, 30, tzinfo=UTC),
                        ),
                    ]
                )
            if "o.semantic_type = 'financial-fact'" in sql:
                return _Cur(
                    [
                        (
                            "issuer:cik:0000049196",
                            hban_obs,
                            datetime(2026, 2, 20, tzinfo=UTC),
                            {"issuer_id": "issuer:cik:0000049196", "operating_branch": "financial"},
                        ),
                        (
                            "issuer:cik:0000829224",
                            sbux_obs,
                            datetime(2026, 2, 20, tzinfo=UTC),
                            {"issuer_id": "issuer:cik:0000829224", "operating_branch": "non_financial"},
                        ),
                    ]
                )
            if "p.normalized_payload ->> 'ticker'" in sql:
                return _Cur([("HBAN", "issuer:cik:0000049196"), ("SBUX", "issuer:cik:0000829224")])
            return _Cur([])

    outcomes = known_answer_outcomes(
        _Conn(),  # type: ignore[arg-type]
        "capture-run:" + ("1" * 64),
        datetime(2026, 6, 30, tzinfo=UTC),
        [],
    )
    by_field = {(o.subject_id, o.field): o for o in outcomes}
    hban_branch = by_field[("issuer:cik:0000049196", "operating_branch")]
    assert hban_branch.result == "agree"
    assert by_field[("issuer:cik:0000829224", "negative_theme:semiconductors")].result == "agree"
    assert by_field[("issuer:cik:0000829224", "negative_theme:cloud-software")].result == "disagree"


def _fy_fact(val: int | Decimal, *, end: str = "2025-12-31", filed: str = "2026-02-20") -> dict[str, Any]:
    from datetime import timedelta

    end_date = date.fromisoformat(end)
    start_date = end_date - timedelta(days=364)
    return {
        "units": {
            "USD": [
                {
                    "val": float(val) if isinstance(val, Decimal) else val,
                    "start": start_date.isoformat(),
                    "end": end,
                    "filed": filed,
                    "accn": f"0001111111{str(end_date.year)[2:]}000001",
                    "form": "10-K",
                    "fp": "FY",
                }
            ]
        }
    }


def test_hybrid_insurer_gross_profit_and_vendor_oracle_agree() -> None:
    """Hybrid health insurers align SEC extraction and independent oracle (#2012)."""
    from types import SimpleNamespace

    from data_engine.datahub.capture_core.sec_financial_adapter import build_bundle, insurance_pre_claims_profit
    from data_engine.datahub.oracle_outcomes import AGREE, compare_independent_parse
    from data_engine.quality import vendor_oracle
    from factors.snapshot_inputs import OperatingBranch

    cutoff = date(2026, 4, 1)
    cases = [
        # (name, tags, expected_gp)
        (
            "ci_hybrid",
            {
                "Revenues": _fy_fact(274_900_000_000),
                "PolicyholderBenefitsAndClaimsIncurredNet": _fy_fact(34_349_000_000),
                "CostOfGoodsAndServicesSold": _fy_fact(214_991_000_000),
                "BenefitsLossesAndExpenses": _fy_fact(265_700_000_000),
            },
            Decimal("25560000000"),
        ),
        (
            "cnc_direct_gp",
            {
                "Revenues": _fy_fact(194_777_000_000),
                "PolicyholderBenefitsAndClaimsIncurredNet": _fy_fact(157_702_000_000),
                "GrossProfit": _fy_fact(14_209_000_000),
            },
            Decimal("14209000000"),
        ),
        (
            "unh_hybrid",
            {
                "Revenues": _fy_fact(447_567_000_000),
                "PolicyholderBenefitsAndClaimsIncurredNet": _fy_fact(313_995_000_000),
                "CostOfGoodsAndServicesSold": _fy_fact(50_655_000_000),
            },
            Decimal("82917000000"),
        ),
        (
            "elv_hybrid",
            {
                "Revenues": _fy_fact(199_125_000_000),
                "PolicyholderBenefitsAndClaimsIncurredNet": _fy_fact(148_223_000_000),
                "CostOfGoodsAndServicesSold": _fy_fact(21_178_000_000),
                "BenefitsLossesAndExpenses": _fy_fact(192_415_000_000),
            },
            Decimal("29724000000"),
        ),
        (
            "pnc_total_expenses_only_no_double_subtract",
            {
                "Revenues": _fy_fact(50_000_000_000),
                "BenefitsLossesAndExpenses": _fy_fact(42_000_000_000),
                "CostOfGoodsAndServicesSold": _fy_fact(5_000_000_000),
            },
            Decimal("8000000000"),
        ),
    ]
    for name, us_gaap, expected in cases:
        facts = {"facts": {"us-gaap": us_gaap}}
        ins = insurance_pre_claims_profit(facts, cutoff)
        assert ins is not None and ins.value == expected, name
        bundle = build_bundle(facts, cutoff, OperatingBranch.INSURANCE)
        assert bundle.gross_profit == expected, name
        witness = vendor_oracle.gross_profit(facts, cutoff, branch=OperatingBranch.INSURANCE)
        assert witness is not None and witness.value == expected, name
        snapshot = SimpleNamespace(
            issuer_id=f"issuer:{name}",
            operating_branch=OperatingBranch.INSURANCE,
            gross_profit=SimpleNamespace(
                value=bundle.gross_profit,
                confidence=Decimal("0.9"),
                input_id="obs:1",
                unit="USD",
            ),
        )
        outcome = compare_independent_parse(
            snapshot,  # type: ignore[arg-type]
            "gross_profit",
            facts,
            cutoff=cutoff,
            tolerance=Decimal("0.1"),
        )
        assert outcome.result == AGREE, name


def test_persist_peg_consensus_nodes_marks_not_applicable_from_reason_registry(monkeypatch: Any) -> None:
    """PEG node persistence uses registries.v1.json NOT_APPLICABLE instead of hardcoding unavailable (#2012)."""
    from types import SimpleNamespace

    from data_engine.datahub import strategy_bridge

    captured: list[tuple[Any, ...]] = []
    monkeypatch.setattr(strategy_bridge, "execute_many", lambda _c, _sql, rows: captured.extend(rows))
    evaluated = [
        SimpleNamespace(
            issuer_id="issuer:neg-earn",
            peg_consensus=None,
            peg_consensus_rank=None,
            peg_consensus_confidence=None,
            peg_consensus_reason_codes=("growth_convention_unsourced:analyst_consensus",),
            peg_geometric_cagr=None,
            peg_geometric_cagr_rank=None,
            peg_geometric_cagr_confidence=None,
            peg_geometric_cagr_reason_codes=("non_positive_earnings",),
            peg_guidance=None,
            peg_guidance_rank=None,
            peg_guidance_confidence=None,
            peg_guidance_reason_codes=("non_positive_growth",),
        )
    ]
    strategy_bridge._persist_peg_consensus_nodes(
        object(),  # type: ignore[arg-type]
        capture_run_id="capture-run:" + ("0" * 64),
        cutoff=datetime(2026, 12, 7, tzinfo=UTC),
        evaluated=evaluated,  # type: ignore[arg-type]
    )
    by_node = {row[3]: row[8] for row in captured}
    assert by_node["peg_consensus"] == "unavailable"
    assert by_node["peg_geometric_cagr"] == "not_applicable"
    assert by_node["peg_guidance"] == "not_applicable"


def test_gross_profit_rejects_stale_prior_year_when_revenue_is_newer() -> None:
    """Historical GrossProfit or COGS must never pair with newer revenue (#2012)."""
    from data_engine.quality import vendor_oracle

    cutoff = date(2026, 4, 1)
    facts: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": _fy_fact(67_357_000_000, end="2025-12-31", filed="2026-02-20"),
                "GrossProfit": _fy_fact(24_287_000_000, end="2018-12-31", filed="2019-02-20"),
                "CostOfRevenue": _fy_fact(12_000_000_000, end="2018-12-31", filed="2019-02-20"),
            }
        }
    }
    assert gross_profit(facts, cutoff) is None
    assert vendor_oracle.gross_profit(facts, cutoff) is None


def test_bank_tce_preferred_intangibles_ppp_and_stale_guardrails() -> None:
    """Banks resolve NII+NoninterestIncome PPP, finite/other intangibles, APIC preferred, and fresh TCE (#2012)."""
    from data_engine.datahub.capture_core.executor import FetchSuccess
    from data_engine.datahub.capture_core.sec_financial_adapter import (
        SecFinancialFactAdapter,
        SecTarget,
        build_bundle,
        pre_provision_profit,
        tangible_common_equity_components,
    )
    from factors.snapshot_inputs import OperatingBranch

    cutoff = date(2026, 4, 1)
    # 1. FITB/RF-style PPP via InterestIncomeExpenseNet + NoninterestIncome - NoninterestExpense
    #    and FiniteLivedIntangibleAssetsNet without IndefiniteLivedIntangibleAssetsExcludingGoodwill
    #    plus PreferredStockValueOutstanding and PreferredStockIncludingAdditionalPaidInCapital.
    facts_regional: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": _fy_fact(50_000_000_000, end="2019-12-31", filed="2020-02-20"),
                "RevenuesNetOfInterestExpense": _fy_fact(83_699_000_000, end="2025-12-31", filed="2026-02-20"),
                "NoninterestExpense": _fy_fact(54_842_000_000, end="2025-12-31", filed="2026-02-20"),
                "Assets": _fy_fact(2_148_631_000_000, end="2025-12-31", filed="2026-02-20"),
                "StockholdersEquity": _fy_fact(181_117_000_000, end="2025-12-31", filed="2026-02-20"),
                "Goodwill": _fy_fact(24_967_000_000, end="2025-12-31", filed="2026-02-20"),
                "FiniteLivedIntangibleAssetsNet": _fy_fact(935_000_000, end="2025-12-31", filed="2026-02-20"),
                "PreferredStockIncludingAdditionalPaidInCapital": _fy_fact(
                    25_992_000_000, end="2025-12-31", filed="2026-02-20"
                ),
            }
        }
    }
    bundle = build_bundle(facts_regional, cutoff, OperatingBranch.FINANCIAL)
    assert bundle.pre_provision_profit == Decimal("28857000000")
    assert bundle.preferred_stock_value == Decimal("25992000000")
    assert bundle.intangible_assets_net_excluding_goodwill == Decimal("935000000")

    # Even though non-bank `Revenues` ended in 2019, `bank_net_revenue` is 2025-12-31 -> NOT stale!
    target = SecTarget(
        cik=72971,
        cutoff=cutoff,
        issuer_id="issuer:wfc",
        instrument_id="inst:wfc",
        listing_id="listing:xnys:wfc",
        operating_branch=OperatingBranch.FINANCIAL,
        ticker="WFC",
        sic="6021",
    )
    from data_engine.contracts.datahub import CaptureWorkItem

    work_item = CaptureWorkItem(
        campaign_id="capture-campaign:" + ("1" * 64),
        source_request_id="source-request:" + ("2" * 64),
        schedule_policy_id="schedule-policy:" + ("3" * 64),
    )
    adapter = SecFinancialFactAdapter(
        {work_item.work_item_id: target},
        lambda _cik, _cut, _br: bundle,
    )
    outcome = adapter.fetch(work_item)
    assert isinstance(outcome, FetchSuccess)
    assert outcome.record.payload["pre_provision_profit"] == "28857000000"
    assert outcome.record.payload.get("operating_period_stale") is None

    # 2. NII + NoninterestIncome without RevenuesNetOfInterestExpense + PreferredStockValueOutstanding + OtherIntangibleAssetsNet
    facts_nii: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "InterestIncomeExpenseNet": _fy_fact(5_991_000_000, end="2025-12-31", filed="2026-02-20"),
                "NoninterestIncome": _fy_fact(2_175_000_000, end="2025-12-31", filed="2026-02-20"),
                "NoninterestExpense": _fy_fact(5_015_000_000, end="2025-12-31", filed="2026-02-20"),
                "StockholdersEquity": _fy_fact(19_043_000_000, end="2025-12-31", filed="2026-02-20"),
                "Goodwill": _fy_fact(5_733_000_000, end="2025-12-31", filed="2026-02-20"),
                "OtherIntangibleAssetsNet": _fy_fact(752_000_000, end="2025-12-31", filed="2026-02-20"),
                "PreferredStockValueOutstanding": _fy_fact(2_731_000_000, end="2025-12-31", filed="2026-02-20"),
            }
        }
    }
    ppp = pre_provision_profit(facts_nii, cutoff)
    assert ppp is not None and ppp.value == Decimal("3151000000")
    tce = tangible_common_equity_components(facts_nii, cutoff, OperatingBranch.FINANCIAL)
    assert tce.preferred_stock_value is not None and tce.preferred_stock_value.value == Decimal("2731000000")
    assert tce.intangible_assets is not None and tce.intangible_assets.value == Decimal("752000000")

    # 3. TCE must NOT fall back to 2014 when latest StockholdersEquity is 2025 and 2025 intangibles are missing.
    facts_stale_tce: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": {
                    "units": {
                        "USD": [
                            *_fy_fact(29_000_000_000, end="2025-12-31", filed="2026-02-20")["units"]["USD"],
                            *_fy_fact(12_000_000_000, end="2014-12-31", filed="2015-02-20")["units"]["USD"],
                        ]
                    }
                },
                "Goodwill": {
                    "units": {
                        "USD": [
                            *_fy_fact(8_000_000_000, end="2025-12-31", filed="2026-02-20")["units"]["USD"],
                            *_fy_fact(3_500_000_000, end="2014-12-31", filed="2015-02-20")["units"]["USD"],
                        ]
                    }
                },
                "IntangibleAssetsNetExcludingGoodwill": _fy_fact(42_000_000, end="2014-12-31", filed="2015-02-20"),
            }
        }
    }
    stale_tce = tangible_common_equity_components(facts_stale_tce, cutoff, OperatingBranch.FINANCIAL)
    assert stale_tce.period_end is None
    assert stale_tce.stockholders_equity is not None
    assert stale_tce.stockholders_equity.value == Decimal("29000000000")
    assert stale_tce.goodwill is not None
    assert stale_tce.goodwill.value == Decimal("8000000000")


def test_resolve_ruleset_upgrades_older_default_series_version() -> None:
    """DB head pinned at production-topt-concepts:v6 automatically upgrades to DEFAULT_RULESET (v7) (#2012)."""
    from data_engine.contracts.concept_mapping import ConceptMappingRuleset
    from data_engine.datahub.capture_core.concept_mapping import DEFAULT_RULESET, resolve_ruleset

    mappings_payload = DEFAULT_RULESET.model_dump(mode="json")["mappings"]
    old_payload = ConceptMappingRuleset.model_validate(
        {"version": "production-topt-concepts:v6", "mappings": mappings_payload}
    ).model_dump(mode="json")

    class _Conn:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._payload = payload

        def execute(self, _sql: str, _params: Any = None) -> Any:
            class _R:
                def __init__(self, payload: dict[str, Any]) -> None:
                    self._payload = payload

                def fetchone(self) -> tuple[dict[str, Any]]:
                    return (self._payload,)

            return _R(self._payload)

    assert resolve_ruleset(_Conn(old_payload)).version == DEFAULT_RULESET.version  # type: ignore[arg-type]
    custom_payload = ConceptMappingRuleset.model_validate(
        {"version": "production-topt-concepts:v99", "mappings": mappings_payload}
    ).model_dump(mode="json")
    assert resolve_ruleset(_Conn(custom_payload)).version == "production-topt-concepts:v99"  # type: ignore[arg-type]


def test_moomoo_gross_profit_failover_guardrails_and_single_origin_honesty() -> None:
    """Governed GP failover populates operating companies cleanly while blocking REITs/utilities/mismatches and preserving single-origin confidence (#2012)."""
    from data_engine.contracts.datahub import CaptureWorkItem
    from data_engine.datahub.capture_core.executor import FetchSuccess
    from data_engine.datahub.capture_core.sec_financial_adapter import (
        FinancialFactAssertion,
        FinancialFactCorroboratingOrigin,
        SecFinancialFactAdapter,
        SecTarget,
        build_bundle,
    )
    from data_engine.datahub.confidence_report import FinancialObservation, financial_origins
    from factors.snapshot_inputs import OperatingBranch
    from truealpha_contracts.models import DataSource

    cutoff = date(2026, 7, 1)
    sec_facts: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": _fy_fact(67_357_000_000, end="2026-05-31", filed="2026-06-20"),
                "Assets": _fy_fact(150_000_000_000, end="2026-05-31", filed="2026-06-20"),
            }
        }
    }
    bundle = build_bundle(sec_facts, cutoff, OperatingBranch.NON_FINANCIAL)
    assert bundle.gross_profit is None

    def _run_fetch(
        *,
        sic: str | None,
        mm_rev: str,
        mm_gp: str,
        known_day: date = date(2026, 6, 25),
        currency: str | None = "USD",
    ) -> FetchSuccess:
        assertion = FinancialFactAssertion(
            raw_bytes=b"{}",
            period_end=date(2026, 5, 31),
            values={"revenue": Decimal(mm_rev), "gross_profit": Decimal(mm_gp)},
            by_period_end={date(2026, 5, 31): {"revenue": Decimal(mm_rev), "gross_profit": Decimal(mm_gp)}},
            knowable_at=datetime.combine(known_day, datetime.min.time(), tzinfo=UTC),
            currency=currency,
        )
        origin = FinancialFactCorroboratingOrigin(
            origin="moomoo-financials",
            parser_version="moomoo-financials:v1",
            mapping_version="moomoo-financials:v1",
            fetch=lambda _tk, _c: assertion,
            raw_source=DataSource.MOOMOO,
        )
        target = SecTarget(
            cik=1341439,
            cutoff=cutoff,
            issuer_id="issuer:orcl",
            instrument_id="inst:orcl",
            listing_id="listing:xnys:orcl",
            operating_branch=OperatingBranch.NON_FINANCIAL,
            ticker="ORCL",
            sic=sic,
        )
        work_item = CaptureWorkItem(
            campaign_id="capture-campaign:" + ("1" * 64),
            source_request_id="source-request:" + ("2" * 64),
            schedule_policy_id="schedule-policy:" + ("3" * 64),
        )
        adapter = SecFinancialFactAdapter(
            {work_item.work_item_id: target},
            lambda _cik, _cut, _br: bundle,
            corroborating_origins=(origin,),
        )
        out = adapter.fetch(work_item)
        assert isinstance(out, FetchSuccess)
        return out

    # Allowed: operating software company (SIC 7372) with matching revenue
    ok = _run_fetch(sic="7372", mm_rev="67357000000", mm_gp="44336000000")
    assert ok.record.payload["gross_profit"] == "44336000000"
    assert ok.record.payload["gross_profit_origin"] == "moomoo-financials"
    validated = FinancialFactPayload.model_validate(ok.record.payload)
    assert validated.gross_profit_origin == "moomoo-financials"
    assert ok.record.payload["operating_period_end"] == "2026-05-31"
    assert "operating_period_stale" not in ok.record.payload
    # Confidence report must see strictly 1 origin (moomoo-financials), never two_origins_agree!
    origins = financial_origins(
        [
            FinancialObservation(
                primary=True,
                origin_source="sec",
                origin_id="origin:sec-company-facts:v1",
                payload=ok.record.payload,
                knowable_at=ok.transaction_time,
                observation_id="obs:sec",
            ),
            FinancialObservation(
                primary=False,
                origin_source="moomoo",
                origin_id="moomoo-financials",
                payload=ok.corroborations[0].record.payload,
                knowable_at=ok.corroborations[0].transaction_time,
                observation_id="obs:mm",
            ),
        ]
    )
    assert [(o.origin_id, o.value) for o in origins["gross_profit"]] == [("moomoo-financials", "44336000000")]
    assert len(origins["revenue"]) == 2

    # Blocked: GAAP non-GP industries (utility, REIT), unknown SIC, missing currency, and revenue/GP bounds
    assert _run_fetch(sic="4931", mm_rev="67357000000", mm_gp="44336000000").record.payload["gross_profit"] is None
    assert _run_fetch(sic="6798", mm_rev="67357000000", mm_gp="44336000000").record.payload["gross_profit"] is None
    assert _run_fetch(sic=None, mm_rev="67357000000", mm_gp="44336000000").record.payload["gross_profit"] is None
    assert (
        _run_fetch(sic="7372", mm_rev="67357000000", mm_gp="44336000000", currency=None).record.payload["gross_profit"]
        is None
    )
    assert _run_fetch(sic="7372", mm_rev="50000000000", mm_gp="44336000000").record.payload["gross_profit"] is None
    assert _run_fetch(sic="7372", mm_rev="67357000000", mm_gp="70000000000").record.payload["gross_profit"] is None
    assert _run_fetch(sic="7372", mm_rev="65000000000", mm_gp="66000000000").record.payload["gross_profit"] is None


def test_bank_tce_handles_core_deposit_indefinite_combined_shared_date_and_no_separate_intangibles() -> None:
    """Verify bank TCE date alignment, indefinite-only, CoreDeposit, GoodwillAndIntangible subtraction, and zero-intangible fallback (#2025, #2012)."""
    from data_engine.datahub.capture_core.sec_financial_adapter import tangible_common_equity_components
    from factors.snapshot_inputs import OperatingBranch

    cutoff = date(2026, 8, 1)

    # 1. CoreDepositIntangibleAssetsNet + shared recent date <= 400d when newer Q2 equity omits intangibles
    facts_shared_core: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": {
                    "units": {
                        "USD": [
                            *_fy_fact(55_000_000_000, end="2026-06-30", filed="2026-07-25")["units"]["USD"],
                            *_fy_fact(54_000_000_000, end="2025-12-31", filed="2026-02-20")["units"]["USD"],
                        ]
                    }
                },
                "Goodwill": {
                    "units": {
                        "USD": [
                            *_fy_fact(10_000_000_000, end="2026-06-30", filed="2026-07-25")["units"]["USD"],
                            *_fy_fact(10_000_000_000, end="2025-12-31", filed="2026-02-20")["units"]["USD"],
                        ]
                    }
                },
                "CoreDepositIntangibleAssetsNet": _fy_fact(420_000_000, end="2025-12-31", filed="2026-02-20"),
            }
        }
    }
    res_core = tangible_common_equity_components(facts_shared_core, cutoff, OperatingBranch.FINANCIAL)
    assert res_core.period_end == date(2025, 12, 31)
    assert res_core.intangible_basis == "CoreDepositIntangibleAssetsNet"
    assert res_core.intangible_assets is not None and res_core.intangible_assets.value == Decimal("420000000")

    # 2. Indefinite-lived intangibles only (without FiniteLivedIntangibleAssetsNet)
    facts_indef: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": _fy_fact(40_000_000_000, end="2025-12-31", filed="2026-02-20"),
                "Goodwill": _fy_fact(8_000_000_000, end="2025-12-31", filed="2026-02-20"),
                "IndefiniteLivedIntangibleAssetsExcludingGoodwill": _fy_fact(
                    300_000_000, end="2025-12-31", filed="2026-02-20"
                ),
            }
        }
    }
    res_indef = tangible_common_equity_components(facts_indef, cutoff, OperatingBranch.FINANCIAL)
    assert res_indef.intangible_basis == "IndefiniteLivedIntangibleAssetsExcludingGoodwill"
    assert res_indef.intangible_assets is not None and res_indef.intangible_assets.value == Decimal("300000000")

    # 3. GoodwillAndIntangibleAssetsNet - Goodwill
    facts_combined: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": _fy_fact(50_000_000_000, end="2025-12-31", filed="2026-02-20"),
                "Goodwill": _fy_fact(9_000_000_000, end="2025-12-31", filed="2026-02-20"),
                "GoodwillAndIntangibleAssetsNet": _fy_fact(9_650_000_000, end="2025-12-31", filed="2026-02-20"),
            }
        }
    }
    res_comb = tangible_common_equity_components(facts_combined, cutoff, OperatingBranch.FINANCIAL)
    assert res_comb.intangible_basis == "GoodwillAndIntangibleAssetsNet-Goodwill"
    assert res_comb.intangible_assets is not None and res_comb.intangible_assets.value == Decimal("650000000")

    # 4. Zero separate intangible tags reported anywhere -> equity_minus_goodwill_no_separate_intangibles
    facts_no_sep: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": _fy_fact(30_000_000_000, end="2025-12-31", filed="2026-02-20"),
                "Goodwill": _fy_fact(5_000_000_000, end="2025-12-31", filed="2026-02-20"),
            }
        }
    }
    res_none = tangible_common_equity_components(facts_no_sep, cutoff, OperatingBranch.FINANCIAL)
    assert res_none.intangible_basis == "equity_minus_goodwill_no_separate_intangibles"
    assert res_none.intangible_assets is not None and res_none.intangible_assets.value == Decimal("0")

    # 5. Bank never filed Goodwill + has StockholdersEquity (with and without intangibles) -> valid TCE (#2066)
    facts_no_gw_with_intangibles: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": _fy_fact(12_000_000_000, end="2025-12-31", filed="2026-02-20"),
                "CoreDepositIntangibleAssetsNet": _fy_fact(150_000_000, end="2025-12-31", filed="2026-02-20"),
            }
        }
    }
    res_no_gw_int = tangible_common_equity_components(facts_no_gw_with_intangibles, cutoff, OperatingBranch.FINANCIAL)
    assert res_no_gw_int.period_end == date(2025, 12, 31)
    assert res_no_gw_int.stockholders_equity is not None and res_no_gw_int.stockholders_equity.value == Decimal(
        "12000000000"
    )
    assert res_no_gw_int.goodwill is not None and res_no_gw_int.goodwill.value == Decimal("0")
    assert res_no_gw_int.intangible_assets is not None and res_no_gw_int.intangible_assets.value == Decimal("150000000")
    assert res_no_gw_int.intangible_basis == "CoreDepositIntangibleAssetsNet"

    facts_no_gw_no_int: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": _fy_fact(8_000_000_000, end="2025-12-31", filed="2026-02-20"),
            }
        }
    }
    res_no_gw_plain = tangible_common_equity_components(facts_no_gw_no_int, cutoff, OperatingBranch.FINANCIAL)
    assert res_no_gw_plain.period_end == date(2025, 12, 31)
    assert res_no_gw_plain.goodwill is not None and res_no_gw_plain.goodwill.value == Decimal("0")
    assert res_no_gw_plain.intangible_assets is not None and res_no_gw_plain.intangible_assets.value == Decimal("0")
    assert res_no_gw_plain.intangible_basis == "equity_no_goodwill_no_separate_intangibles"

    # 6. Stale historical intangibles with never-filed Goodwill still stays None (respects lookback window)
    facts_no_gw_stale_int: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "StockholdersEquity": _fy_fact(8_000_000_000, end="2025-12-31", filed="2026-02-20"),
                "IntangibleAssetsNetExcludingGoodwill": _fy_fact(42_000_000, end="2014-12-31", filed="2015-02-20"),
            }
        }
    }
    stale_no_gw = tangible_common_equity_components(facts_no_gw_stale_int, cutoff, OperatingBranch.FINANCIAL)
    assert stale_no_gw.period_end is None
    assert stale_no_gw.stockholders_equity is not None
    assert stale_no_gw.stockholders_equity.value == Decimal("8000000000")


def test_vendor_oracle_datetime_cutoff_respects_accession_knowable_instant() -> None:
    """vendor_oracle uses knowable_instant(ACCESSION, filed) <= cutoff for datetime cutoffs (#2060)."""
    from datetime import timedelta

    from data_engine.datahub.capture_core.source_registrations import AsOfAxis, knowable_instant
    from data_engine.quality import vendor_oracle

    filed_day = date(2026, 2, 20)
    accession_instant = knowable_instant(AsOfAxis.ACCESSION, filed_day)
    facts: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": _fy_fact(67_357_000_000, end="2025-12-31", filed=filed_day.isoformat()),
            }
        }
    }

    assert vendor_oracle.revenue(facts, accession_instant - timedelta(seconds=1)) is None
    at_accession = vendor_oracle.revenue(facts, accession_instant)
    assert at_accession is not None and at_accession.value == Decimal("67357000000")
    by_date = vendor_oracle.revenue(facts, filed_day)
    assert by_date is not None and by_date.value == Decimal("67357000000")


def test_oracle_observation_fetch_sql_excludes_failover_and_passes_exact_cutoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """independent_parse_outcomes excludes served_by_failover rows and preserves exact datetime cutoff (#2060)."""
    from decimal import Decimal

    from data_engine.datahub import oracle_outcomes
    from factors.snapshot_inputs import (
        CellQualityInput,
        CoreSnapshotInput,
        MarketValueComponent,
        MetricAvailability,
        MetricFreshness,
        MetricInput,
        OperatingBranch,
    )

    sql_lower = oracle_outcomes._OBSERVATION_FETCH_SQL.lower()
    assert "served_by_failover" in sql_lower and "is null" in sql_lower

    filed_day = date(2026, 2, 20)
    exact_cutoff = datetime(2026, 2, 20, 12, 0, tzinfo=UTC)
    facts: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": _fy_fact(10_000_000_000, end="2025-12-31", filed=filed_day.isoformat()),
            }
        }
    }
    obs_ids = tuple(f"normalized-observation:{ch * 64}" for ch in ("0", "1", "2", "3"))
    knowable = datetime(2026, 2, 20, 10, 0, tzinfo=UTC)

    class _FakeResult:
        def fetchall(self) -> list[tuple[Any, ...]]:
            return [(obs_ids[0], 42, "USD")]

    class _FakeConnection:
        def execute(self, *_args: object, **_kwargs: object) -> _FakeResult:
            return _FakeResult()

    monkeypatch.setattr(oracle_outcomes, "stored_document", lambda _conn, _fetch_id: facts)

    rev_metric = MetricInput(
        input_id=obs_ids[0],
        metric="revenue",
        value=Decimal("10000000000"),
        confidence=Decimal("0.9"),
        knowable_at=knowable,
        freshness=MetricFreshness.FRESH,
        availability=MetricAvailability.AVAILABLE,
    )
    price_metric = MetricInput(
        input_id=obs_ids[1],
        metric="market_price",
        value=Decimal("100"),
        confidence=Decimal("0.9"),
        knowable_at=knowable,
        freshness=MetricFreshness.FRESH,
        availability=MetricAvailability.AVAILABLE,
    )
    shares_metric = MetricInput(
        input_id=obs_ids[2],
        metric="shares_outstanding",
        value=Decimal("1000000"),
        confidence=Decimal("0.9"),
        knowable_at=knowable,
        freshness=MetricFreshness.FRESH,
        availability=MetricAvailability.AVAILABLE,
    )
    factor_input = CoreSnapshotInput(
        snapshot_id="topt-core-snapshot:" + ("1" * 64),
        run_id="capture-run:" + ("2" * 64),
        release_manifest_id="release-manifest:" + ("3" * 64),
        universe_id="topt",
        universe_version="1",
        universe_sha256="4" * 64,
        cutoff=exact_cutoff,
        issuer_id="issuer:test",
        instrument_id="security:test",
        listing_id="listing:test",
        operating_branch=OperatingBranch.NON_FINANCIAL,
        observation_ids=obs_ids,
        cell_inputs=tuple(
            CellQualityInput(
                input_id=obs_id,
                confidence=Decimal("0.9"),
                knowable_at=knowable,
                freshness=MetricFreshness.FRESH,
            )
            for obs_id in obs_ids
        ),
        gross_profit=None,
        total_assets=None,
        headcount=None,
        revenue=rev_metric,
        pre_provision_profit=None,
        market_value_components=(
            MarketValueComponent(
                instrument_id="security:test",
                listing_id="listing:test",
                market_price=price_metric,
                shares_outstanding=shares_metric,
            ),
        ),
    )
    outcomes = oracle_outcomes.independent_parse_outcomes(_FakeConnection(), exact_cutoff, [factor_input])  # type: ignore[arg-type]
    rev_outcome = next(o for o in outcomes if o.field == "revenue")
    assert rev_outcome.result == oracle_outcomes.NOT_COMPARABLE
    assert rev_outcome.reason == oracle_outcomes.NO_ORACLE_VALUE
    assert rev_outcome.period == "2026-02-20"


def test_ifrs_full_usd_resolution_and_eur_currency_honesty() -> None:
    """USD ifrs-full filers resolve GP/Revenue/Assets while EUR 20-F filers report currency=EUR and CURRENCY_MISMATCH (#1606)."""
    from data_engine.datahub.capture_core.materialization import _price_in_financial_currency
    from data_engine.datahub.capture_core.sec_financial_adapter import build_bundle
    from factors.snapshot_inputs import CoreReasonCode, OperatingBranch

    cutoff = date(2026, 4, 1)

    def _eur_fy_fact(val: int, *, end: str, filed: str) -> dict[str, Any]:
        return {
            "units": {
                "EUR": [
                    {
                        "val": val,
                        "start": f"{end[:4]}-01-01",
                        "end": end,
                        "filed": filed,
                        "accn": "000111111126000099",
                        "form": "20-F",
                        "fp": "FY",
                    }
                ]
            }
        }

    tri_facts: dict[str, Any] = {
        "facts": {
            "ifrs-full": {
                "Revenue": _fy_fact(7_500_000_000, end="2025-12-31", filed="2026-03-01"),
                "CostOfSales": _fy_fact(3_000_000_000, end="2025-12-31", filed="2026-03-01"),
                "GrossProfit": _fy_fact(4_500_000_000, end="2025-12-31", filed="2026-03-01"),
                "Assets": _fy_fact(20_000_000_000, end="2025-12-31", filed="2026-03-01"),
            }
        }
    }
    tri_bundle = build_bundle(tri_facts, cutoff, OperatingBranch.NON_FINANCIAL)
    assert tri_bundle.currency == "USD"
    assert tri_bundle.revenue == Decimal("7500000000")
    assert tri_bundle.gross_profit == Decimal("4500000000")
    assert tri_bundle.total_assets == Decimal("20000000000")

    asml_facts: dict[str, Any] = {
        "facts": {
            "ifrs-full": {
                "Revenue": _eur_fy_fact(28_000_000_000, end="2025-12-31", filed="2026-02-15"),
                "CostOfSales": _eur_fy_fact(13_500_000_000, end="2025-12-31", filed="2026-02-15"),
                "GrossProfit": _eur_fy_fact(14_500_000_000, end="2025-12-31", filed="2026-02-15"),
                "Assets": _eur_fy_fact(45_000_000_000, end="2025-12-31", filed="2026-02-15"),
            }
        }
    }
    asml_bundle = build_bundle(asml_facts, cutoff, OperatingBranch.NON_FINANCIAL)
    assert asml_bundle.currency == "EUR"
    assert asml_bundle.revenue is None
    assert asml_bundle.gross_profit is None
    assert asml_bundle.total_assets is None

    price_val, price_reason = _price_in_financial_currency(
        "listing:xnas:asml",
        asml_bundle.currency or "USD",
        type("Price", (), {"currency": "USD", "close": Decimal("900.0")})(),
    )
    assert price_val is None
    assert price_reason is CoreReasonCode.CURRENCY_MISMATCH
