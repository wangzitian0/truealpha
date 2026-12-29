"""Materialize prompt-driven Xiaohongshu 1080x1440 HTML cards into `mart.research_card_artifacts` (#44)."""

from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg import Connection
from psycopg.types.json import Jsonb
from truealpha_runtime.access import AccessContext, AuthenticationMethod, PrincipalKind
from truealpha_runtime.research_cards import (
    CardKind,
    ResearchCard,
    build_card,
    build_strategy_context_from_report,
    enrich_card_metadata,
    paginate_card_series,
    render_card_json,
)
from truealpha_runtime.research_report import (
    ReportSectionKind,
    ResearchReport,
    ResearchReportKind,
    ResearchReportRequest,
    build_research_report,
)
from truealpha_runtime.research_report_mart import MartResearchReadRepository

from data_engine.config import settings
from data_engine.sources.llm import (
    ModelCapacityRefused,
    ModelContextLimitError,
    ModelHTTPError,
    ModelOutputTruncated,
    Transport,
    generate_xhs_card_html,
)

logger = logging.getLogger(__name__)


def _service_access_context(now: datetime) -> AccessContext:
    return AccessContext(
        context_id="ctx:data-engine:xhs-cards",
        principal_id="principal:data-engine",
        tenant_id="tenant:system",
        session_id="session:data-engine",
        authentication_method=AuthenticationMethod.SERVICE_IDENTITY,
        principal_kind=PrincipalKind.SERVICE,
        issued_at=now,
        expires_at=now + timedelta(days=1),
    )


def persist_card_artifact(
    connection: Connection[Any],
    *,
    run_id: str,
    card: ResearchCard,
    subject_key: str,
    convention: str,
    universe: str,
    html: str,
    render_mode: str,
    model: str | None,
    model_invocation_ref: str | None,
    prompt_sha256: str,
) -> None:
    """Persist a verified Xiaohongshu HTML card row into `mart.research_card_artifacts`."""
    card_payload = json.loads(render_card_json(card))
    connection.execute(
        """
        insert into mart.research_card_artifacts (
            run_id,
            card_id,
            card_kind,
            subject_key,
            convention,
            universe,
            cutoff_at,
            card_json,
            html,
            render_mode,
            model,
            model_invocation_ref,
            prompt_sha256
        )
        values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        on conflict (run_id, card_kind, subject_key, convention, universe) do nothing
        """,
        (
            run_id,
            card.card_id,
            card.card_kind.value,
            subject_key,
            convention,
            universe,
            card.cutoff_at,
            Jsonb(card_payload),
            html,
            render_mode,
            model,
            model_invocation_ref,
            prompt_sha256,
        ),
    )


def _artifact_exists(
    connection: Connection[Any],
    *,
    run_id: str,
    card_kind: CardKind,
    subject_key: str,
    convention: str,
    universe: str,
) -> bool:
    if card_kind is CardKind.ETF:
        existing = connection.execute(
            """
            select 1 from mart.research_card_artifacts
            where run_id = %s and card_kind = %s and subject_key = %s and convention = %s
            """,
            (run_id, card_kind.value, subject_key, convention),
        ).fetchone()
    else:
        existing = connection.execute(
            """
            select 1 from mart.research_card_artifacts
            where run_id = %s and card_kind = %s and subject_key = %s and convention = %s and universe = %s
            """,
            (run_id, card_kind.value, subject_key, convention, universe),
        ).fetchone()
    return existing is not None


def _is_capacity_limit_error(exc: BaseException) -> bool:
    if isinstance(exc, ModelCapacityRefused):
        return exc.transient
    if isinstance(exc, ModelHTTPError):
        return exc.status_code == 429 or exc.provider_code == "1302"
    return False


