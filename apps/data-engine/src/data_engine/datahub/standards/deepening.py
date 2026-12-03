"""Uncertainty-driven escalated deepening orchestrator (#1994)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any

from truealpha_contracts.confidence_bands import confidence_band_thresholds
from truealpha_contracts.ports import RawObjectStore

from data_engine.contracts.standards import STANDARDS
from data_engine.datahub._helpers import safe_fetchone, single_origin_confidence
from data_engine.datahub.canonical_issuer import CanonicalIssuer
from data_engine.datahub.capture_core.source_registrations import AsOfAxis, knowable_instant
from data_engine.datahub.standards.backfill import resolve_issuers
from data_engine.datahub.standards.filing_extraction import (
    extract_headcount,
    filing_plain_text,
    latest_annual_filing,
)
from data_engine.datahub.standards.planner import (
    DeepeningCandidate,
    UniverseIssuer,
    deepening_cells,
)
from data_engine.datahub.standards.supply_chain_extraction import persist_extracted_supply_chain_edges
from data_engine.sources import llm, model_decoding, sec
from data_engine.sources.gateway import SourceGateway


@dataclass
class DeepeningReport:
    universe: str
    cutoff: datetime
    candidates: int = 0
    resolved: int = 0
    deferred: int = 0
    tokens_used: int = 0
    cells: list[dict[str, Any]] = field(default_factory=list)


def record_company_guidance(
    connection: Any,
    *,
    cik: int,
    metric_basis: str,
    growth_pct: Decimal,
    fiscal_period: str | None,
    knowable_at: datetime,
    evidence_ref: str,
    evidence_quote: str,
    extractor: str,
    confidence: Decimal,
) -> int | None:
    """Append one verbatim-verified management guidance fact to staging."""
    row = connection.execute(
        "insert into staging.company_guidance_facts ("
        "cik, metric_basis, growth_pct, fiscal_period, knowable_at, "
        "evidence_ref, evidence_quote, extractor, confidence"
        ") values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning id",
        (
            cik,
            metric_basis,
            growth_pct,
            fiscal_period,
            knowable_at,
            evidence_ref,
            evidence_quote[:400],
            extractor,
            confidence,
        ),
    ).fetchone()
    return int(row[0]) if row and row[0] is not None else None


def _tokens_for_delta(invocation: llm.ModelInvocation | None) -> int:
    if invocation is None or invocation.replayed:
        return 0
    return int((invocation.prompt_tokens or 0) + (invocation.completion_tokens or 0))


def _latest_token_id(connection: Any) -> int:
    row = safe_fetchone(connection, "select coalesce(max(id), 0) from staging.model_invocations")
    return int(row[0]) if row and row[0] is not None else 0


def _tokens_spent_since(connection: Any, since_id: int) -> int:
    row = safe_fetchone(
        connection,
        "select coalesce(sum(coalesce(prompt_tokens, 0) + coalesce(completion_tokens, 0)), 0) "
        "from staging.model_invocations where id > %s",
        (since_id,),
    )
    return int(row[0]) if row and row[0] is not None else 0


def _deepen_one_candidate(
    connection: Any,
    candidate: DeepeningCandidate,
    *,
    cutoff: datetime,
    http: Any,
    gateway: SourceGateway,
    store: RawObjectStore | None,
    object_store: Any | None,
    transport: llm.Transport | None,
    model: str,
) -> tuple[str, int]:
    issuer = candidate.issuer
    if issuer.cik is None:
        return "deferred", 0
    before_id = _latest_token_id(connection)
    decoding = model_decoding.V2
    if candidate.standard in ("employees_total", "headcount"):
        outcome = extract_headcount(
            issuer.cik,
            connection=connection,
            http=http,
            gateway=gateway,
            standard=STANDARDS["employees_total"],
            cutoff=cutoff,
            write=True,
            store=store,
            model_transport=transport,
            issuer_label=f"{issuer.ticker} ({issuer.issuer_id})",
            allow_full_filing_fallback=True,
            model=model,
            decoding=decoding,
            exact_decoding_replay=True,
        )
        spent = _tokens_spent_since(connection, before_id)
        return ("resolved" if outcome.status in ("resolved", "already_recorded") else "deferred"), spent

    if candidate.standard == "supply_chain":
        canon = CanonicalIssuer(
            issuer_id=issuer.issuer_id,
            legacy_id=issuer.issuer_id,
            ticker=issuer.ticker,
        )
        edges = persist_extracted_supply_chain_edges(
            connection,
            issuers=[canon],
            cutoff=cutoff,
            object_store=object_store,
            model=model,
            decoding=decoding,
            exact_decoding_replay=True,
        )
        spent = _tokens_spent_since(connection, before_id)
        return ("resolved" if edges > 0 else "deferred"), spent

    if candidate.standard == "company_guidance":
        doc = latest_annual_filing(issuer.cik, http=http, gateway=gateway, cutoff=cutoff)
        if doc is None:
            return "deferred", 0
        plain_text = filing_plain_text(doc.body)
        extraction = llm.extract_company_guidance(
            connection,
            cik=issuer.cik,
            accession=doc.accession,
            form=doc.form,
            issuer_label=f"{issuer.ticker} ({issuer.issuer_id})",
            filing_text=plain_text,
            caller="uncertainty-deepening:company_guidance",
            standard="company_guidance",
            persist=True,
            transport=transport,
            model=model,
            decoding=decoding,
            exact_decoding_replay=True,
        )
        spent = _tokens_spent_since(connection, before_id) or _tokens_for_delta(extraction.invocation)
        if extraction.growth_pct is None or not extraction.metric_basis:
            return "deferred", spent
        conf = single_origin_confidence(
            case_id=f"company-guidance:{issuer.cik}:{doc.accession}",
            provider_id="origin:llm-extractor:v1",
            lineage="sec-10k",
            evidence_id=f"accession:{doc.accession}",
            fallback_prior_id="origin:sec-10k:v1",
            semantic_mapping_quality=Decimal("0.90"),
        )
        record_company_guidance(
            connection,
            cik=issuer.cik,
            metric_basis=extraction.metric_basis,
            growth_pct=extraction.growth_pct,
            fiscal_period=extraction.fiscal_period,
            knowable_at=knowable_instant(AsOfAxis.ACCESSION, doc.filing_date),
            evidence_ref=f"accession={doc.accession} form={doc.form} invocation={extraction.invocation.invocation_id}",
            evidence_quote=extraction.evidence_quote,
            extractor=extraction.extractor,
            confidence=conf,
        )
        return "resolved", spent

    return "deferred", 0


def run_uncertainty_deepening(
    connection: Any,
    *,
    universe: str = "topt",
    cutoff: datetime,
    confidence_threshold: Decimal = confidence_band_thresholds()[1],
    max_cells: int = 8,
    token_budget: int = 200_000,
    http: Any = None,
    gateway: SourceGateway | None = None,
    store: RawObjectStore | None = None,
    object_store: Any | None = None,
    transport: llm.Transport | None = None,
    issuers: Sequence[UniverseIssuer] | None = None,
    log: Callable[[str], None] = print,
) -> DeepeningReport:
    """Spend governed V2/strong-model tokens on uncertain or missing cells within `token_budget`."""
    report = DeepeningReport(universe=universe, cutoff=cutoff)
    if not llm.is_configured():
        return report
    gw = gateway or SourceGateway(connection, caller=f"uncertainty-deepening:{universe}")
    resolved_issuers = (
        list(issuers)
        if issuers is not None
        else resolve_issuers(connection, universe, gateway=gw, http=http, cutoff=cutoff)
    )
    selected = deepening_cells(
        connection,
        resolved_issuers,
        cutoff=cutoff,
        confidence_threshold=confidence_threshold,
        max_cells=max_cells,
    )
    report.candidates = len(selected)
    if not selected:
        return report

    model = llm.strong_model()
    own_http = http is None
    client = sec.client() if own_http else http
    try:
        for candidate in selected:
            if report.tokens_used >= token_budget:
                report.deferred += 1
                report.cells.append(
                    {
                        "issuer_id": candidate.issuer.issuer_id,
                        "standard": candidate.standard,
                        "reason": candidate.reason,
                        "status": "deferred_budget",
                        "tokens": 0,
                    }
                )
                continue
            status, spent = _deepen_one_candidate(
                connection,
                candidate,
                cutoff=cutoff,
                http=client,
                gateway=gw,
                store=store,
                object_store=object_store,
                transport=transport,
                model=model,
            )
            connection.commit()
            report.tokens_used += spent
            if status == "resolved":
                report.resolved += 1
            else:
                report.deferred += 1
            report.cells.append(
                {
                    "issuer_id": candidate.issuer.issuer_id,
                    "ticker": candidate.issuer.ticker,
                    "standard": candidate.standard,
                    "reason": candidate.reason,
                    "status": status,
                    "tokens": spent,
                }
            )
            log(
                f"deepening {candidate.issuer.ticker} {candidate.standard} ({candidate.reason}): {status} tokens={spent}"
            )
    finally:
        if own_http and client is not None:
            client.close()
    return report
