"""Unit tests for #1959: strategy_history performance caches, PIT equivalence, and universe launch tags."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

import pytest
from data_engine.datahub import _helpers
from data_engine.datahub.capture_core.concept_mapping import DEFAULT_RULESET
from data_engine.datahub.capture_core.headcount import InMemoryHeadcountExtractor
from data_engine.datahub.capture_core.sec_financial_adapter import IndexedFacts, build_bundle, prune_company_facts
from data_engine.datahub.price_series import DailyCloseIndex
from data_engine.datahub.share_basis import COVER, share_count_as_of, share_count_concepts
from data_engine.datahub.standards import filing_extraction as fe
from data_engine.datahub.standards import listing_unit_ratio as lur
from data_engine.datahub.strategy_history import HistoryIssuer, _ChunkedFactsLoader
from data_engine.lanes.standards import history_run_config
from data_engine.run_launcher import UNIVERSE_TAG, launch_tags
from factors.snapshot_inputs import OperatingBranch

pytestmark = pytest.mark.contract


def test_cover_ratio_reader_reuses_http_and_caches_submissions_and_parsed_accessions(monkeypatch: Any) -> None:
    http_creations = 0
    submissions_fetches = 0
    archive_fetches = 0
    cover_parse_calls = 0

    class _FakeHttpCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_a: object) -> None:
            return None

    from data_engine.sources import sec

    def _fake_client() -> _FakeHttpCtx:
        nonlocal http_creations
        http_creations += 1
        return _FakeHttpCtx()

    monkeypatch.setattr(sec, "client", _fake_client)

    def _fake_fetch_bytes(_http: Any, _gw: Any, endpoint: str, _url: str, *, key: Any) -> bytes:
        nonlocal submissions_fetches, archive_fetches
        if endpoint == "submissions":
            submissions_fetches += 1
            return (
                b'{"filings":{"recent":{"form":["10-K","10-K"],"filingDate":["2025-02-15","2024-02-15"],'
                b'"accessionNumber":["0000100000-25-000002","0000100000-24-000001"],'
                b'"primaryDocument":["k25.htm","k24.htm"]},"files":[]}}'
            )
        archive_fetches += 1
        return b"<html><body>Common Stock $0.01 AKAM The Nasdaq Global Select Market</body></html>"

    monkeypatch.setattr(fe, "_fetch_bytes_via_gateway", _fake_fetch_bytes)

    orig_parse_cover = lur.parse_cover_document

    def _counting_parse_cover(body: bytes) -> tuple[Any, ...]:
        nonlocal cover_parse_calls
        cover_parse_calls += 1
        return orig_parse_cover(body)

    monkeypatch.setattr(lur, "parse_cover_document", _counting_parse_cover)

    cutoffs = [
        date(2024, 3, 31),
        date(2024, 6, 30),
        date(2024, 9, 30),
        date(2025, 3, 31),
        date(2025, 6, 30),
        date(2025, 9, 30),
    ]
    with lur.CoverRatioReader() as reader:
        results = [reader(100000, c, "AKAM") for c in cutoffs]
        # Raw HTML bodies must be released immediately after cover parsing while still reusing parsed covers.
        assert all(doc.body == b"" for doc in reader._document_cache.values())
        for extra_cik in range(200001, 200007):
            reader(extra_cik, date(2025, 3, 31), "AKAM")
        cached_ciks = {cik for cik, _ in reader._submissions_cache}
        assert len(cached_ciks) <= lur.CoverRatioReader._MAX_SUBMISSION_CIKS

    assert len(results) == 6
    assert http_creations == 1
    assert submissions_fetches == 7
    # Only 2 unique annual accessions for CIK 100000 + 1 each for the 6 extra CIKs.
    assert archive_fetches == 8
    assert cover_parse_calls == 8


def test_indexed_facts_matches_raw_dict_build_bundle_bit_identically() -> None:
    payload: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 1000,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                                "fy": 2023,
                                "fp": "FY",
                            },
                            {
                                "val": 1250,
                                "filed": "2025-02-12",
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                                "fy": 2024,
                                "fp": "FY",
                            },
                        ]
                    }
                },
                "GrossProfit": {
                    "units": {
                        "USD": [
                            {
                                "val": 600,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 780,
                                "filed": "2025-02-12",
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                },
                "Assets": {
                    "units": {
                        "USD": [
                            {
                                "val": 2000,
                                "filed": "2024-02-10",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 2400,
                                "filed": "2025-02-12",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                },
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 500,
                                "filed": "2024-02-10",
                                "end": "2024-01-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 300,
                                "filed": "2025-02-12",
                                "end": "2025-01-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                                "segment": {"axis": "ClassA"},
                            },
                        ]
                    }
                }
            },
        }
    }
    indexed = IndexedFacts(payload)
    for cutoff in (date(2024, 3, 1), date(2025, 2, 11), date(2025, 3, 1)):
        raw_bundle = build_bundle(payload, cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b"{}")
        idx_bundle = build_bundle(indexed, cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b"{}")
        assert idx_bundle == raw_bundle


def test_daily_close_index_matches_sql_pit_semantics() -> None:
    t0 = datetime(2025, 1, 2, 21, 0, tzinfo=UTC)
    t1_old = datetime(2025, 1, 3, 21, 0, tzinfo=UTC)
    t1_future_restated = datetime(2025, 1, 10, 21, 0, tzinfo=UTC)
    t2 = datetime(2025, 1, 6, 21, 0, tzinfo=UTC)
    # Ordered by symbol, trading_date asc, recorded_at desc (newer revision first for 2025-01-03).
    index = DailyCloseIndex.from_rows(
        [
            ("AKAM", date(2025, 1, 2), Decimal("90.00"), t0),
            ("AKAM", date(2025, 1, 3), Decimal("91.50"), t1_future_restated),
            ("AKAM", date(2025, 1, 3), Decimal("91.00"), t1_old),
            ("AKAM", date(2025, 1, 6), Decimal("95.00"), t2),
        ]
    )
    # Same-day cutoff must not look ahead to trading_date == cutoff_date.
    assert index.lookup("AKAM", datetime(2025, 1, 6, 22, 0, tzinfo=UTC)) == (Decimal("91.00"), t1_old)
    # Cutoff after future restatement sees newer recorded_at revision for 2025-01-03.
    assert index.lookup("AKAM", datetime(2025, 1, 11, 0, 0, tzinfo=UTC)) == (Decimal("95.00"), t2)
    assert index.lookup("AKAM", datetime(2025, 1, 4, 0, 0, tzinfo=UTC)) == (Decimal("91.00"), t1_old)
    assert index.lookup("AKAM", datetime(2025, 1, 2, 23, 59, tzinfo=UTC)) is None


def test_standard_history_backfill_launch_tags_carry_universe_for_run_launcher() -> None:
    cfg = history_run_config("2026-11-30T09:07:00+00:00", "universe-list:sp500")
    tags = launch_tags("standard_history_backfill_pipeline", {}, cfg.to_config_dict(), instance=None)
    assert tags[UNIVERSE_TAG] == "universe-list:sp500"


def test_parse_cover_document_matches_individual_extractors() -> None:
    body = (
        b"<html><body>"
        b"<ix:nonNumeric name='us-gaap:AccountingPoliciesTextBlock' contextRef='c0'>Long note text</ix:nonNumeric>"
        b"<ix:nonNumeric name='dei:EntityRegistrantName' contextRef='c0'>Acme Holdings Ltd</ix:nonNumeric>"
        b"<ix:nonNumeric name='dei:Security12bTitle' contextRef='c1'>American Depositary Shares</ix:nonNumeric>"
        b"<ix:nonNumeric name='dei:TradingSymbol' contextRef='c1'>ACME</ix:nonNumeric>"
        b"<ix:nonNumeric name='dei:Security12bTitle' contextRef='c2'>Senior Notes due 2030</ix:nonNumeric>"
        b"<ix:nonNumeric name='dei:TradingSymbol' contextRef='c2'>ACME30</ix:nonNumeric>"
        b"</body></html>"
    )
    assert lur.parse_cover_document(body) == (
        lur.cover_securities(body),
        lur.cover_titles(body),
        lur.cover_registrants(body),
    )


def test_in_memory_headcount_extractor_matches_priority_pit_and_eligibility() -> None:
    acc = "accession=000010000025000001 filed=2025-02-15"
    old_acc = "accession=000010000024000001 filed=2024-02-15"
    rows = [
        # Retired/ineligible rows must be ignored.
        (
            100,
            Decimal("999"),
            datetime(2025, 2, 16, tzinfo=UTC),
            "curated-10k-2025",
            old_acc,
            date(2024, 12, 31),
            "0.9",
        ),
        (
            100,
            Decimal("888"),
            datetime(2025, 2, 16, tzinfo=UTC),
            "10k-extraction",
            "missing-citation",
            date(2024, 12, 31),
            "0.9",
        ),
        # Eligible rows in SQL order (priority then newest knowable_at).
        (100, Decimal("1200"), datetime(2025, 2, 15, tzinfo=UTC), "10k-extraction", acc, date(2024, 12, 31), "0.85"),
        (
            100,
            Decimal("1100"),
            datetime(2024, 2, 15, tzinfo=UTC),
            "10k-extraction",
            old_acc,
            date(2023, 12, 31),
            "0.85",
        ),
    ]
    extractor = InMemoryHeadcountExtractor.from_rows(rows)
    fact_2025 = extractor(100, date(2025, 3, 1))
    assert fact_2025 is not None and fact_2025.value == Decimal("1200")
    fact_2024 = extractor(100, date(2024, 3, 1))
    assert fact_2024 is not None and fact_2024.value == Decimal("1100")
    assert extractor(100, date(2023, 12, 31)) is None
    assert extractor(999, date(2025, 3, 1)) is None


def test_prune_company_facts_preserves_bundle_and_share_basis() -> None:
    payload: dict[str, Any] = {
        "cik": 100000,
        "entityName": "Acme Corp",
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 1000,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            }
                        ]
                    }
                },
                "UnusedNoiseConcept": {"units": {"USD": [{"val": 999, "filed": "2024-02-10", "end": "2023-12-31"}]}},
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 500,
                                "filed": "2024-02-10",
                                "end": "2024-01-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            }
                        ]
                    }
                },
                "EntityNumberOfEmployees": {
                    "units": {"pure": [{"val": 42, "filed": "2024-02-10", "end": "2023-12-31"}]}
                },
            },
        },
    }
    pruned = prune_company_facts(payload, DEFAULT_RULESET)
    assert "UnusedNoiseConcept" not in pruned["facts"]["us-gaap"]
    assert "EntityNumberOfEmployees" in pruned["facts"]["dei"]
    cutoff = date(2024, 3, 1)
    assert build_bundle(IndexedFacts(pruned), cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b"") == build_bundle(
        payload, cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b""
    )
    cover_concepts, statement_concepts = share_count_concepts(DEFAULT_RULESET)
    basis = share_count_as_of(
        {"filed": "2024-02-10", "accession": "0001-24-000001", "period_end": "2024-01-31"},
        Decimal("500"),
        [IndexedFacts(pruned)],
        cover_concepts=cover_concepts,
        statement_concepts=statement_concepts,
        filed_fallback=date(2024, 2, 10),
    )
    assert basis.kind == COVER


def test_single_origin_confidence_cache_matches_uncached_and_preserves_validation() -> None:
    import pytest
    from pydantic import ValidationError

    _helpers._SINGLE_ORIGIN_CONFIDENCE_CACHE.clear()
    c1 = _helpers.single_origin_confidence(
        case_id="cell:revenue:A",
        provider_id="origin:sec-company-facts:v1",
        lineage="sec-company-facts",
        evidence_id="obs:revenue",
        extra_reason_codes=("reason:single_origin",),
    )
    c2 = _helpers.single_origin_confidence(
        case_id="cell:revenue:B",
        provider_id="origin:sec-company-facts:v1",
        lineage="sec-company-facts",
        evidence_id="obs:revenue:2",
        extra_reason_codes=("reason:single_origin",),
    )
    assert c1 == c2

    # Different sample_conformance or provider must produce uncached/distinct confidence where applicable.
    c3 = _helpers.single_origin_confidence(
        case_id="cell:close:A",
        provider_id="origin:twelve-data:v1",
        lineage="twelve-data",
        evidence_id="obs:close",
        sample_conformance=Decimal("0.90"),
    )
    assert c3 != c1

    with pytest.raises(ValidationError):
        _helpers.single_origin_confidence(
            case_id="cell:bad",
            provider_id="origin:sec-company-facts:v1",
            lineage="sec-company-facts",
            evidence_id="obs:bad",
            freshness=Decimal("1.5"),
        )


def test_indexed_facts_prefix_snapshots_match_raw_dict_across_restatements_and_headcount() -> None:
    payload: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 1000,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                                "fy": 2023,
                                "fp": "FY",
                            },
                            {
                                "val": 1050,
                                "filed": "2024-08-01",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000002",
                                "form": "10-K/A",
                                "fy": 2023,
                                "fp": "FY",
                            },
                            {
                                "val": 1250,
                                "filed": "2025-02-12",
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                                "fy": 2024,
                                "fp": "FY",
                            },
                        ]
                    }
                },
                "Assets": {
                    "units": {
                        "USD": [
                            {
                                "val": 2000,
                                "filed": "2024-02-10",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 2100,
                                "filed": "2024-05-01",
                                "end": "2024-03-31",
                                "accn": "0001-24-000003",
                                "form": "10-Q",
                            },
                            {
                                "val": 2400,
                                "filed": "2025-02-12",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                },
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 300,
                                "filed": "2024-05-01",
                                "end": "2024-03-31",
                                "accn": "0001-24-000003",
                                "form": "10-Q",
                                "segment": {"axis": "ClassA"},
                            },
                            {
                                "val": 500,
                                "filed": "2025-02-12",
                                "end": "2025-01-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                },
                "EntityNumberOfEmployees": {
                    "units": {
                        "pure": [
                            {
                                "val": 120,
                                "filed": "2024-02-10",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 145,
                                "filed": "2025-02-12",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                },
            },
        }
    }
    indexed = IndexedFacts(payload)
    for cutoff in (
        date(2024, 1, 1),
        date(2024, 3, 1),
        date(2024, 6, 1),
        date(2024, 9, 1),
        date(2025, 3, 1),
    ):
        assert build_bundle(indexed, cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b"{}") == build_bundle(
            payload, cutoff, OperatingBranch.NON_FINANCIAL, raw_bytes=b"{}"
        )


def test_cover_ratio_reader_persistent_cache_skips_archive_download_and_degrades_without_table(
    monkeypatch: Any,
) -> None:
    stored_rows: dict[tuple[int, str, str], tuple[Any, ...]] = {}

    class _FakeCursor:
        def __init__(self, result: list[tuple[Any, ...]]) -> None:
            self._result = result

        def fetchone(self) -> tuple[Any, ...] | None:
            return self._result[0] if self._result else None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return self._result

    class _FakeTx:
        def __enter__(self) -> None:
            return None

        def __exit__(self, *_a: object) -> None:
            return None

    class _FakeConnection:
        def __init__(self, *, with_table: bool) -> None:
            self.with_table = with_table

        def transaction(self) -> _FakeTx:
            return _FakeTx()

        def cursor(self) -> Any:
            return _FakeTx()

        def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
            normalized = " ".join(sql.lower().split())
            if "to_regclass" in normalized and (
                (params and params[0] == "staging.sec_filing_covers")
                or "to_regclass('staging.sec_filing_covers')" in normalized
            ):
                return _FakeCursor([(self.with_table,)])
            if "from staging.sec_filing_covers" in normalized:
                parser_version, ciks = params
                return _FakeCursor(
                    [row for (cik, _acc, pv), row in stored_rows.items() if pv == parser_version and cik in ciks]
                )
            if "insert into staging.sec_filing_covers" in normalized:
                import json as _json

                cik, acc, pv, form, fdate, pdoc, sec_j, tit_j, reg_j = params
                stored_rows.setdefault(
                    (int(cik), str(acc), str(pv)),
                    (
                        int(cik),
                        str(acc),
                        str(form),
                        fdate,
                        str(pdoc),
                        _json.loads(sec_j),
                        _json.loads(tit_j),
                        _json.loads(reg_j),
                    ),
                )
                return _FakeCursor([])
            raise AssertionError(f"unexpected SQL: {sql}")

    # 1. Missing table degrades cleanly without raising.
    no_table_conn = _FakeConnection(with_table=False)
    monkeypatch.setattr(_helpers, "has_table", lambda conn, name: getattr(conn, "with_table", False))
    assert lur.load_cached_covers(no_table_conn, [100000]) == {}

    class _FakeHttpCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_a: object) -> None:
            return None

    from data_engine.sources import sec

    monkeypatch.setattr(sec, "client", lambda: _FakeHttpCtx())

    archive_fetches = 0
    cover_parse_calls = 0

    def _fake_fetch_bytes(_http: Any, _gw: Any, endpoint: str, _url: str, *, key: Any) -> bytes:
        nonlocal archive_fetches
        if endpoint == "submissions":
            return (
                b'{"filings":{"recent":{"form":["10-K"],"filingDate":["2025-02-15"],'
                b'"accessionNumber":["0000100000-25-000002"],"primaryDocument":["k25.htm"]},"files":[]}}'
            )
        archive_fetches += 1
        return b"<html><body><ix:nonNumeric name='dei:TradingSymbol' contextRef='c1'>AKAM</ix:nonNumeric><ix:nonNumeric name='dei:Security12bTitle' contextRef='c1'>Common Stock</ix:nonNumeric></body></html>"

    monkeypatch.setattr(fe, "_fetch_bytes_via_gateway", _fake_fetch_bytes)

    orig_parse = lur.parse_cover_document

    def _counting_parse(body: bytes) -> tuple[Any, ...]:
        nonlocal cover_parse_calls
        cover_parse_calls += 1
        return orig_parse(body)

    monkeypatch.setattr(lur, "parse_cover_document", _counting_parse)

    # 2. First reader misses persistent cache -> fetches & parses once, persists row.
    with_table_conn = _FakeConnection(with_table=True)
    with lur.CoverRatioReader(connection=with_table_conn, preload_ciks=[100000]) as reader1:
        r1 = reader1(100000, date(2025, 3, 31), "AKAM")
    assert archive_fetches == 1
    assert cover_parse_calls == 1
    assert len(stored_rows) == 1

    # 3. Second reader preloads persistent cache -> 0 archive downloads & 0 parses.
    with lur.CoverRatioReader(connection=with_table_conn, preload_ciks=[100000]) as reader2:
        r2 = reader2(100000, date(2025, 3, 31), "AKAM")
    assert archive_fetches == 1
    assert cover_parse_calls == 1
    assert r2 == r1


def test_chunked_facts_loader_prefetch_returns_pruned_indexed_facts_and_releases_buffer(monkeypatch: Any) -> None:
    import json as _json

    from data_engine import raw_store

    class _Conn:
        def execute(self, _sql: str, _params: tuple[Any, ...]) -> Any:
            class _Res:
                def fetchall(self) -> list[tuple[Any, ...]]:
                    return [
                        ("companyfacts:CIK0000000101", "s3://b/101.json", "a" * 64, 128, "application/json"),
                        ("companyfacts:CIK0000000102", "s3://b/102.json", "b" * 64, 128, "application/json"),
                    ]

            return _Res()

    issuers = [
        HistoryIssuer("iss:1", "inst:1", "list:1", "T1", 101, OperatingBranch.NON_FINANCIAL),
        HistoryIssuer("iss:2", "inst:2", "list:2", "T2", 102, OperatingBranch.NON_FINANCIAL),
    ]
    sample = _json.dumps(
        {
            "cik": 101,
            "facts": {"us-gaap": {"UnusedNoise": {"units": {"USD": []}}}},
        }
    ).encode()
    monkeypatch.setattr(raw_store, "get_uri_payload", lambda *_a, **_kw: sample)

    loader = _ChunkedFactsLoader(
        _Conn(), issuers, store=object(), ruleset=DEFAULT_RULESET, max_workers=2, prefetch_ahead=2
    )
    with loader.prefetch(issuers):
        res1 = loader(101)
        assert res1 is not None and isinstance(res1[1], IndexedFacts)
        assert "UnusedNoise" not in res1[1]["facts"].get("us-gaap", {})
        res2 = loader(102)
        assert res2 is not None and isinstance(res2[1], IndexedFacts)
        assert loader._futures == {}
    assert loader._executor is None


def test_indexed_facts_resolve_field_snapshots_match_raw_dict_for_merge_and_fallback() -> None:
    from data_engine.datahub.capture_core.sec_financial_adapter import resolve_field

    payload: dict[str, Any] = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 1000,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 1100,
                                "filed": "2024-06-01",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000002",
                                "form": "10-K/A",
                            },
                        ]
                    }
                },
                "SalesRevenueNet": {
                    "units": {
                        "USD": [
                            {
                                "val": 1200,
                                "filed": "2025-02-15",
                                "start": "2024-01-01",
                                "end": "2024-12-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            }
                        ]
                    }
                },
            },
            "dei": {
                "EntityCommonStockSharesOutstanding": {
                    "units": {
                        "shares": [
                            {
                                "val": 500,
                                "filed": "2024-02-10",
                                "end": "2024-01-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            },
                            {
                                "val": 550,
                                "filed": "2025-02-15",
                                "end": "2025-01-31",
                                "accn": "0001-25-000001",
                                "form": "10-K",
                            },
                        ]
                    }
                }
            },
        }
    }
    indexed = IndexedFacts(payload)
    for field_name in ("revenue", "shares_outstanding", "gross_profit", "total_assets"):
        for cutoff in (date(2024, 1, 1), date(2024, 3, 1), date(2024, 7, 1), date(2025, 3, 1)):
            assert resolve_field(indexed, DEFAULT_RULESET, field_name, cutoff) == resolve_field(
                payload, DEFAULT_RULESET, field_name, cutoff
            )


def test_sec_adapter_fetch_payload_matches_fetch_without_digest_overhead() -> None:
    from data_engine.contracts.datahub import CaptureWorkItem
    from data_engine.datahub.capture_core.executor import FetchSuccess
    from data_engine.datahub.capture_core.sec_financial_adapter import SecFinancialFactAdapter, SecTarget

    sample = {
        "facts": {
            "us-gaap": {
                "Revenues": {
                    "units": {
                        "USD": [
                            {
                                "val": 1000,
                                "filed": "2024-02-10",
                                "start": "2023-01-01",
                                "end": "2023-12-31",
                                "accn": "0001-24-000001",
                                "form": "10-K",
                            }
                        ]
                    }
                }
            }
        }
    }
    hex64 = "a" * 64
    item = CaptureWorkItem(
        campaign_id=f"capture-campaign:{hex64}",
        source_request_id=f"source-request:{hex64}",
        schedule_policy_id=f"schedule-policy:{hex64}",
    )
    target = SecTarget(
        cik=100,
        cutoff=date(2024, 3, 1),
        issuer_id="iss:1",
        instrument_id="inst:1",
        listing_id="list:1",
        operating_branch=OperatingBranch.NON_FINANCIAL,
        ticker="T1",
    )
    adapter = SecFinancialFactAdapter(
        {item.work_item_id: target},
        lambda cik, cutoff, branch: build_bundle(sample, cutoff, branch, raw_bytes=b"{}"),
    )
    full = adapter.fetch(item)
    fast = adapter.fetch_payload(target)
    assert isinstance(full, FetchSuccess) and full.record is not None
    assert isinstance(fast, tuple)
    assert fast[0] == full.record.payload
    assert fast[1] == full.transaction_time


def test_cover_ratio_reader_uses_prefetched_submissions_and_trims_non_annual_entries(monkeypatch: Any) -> None:
    from data_engine.sources import sec

    class _FakeHttpCtx:
        def __enter__(self) -> object:
            return object()

        def __exit__(self, *_a: object) -> None:
            return None

    monkeypatch.setattr(sec, "client", lambda: _FakeHttpCtx())
    gateway_endpoints: list[str] = []

    def _fake_fetch_bytes(_http: Any, _gw: Any, endpoint: str, _url: str, *, key: Any) -> bytes:
        gateway_endpoints.append(endpoint)
        assert endpoint != "submissions"
        return b"<html><body><ix:nonNumeric name='dei:TradingSymbol' contextRef='c1'>AKAM</ix:nonNumeric><ix:nonNumeric name='dei:Security12bTitle' contextRef='c1'>Common Stock</ix:nonNumeric></body></html>"

    monkeypatch.setattr(fe, "_fetch_bytes_via_gateway", _fake_fetch_bytes)

    prefetched = {
        "filings": {
            "recent": {
                "form": ["8-K", "10-Q", "10-K"],
                "filingDate": ["2025-03-01", "2025-02-20", "2025-02-15"],
                "accessionNumber": ["0001-25-000009", "0001-25-000008", "0001-25-000002"],
                "primaryDocument": ["f8k.htm", "f10q.htm", "k25.htm"],
            },
            "files": [],
        }
    }
    with lur.CoverRatioReader(submissions_loader=lambda _cik: prefetched) as reader:
        res = reader(100000, date(2025, 3, 31), "AKAM")
        recent = reader._submissions_cache[(100000, None)]["filings"]["recent"]
        assert recent["form"] == ["10-K"]
    assert res.listing_units_per_share == Decimal(1)
    assert gateway_endpoints == ["archive"]


def test_run_strategy_history_commit_every_commits_in_batches(monkeypatch: Any) -> None:
    from data_engine.datahub import strategy_history as sh
    from data_engine.datahub.strategy_history import Projection, run_strategy_history

    commits = 0

    class _BatchConn:
        def execute(self, *_a: Any, **_kw: Any) -> Any:
            class _R:
                def fetchall(self) -> list[tuple[Any, ...]]:
                    return []

            return _R()

        def cursor(self) -> Any:
            class _Cur:
                def __enter__(self) -> _Cur:
                    return self

                def __exit__(self, *_a: object) -> None:
                    return None

                def executemany(self, *_a: Any) -> None:
                    return None

            return _Cur()

        def commit(self) -> None:
            nonlocal commits
            commits += 1

    issuers = [
        HistoryIssuer(f"iss:{i}", f"inst:{i}", f"list:{i}", f"T{i}", 100 + i, OperatingBranch.NON_FINANCIAL)
        for i in range(5)
    ]
    monkeypatch.setattr(sh, "project_issuer_rows", lambda *_a, **_kw: Projection((), 0, 0, 0, 0, 0, 0))
    run_strategy_history(
        _BatchConn(),  # type: ignore[arg-type]
        tick=datetime(2026, 12, 1, tzinfo=UTC),
        issuers=issuers,
        load_facts=lambda _c: None,
        headcount_extractor=lambda _c, _d: None,
        last_close=lambda _t, _d: None,
        split_events=lambda _t: (),
        ruleset=DEFAULT_RULESET,
        commit_every=2,
    )
    assert commits == 2

    commits = 0
    run_strategy_history(
        _BatchConn(),  # type: ignore[arg-type]
        tick=datetime(2026, 12, 1, tzinfo=UTC),
        issuers=issuers,
        load_facts=lambda _c: None,
        headcount_extractor=lambda _c, _d: None,
        last_close=lambda _t, _d: None,
        split_events=lambda _t: (),
        ruleset=DEFAULT_RULESET,
        commit_every=0,
    )
    assert commits == 0