def _materialize_card_list(
    connection: Connection[Any],
    cards_to_generate: list[tuple[str, str, ResearchCard]],
    *,
    convention: str,
    universe: str,
    now: datetime,
    transport: Transport | None = None,
) -> dict[str, int]:
    written = 0
    model_rendered = 0
    failed_count = 0
    capacity_limited = 0
    skipped_existing = 0

    def _commit_if_needed() -> None:
        if not getattr(connection, "autocommit", False) and callable(getattr(connection, "commit", None)):
            connection.commit()

    def _rollback_if_needed() -> None:
        if not getattr(connection, "autocommit", False) and callable(getattr(connection, "rollback", None)):
            connection.rollback()

    for card_run_id, subject_key, card in cards_to_generate:
        if _artifact_exists(
            connection,
            run_id=card_run_id,
            card_kind=card.card_kind,
            subject_key=subject_key,
            convention=convention,
            universe=universe,
        ):
            skipped_existing += 1
            continue
        # Decouple LLM HTTP I/O + staging.model_invocations audit commit from persist_card_artifact
        # savepoints so card validation or artifact persistence rollbacks never drop model_invocations.
        try:
            outcome = generate_xhs_card_html(
                connection,
                card=card,
                transport=transport,
                now=lambda: now,
            )
        except (ValueError, ModelHTTPError, ModelOutputTruncated, ModelContextLimitError) as exc:
            _commit_if_needed()
            if _is_capacity_limit_error(exc):
                capacity_limited += 1
            else:
                failed_count += 1
            logger.warning(
                "research_card_artifacts failed LLM card generation for %s (%s): %s",
                subject_key,
                card.card_kind.value,
                exc,
            )
            continue
        except Exception as exc:  # noqa: BLE001
            _rollback_if_needed()
            if _is_capacity_limit_error(exc):
                capacity_limited += 1
            else:
                failed_count += 1
            logger.warning(
                "research_card_artifacts failed LLM card generation for %s (%s): %s",
                subject_key,
                card.card_kind.value,
                exc,
            )
            continue
        _commit_if_needed()

        has_tx = callable(getattr(connection, "transaction", None))
        tx_ctx = connection.transaction() if has_tx else nullcontext()
        try:
            with tx_ctx:
                persist_card_artifact(
                    connection,
                    run_id=card_run_id,
                    card=card,
                    subject_key=subject_key,
                    convention=convention,
                    universe=universe,
                    html=outcome.html,
                    render_mode=outcome.render_mode,
                    model=outcome.model,
                    model_invocation_ref=outcome.invocation_id,
                    prompt_sha256=outcome.prompt_sha256,
                )
            _commit_if_needed()
        except Exception as exc:  # noqa: BLE001
            if not has_tx:
                _rollback_if_needed()
            failed_count += 1
            logger.warning(
                "research_card_artifacts failed card persistence for %s (%s): %s",
                subject_key,
                card.card_kind.value,
                exc,
            )
            continue
        written += 1
        if outcome.render_mode == "model_glm":
            model_rendered += 1

    result: dict[str, int] = {
        "written": written,
        "model_glm": model_rendered,
        "failed": failed_count,
        "skipped_existing": skipped_existing,
    }
    if capacity_limited > 0:
        result["capacity_limited"] = capacity_limited
    return result


def fallback_existing_count(connection: Connection[Any], *, run_id: str | None = None) -> int:
    """Count legacy deterministic_fallback artifacts still residing in active consumer `mart.served_head`."""
    if not hasattr(connection, "execute"):
        return 0
    try:
        row = connection.execute(
            """
            select count(*)::int
            from mart.research_card_artifacts a
            join mart.served_head h on h.run_id = a.run_id
            join mart.served_artifact sa on sa.artifact_key = h.artifact_key
            where a.render_mode = 'deterministic_fallback'
              and h.run_id is not null
              and sa.served_to = 'consumers'
              and (%s::text is null or a.run_id = %s)
            """,
            (run_id, run_id),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return 0
    if row is None:
        return 0
    return int(row[0] if isinstance(row, tuple) else row.get("count", 0))


def _first_card_page(card: ResearchCard) -> ResearchCard:
    if card.card_kind not in (CardKind.RANKING, CardKind.STRATEGY_SUMMARY):
        return card
    pages = paginate_card_series(card)
    return pages[0] if pages else card


def _lacks_strategy_data(report: ResearchReport) -> bool:
    """Every subject is a placeholder for a missing strategy run. A card row is immutable, so
    such a card is never written: it would keep the real card of this run out for good."""
    missing = {"strategy_run_unavailable", "subject_not_in_strategy_run"}
    return bool(report.subjects) and all(
        any(missing.intersection(section.reason_codes) for section in getattr(subject, "sections", ()))
        for subject in report.subjects
    )


def _single_card_report_spec(
    card_kind: CardKind,
    subject_key: str,
) -> tuple[ResearchReportKind, tuple[str, ...], tuple[ReportSectionKind, ...], str]:
    clean_subject = subject_key.strip() or "theme:large_model_value"
    if card_kind is CardKind.COMPANY:
        return (
            ResearchReportKind.COMPANY,
            (clean_subject,),
            (ReportSectionKind.OPERATING_EFFICIENCY, ReportSectionKind.VALUATION, ReportSectionKind.STRATEGY_SUMMARY),
            clean_subject,
        )
    if card_kind is CardKind.SUPPLY_CHAIN:
        return (
            ResearchReportKind.COMPANY,
            (clean_subject,),
            (ReportSectionKind.SUPPLY_CHAIN, ReportSectionKind.STRATEGY_SUMMARY),
            clean_subject,
        )
    if card_kind is CardKind.ETF:
        return (
            ResearchReportKind.ETF,
            (clean_subject,),
            (ReportSectionKind.ETF_VIRTUAL_COMPANY, ReportSectionKind.VALUATION),
            clean_subject,
        )
    return (
        ResearchReportKind.THEME_RANKING,
        ("theme:large_model_value",),
        (ReportSectionKind.VALUATION, ReportSectionKind.STRATEGY_SUMMARY, ReportSectionKind.RANKING),
        "theme:large_model_value",
    )


def materialize_single_research_card(
    connection: Connection[Any],
    *,
    run_id: str,
    cutoff: datetime,
    card_kind: CardKind,
    subject_key: str,
    convention: str = "historical_cagr",
    universe: str = "all",
    database_url: str | None = None,
    transport: Transport | None = None,
) -> dict[str, int]:
    """Materialize one governed Xiaohongshu HTML card through the verified LLM path."""
    db_url = database_url or settings.database_url
    repository = MartResearchReadRepository(database_url=db_url)
    now = datetime.now(UTC)
    context = _service_access_context(now)
    strategy_id = "large_model_value_v0"

    report_kind, targets, sections, effective_subject = _single_card_report_spec(card_kind, subject_key)
    req = ResearchReportRequest(
        report_kind=report_kind,
        target_entity_ids=targets,
        cutoff_at=cutoff,
        section_kinds=sections,
        strategy_id=strategy_id,
        capture_run_id=run_id,
    )
    report = build_research_report(req, repository, context=context)
    if _lacks_strategy_data(report):
        logger.warning("research_card_artifacts has no strategy data for %s (%s)", subject_key, run_id)
        return {"written": 0, "model_glm": 0, "failed": 1, "skipped_existing": 0}
    card = build_card(report, card_kind)
    strategy_ctx = (
        build_strategy_context_from_report(report, strategy_id=strategy_id)
        if card_kind in (CardKind.RANKING, CardKind.STRATEGY_SUMMARY, CardKind.COMPARISON)
        else None
    )
    card = enrich_card_metadata(card, report, strategy_context=strategy_ctx)
    card = _first_card_page(card)
    return _materialize_card_list(
        connection,
        [(run_id, effective_subject, card)],
        convention=convention,
        universe=universe,
        now=now,
        transport=transport,
    )


def materialize_head_research_cards(
    connection: Connection[Any],
    *,
    run_id: str,
    cutoff: datetime,
    universe: str,
    convention: str = "historical_cagr",
    max_entities: int = 25,
    include_strategy_summary: bool = True,
    database_url: str | None = None,
    transport: Transport | None = None,
) -> dict[str, int]:
    """Build and materialize governed Xiaohongshu 1080x1440 HTML cards (`ranking`,
    `strategy_summary`, top `company`, and `etf` cards) for `run_id` using `sources/llm.py`.
    """
    db_url = database_url or settings.database_url
    repository = MartResearchReadRepository(database_url=db_url)
    now = datetime.now(UTC)
    context = _service_access_context(now)

    cards_to_generate: list[tuple[str, str, ResearchCard]] = []
    strategy_id = "large_model_value_v0"
    build_failed = 0
    top_subject_ids: list[str] = []

    ranking_req = ResearchReportRequest(
        report_kind=ResearchReportKind.THEME_RANKING,
        target_entity_ids=("theme:large_model_value",),
        cutoff_at=cutoff,
        section_kinds=(ReportSectionKind.VALUATION, ReportSectionKind.STRATEGY_SUMMARY, ReportSectionKind.RANKING),
        strategy_id=strategy_id,
        capture_run_id=run_id,
    )
    try:
        ranking_report = build_research_report(ranking_req, repository, context=context)
        if _lacks_strategy_data(ranking_report):
            raise ValueError("the head has no strategy data")
        ranking_card = build_card(ranking_report, CardKind.RANKING)
        ranking_ctx = build_strategy_context_from_report(ranking_report, strategy_id=strategy_id)
        ranking_card = enrich_card_metadata(ranking_card, ranking_report, strategy_context=ranking_ctx)
        ranking_card = _first_card_page(ranking_card)
        cards_to_generate.append((run_id, "theme:large_model_value", ranking_card))

        if include_strategy_summary:
            summary_card = build_card(ranking_report, CardKind.STRATEGY_SUMMARY)
            summary_card = enrich_card_metadata(summary_card, ranking_report, strategy_context=ranking_ctx)
            summary_card = _first_card_page(summary_card)
            cards_to_generate.append((run_id, "theme:large_model_value", summary_card))

        top_subject_ids = [s.subject_id for s in ranking_report.subjects[:max_entities] if s.subject_id]
    except Exception as exc:  # noqa: BLE001
        build_failed += 1
        logger.warning(
            "research_card_artifacts failed building ranking report for %s (%s): %s",
            universe,
            run_id,
            exc,
        )

    for subject_id in top_subject_ids:
        company_req = ResearchReportRequest(
            report_kind=ResearchReportKind.COMPANY,
            target_entity_ids=(subject_id,),
            cutoff_at=cutoff,
            section_kinds=(
                ReportSectionKind.OPERATING_EFFICIENCY,
                ReportSectionKind.VALUATION,
                ReportSectionKind.STRATEGY_SUMMARY,
            ),
            strategy_id=strategy_id,
            capture_run_id=run_id,
        )
        try:
            company_report = build_research_report(company_req, repository, context=context)
            company_card = build_card(company_report, CardKind.COMPANY)
            company_card = enrich_card_metadata(company_card, company_report)
            cards_to_generate.append((run_id, subject_id, company_card))
        except Exception as exc:  # noqa: BLE001
            build_failed += 1
            logger.warning(
                "research_card_artifacts failed building company report for %s (%s): %s",
                subject_id,
                run_id,
                exc,
            )

    etf_run_id = run_id
    etf_rows = connection.execute(
        """
        select distinct fund_id, cutoff
        from mart.fund_virtual_company
        where run_id = %s
        order by fund_id
        limit %s
        """,
        (run_id, max_entities),
    ).fetchall()
    if not etf_rows:
        governed_etf = connection.execute(
            """
            select f.run_id
            from mart.fund_virtual_company f
            join mart.served_head h on h.run_id = f.run_id
            join mart.served_artifact sa on sa.artifact_key = h.artifact_key
            where h.run_id is not null and sa.served_to = 'consumers'
            order by f.cutoff desc nulls last, h.advanced_at desc nulls last, h.sequence desc nulls last, f.run_id desc
            limit 1
            """
        ).fetchone()
        if governed_etf is not None:
            etf_run_id = str(governed_etf[0] if isinstance(governed_etf, tuple) else governed_etf["run_id"])
            etf_rows = connection.execute(
                """
                select distinct fund_id, cutoff
                from mart.fund_virtual_company
                where run_id = %s
                order by fund_id
                limit %s
                """,
                (etf_run_id, max_entities),
            ).fetchall()

    for row in etf_rows:
        if isinstance(row, tuple):
            fund_id = str(row[0])
            row_cutoff = row[1] if len(row) > 1 and row[1] is not None else cutoff
        else:
            fund_id = str(row["fund_id"])
            row_cutoff = row.get("cutoff") or cutoff
        etf_req = ResearchReportRequest(
            report_kind=ResearchReportKind.ETF,
            target_entity_ids=(fund_id,),
            cutoff_at=row_cutoff,
            section_kinds=(ReportSectionKind.ETF_VIRTUAL_COMPANY, ReportSectionKind.VALUATION),
            strategy_id=strategy_id,
        )
        try:
            etf_report = build_research_report(etf_req, repository, context=context)
            etf_card = build_card(etf_report, CardKind.ETF)
            etf_card = enrich_card_metadata(etf_card, etf_report)
            cards_to_generate.append((etf_run_id, fund_id, etf_card))
        except Exception as exc:  # noqa: BLE001
            build_failed += 1
            logger.warning(
                "research_card_artifacts failed building etf report for %s (%s): %s",
                fund_id,
                etf_run_id,
                exc,
            )

    counts = _materialize_card_list(
        connection,
        cards_to_generate,
        convention=convention,
        universe=universe,
        now=now,
        transport=transport,
    )
    if build_failed > 0:
        counts["failed"] = counts.get("failed", 0) + build_failed
    return counts
