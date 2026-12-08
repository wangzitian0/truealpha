"""SEC filing reader and headcount adapter (rule:single-candidate:v1)."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from factors.shared import extraction as extraction_primitive
from infra2_sdk.llm import DecodingSpec
from truealpha_contracts.models import DataSource
from truealpha_contracts.ports import RawObjectStore

from data_engine.contracts.standards import MetricStandard
from data_engine.datahub._helpers import calibrated_confidence_for
from data_engine.datahub.capture_core.headcount import record_headcount
from data_engine.datahub.capture_core.issuer_registry import ANNUAL_STATEMENT_FORMS, STATEMENT_FORMS
from data_engine.datahub.capture_core.source_registrations import AsOfAxis, knowable_instant
from data_engine.datahub.fetch_key import FetchKey
from data_engine.raw_store import insert_fetch
from data_engine.sources import llm
from data_engine.sources.gateway import CapacityExceeded, SourceGateway
from data_engine.sources.sec import SUBMISSIONS_URL, submissions_key

ANNUAL_FORMS = ("10-K", "20-F")
CURRENT_EARNINGS_FORMS = ("8-K", "8-K/A")
ARCHIVE_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/{document}"
INDEX_JSON_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/index.json"
_EX991_DOC_RE = re.compile(
    r"(?:ex(?:hibit)?[-_.]?99(?:[._-]?1)?|r?99[-_.]?1)\.(?:htm|html|txt)$",
    re.IGNORECASE,
)
_EX99_ANY_RE = re.compile(r"(?:ex(?:hibit)?[-_.]?99|99)\d*\.(?:htm|html|txt)$", re.IGNORECASE)
ACCESSION_AS_OF = "accession"
SUBMISSIONS_OVERFLOW_URL = "https://data.sec.gov/submissions/{name}"
EXTRACTION_SOURCE = "10k-extraction"
RULE_SINGLE_CANDIDATE = extraction_primitive.RULE_SINGLE_CANDIDATE

_PLAUSIBLE = (10, 5_000_000)
_SCALE_MULTIPLIERS = {"thousand": Decimal(1_000), "million": Decimal(1_000_000)}
_HEADCOUNT = re.compile(
    r"(?:had|employed|have|includes?|of|total of|our|headcount(?:\s+increased)?(?:\s+(?:\d+(?:\.\d+)?%\s+)?(?:from\s+[\d,]+\s+)?)?to)\s+"
    r"(?:approximately\s+|approxima\s+tely\s+|about\s+|over\s+|more than\s+|nearly\s+)?"
    r"([\d][\d,]*(?:\.\d+)?)\s+(?:(?:[1-9]|\(\d\))\s+)?(?:(million|thousand)\s+)?"
    r"(?:(?:full(?:[- ]time)?|part[- ]time|temporary|regular|global|total|salaried|equivalent|permanent)(?:,\s*|\s+(?:and|or)\s+|\s+)){0,4}"
    r"(?:employees|employee-partners|persons|people|associates|a\s+ssociates|workers|team members|staff members|colleagues)"
    r"|(?:employee headcount(?:\s+worldwide)?|full[- ]time count for [a-z' ]{1,35}employees(?:\s+worldwide)?)\s+was\s+"
    r"(?:approximately\s+|about\s+)?([\d][\d,]*(?:\.\d+)?)(?:\s+(million|thousand))?"
    r"|(?:global\s+workforce\s+of|total\s+employees)\s+([\d][\d,]*(?:\.\d+)?)(?:\s+(million|thousand))?",
    re.I,
)
_AS_OF = re.compile(r"(?:[Aa]s of|[Aa]t) ([A-Z][a-z]+ \d{1,2},? \d{4})")
_TAG_SOUP = re.compile(r"us-gaap:|Member\b|xbrli:")
_CLAUSE_END = re.compile(
    r"[,;.]|\s(?:including|of which|of whom)\s|\s+and\s+(?:approximately|approxima\s+tely|about|over|more than|nearly|\d)",
    re.I,
)
_PARTIAL = re.compile(
    r"\b((?<!full[- ]time and )(?<!full[- ]time or )(?<!full and )(?<!full-time, )part[- ]time|"
    r"(?<!part[- ]time and )(?<!part[- ]time or )temporary|seasonal|contractors?|contingent|"
    r"(?:research and development|sales and marketing|general and administrative|engineering)\s+(?:staff|employees|headcount|personnel|team)|"
    r"in (?:our|the|its) [a-z ]{0,40}(?:segment|division|department|business|function|subsidiar)|"
    r"located in|based in|outside (?:of )?the united states)\b",
    re.I,
)

ExtractionStatus = Literal[
    "resolved",
    "already_recorded",
    "needs_model_selection",
    "model_declined",
    "no_candidate",
    "no_annual_filing",
    "no_identifier",
    "deferred_capacity",
    "error",
]


@dataclass(frozen=True)
class FilingCandidate:
    value: int
    as_of: str | None
    sentence: str
    partial: bool


@dataclass(frozen=True)
class FilingDocument:
    cik: int
    accession: str
    form: str
    filing_date: date
    primary_document: str
    url: str
    body: bytes


@dataclass(frozen=True)
class ExtractionOutcome:
    cik: int
    status: ExtractionStatus
    extractor: str = RULE_SINGLE_CANDIDATE
    value: int | None = None
    as_of: date | None = None
    sentence: str | None = None
    candidates: tuple[FilingCandidate, ...] = ()
    accession: str | None = None
    form: str | None = None
    filing_date: date | None = None
    raw_fetch_id: int | None = None
    fact_id: int | None = None
    detail: str = ""
    model_replayed: bool | None = None


def filing_plain_text(body: bytes) -> str:
    text = body.decode("utf-8", "ignore")
    text = re.sub(r"(?is)<ix:header.*?</ix:header>", " ", text)
    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", text)
    text = html.unescape(re.sub(r"(?s)<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text)


_SENTENCE_END = re.compile(r"(?<=[.;])\s+(?=[A-Z])")


def _sentence(text: str, start: int, end: int) -> str:
    lo, hi = max(0, start - 220), min(len(text), end + 120)
    head_parts = _SENTENCE_END.split(text[lo:start])
    tail_parts = _SENTENCE_END.split(text[end:hi])
    return (head_parts[-1] + text[start:end] + tail_parts[0]).strip()


def _parse_headcount_value(raw_number: str | None, raw_scale: str | None) -> int | None:
    if not raw_number:
        return None
    cleaned = raw_number.replace(",", "")
    scale = _SCALE_MULTIPLIERS.get(raw_scale.lower()) if raw_scale else None
    if scale is None and ("." in cleaned or len(cleaned) < 2 or len(cleaned) > 13):
        return None
    try:
        scaled = Decimal(cleaned) * (scale if scale is not None else Decimal(1))
    except InvalidOperation:
        return None
    return int(scaled) if scaled == int(scaled) else None


def candidates(text: str) -> list[FilingCandidate]:
    """Enumerate headcount candidates in `text`."""
    found: dict[tuple[int, str | None, str], FilingCandidate] = {}
    for match in _HEADCOUNT.finditer(text):
        sentence = _sentence(text, match.start(), match.end())
        if _TAG_SOUP.search(sentence):
            continue
        raw_digits = match.group(1) or match.group(3) or match.group(5)
        raw_scale = match.group(2) or match.group(4) or match.group(6)
        value = _parse_headcount_value(raw_digits, raw_scale)
        if value is None or not _PLAUSIBLE[0] <= value <= _PLAUSIBLE[1]:
            continue
        as_of = _AS_OF.search(sentence) or _AS_OF.search(text[max(0, match.start() - 220) : match.end() + 80])
        clause_tail = text[match.start() : match.end() + 120]
        clause_end = _CLAUSE_END.search(clause_tail, match.end() - match.start())
        clause = clause_tail[: clause_end.start()] if clause_end else clause_tail
        sentence_prefix = _SENTENCE_END.split(text[max(0, match.start() - 60) : match.start()])[-1]
        key = (value, as_of.group(1) if as_of else None, sentence)
        found.setdefault(key, FilingCandidate(value, key[1], sentence, bool(_PARTIAL.search(sentence_prefix + clause))))
    return list(found.values())


def _shared_candidates(totals: Sequence[FilingCandidate]) -> list[extraction_primitive.Candidate]:
    return [extraction_primitive.Candidate(value=c.value, sentence=c.sentence, as_of=c.as_of) for c in totals]


def _chosen_total(totals: Sequence[FilingCandidate], selection: extraction_primitive.Selection) -> FilingCandidate:
    return next(c for c in totals if c.value == selection.value)


def select_total(found: list[FilingCandidate]) -> tuple[ExtractionStatus, FilingCandidate | None]:
    """Delegate selection to `factors.shared.extraction.extract_metric`."""
    totals = [candidate for candidate in found if not candidate.partial]
    if not totals:
        return "no_candidate", None
    selection = extraction_primitive.extract_metric(_shared_candidates(totals)).selection
    if selection is None:
        return "needs_model_selection", None
    return "resolved", _chosen_total(totals, selection)


def parse_as_of(text: str | None) -> date | None:
    if not text:
        return None
    cleaned = re.sub(r"\s+", " ", text.strip()).replace(".,", ",").replace(".", "")
    cleaned = re.sub(r",(\d{4})$", r", \1", cleaned)
    for pattern in ("%B %d, %Y", "%B %d %Y", "%b %d, %Y", "%b %d %Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(cleaned, pattern).date()
        except ValueError:
            continue
    return None


def _fetch_bytes_via_gateway(
    http: Any, gateway_instance: SourceGateway | None, endpoint: str, url: str, *, key: FetchKey
) -> bytes:
    from data_engine.sources import gateway as gw_mod

    def fetch(identity: FetchKey) -> bytes:
        if gateway_instance is not None:
            return gateway_instance.call("sec", endpoint, lambda: _get_bytes(http, url), identity=identity)
        response = gw_mod.http_get(
            http, "sec", endpoint, url, identity=identity, caller="filing_extraction.latest_periodic_filing"
        )
        response.raise_for_status()
        return bytes(response.content)

    return gw_mod.fetch_once(key, fetch, content_type="application/octet-stream")


def _latest_filing_for_forms(
    cik: int,
    *,
    http: Any,
    gateway: SourceGateway | None = None,
    cutoff: datetime,
    allowed_forms: Collection[str],
    submissions_cache: dict[tuple[int, str | None], dict[str, Any]] | None = None,
    document_cache: dict[tuple[int, str], FilingDocument] | None = None,
) -> FilingDocument | None:
    cutoff_date = cutoff.astimezone(UTC).date()

    def fetch_json(url: str, key: FetchKey, overflow: str | None = None) -> dict[str, Any]:
        cache_key = (cik, overflow)
        if submissions_cache is not None and cache_key in submissions_cache:
            return submissions_cache[cache_key]
        parsed = dict(json.loads(_fetch_bytes_via_gateway(http, gateway, "submissions", url, key=key).decode()))
        if submissions_cache is not None:
            submissions_cache[cache_key] = parsed
        return parsed

    def scan(block: dict[str, Any]) -> FilingDocument | None:
        for index, form in enumerate(block.get("form") or ()):
            if form in allowed_forms and (filing_date := date.fromisoformat(block["filingDate"][index])) <= cutoff_date:
                accession = block["accessionNumber"][index].replace("-", "")
                doc_key = (cik, accession)
                if document_cache is not None and doc_key in document_cache:
                    return document_cache[doc_key]
                document = block["primaryDocument"][index]
                url = ARCHIVE_URL.format(cik=cik, accession=accession, document=document)
                body = _fetch_bytes_via_gateway(
                    http,
                    gateway,
                    "archive",
                    url,
                    key=FetchKey("sec", "archive", f"filing:{cik:010d}:{accession}:{document}", ACCESSION_AS_OF),
                )
                doc = FilingDocument(cik, accession, form, filing_date, document, url, body)
                if document_cache is not None:
                    document_cache[doc_key] = doc
                return doc
        return None

    filings = fetch_json(SUBMISSIONS_URL.format(cik=cik), submissions_key(cik)).get("filings") or {}
    if found := scan(filings.get("recent") or {}):
        return found
    for file_meta in filings.get("files") or ():
        if not (name := file_meta.get("name")):
            continue
        if filing_from := file_meta.get("filingFrom"):
            try:
                if date.fromisoformat(str(filing_from)) > cutoff_date:
                    continue
            except ValueError:
                pass
        if found := scan(
            fetch_json(SUBMISSIONS_OVERFLOW_URL.format(name=name), submissions_key(cik, overflow=name), name)
        ):
            return found
    return None


def latest_annual_filing(
    cik: int,
    *,
    http: Any,
    gateway: SourceGateway | None = None,
    cutoff: datetime,
    submissions_cache: dict[tuple[int, str | None], dict[str, Any]] | None = None,
    document_cache: dict[tuple[int, str], FilingDocument] | None = None,
) -> FilingDocument | None:
    return _latest_filing_for_forms(
        cik,
        http=http,
        gateway=gateway,
        cutoff=cutoff,
        allowed_forms=ANNUAL_FORMS,
        submissions_cache=submissions_cache,
        document_cache=document_cache,
    )


def latest_periodic_filing(
    cik: int,
    *,
    http: Any,
    gateway: SourceGateway | None = None,
    cutoff: datetime,
    submissions_cache: dict[tuple[int, str | None], dict[str, Any]] | None = None,
    document_cache: dict[tuple[int, str], FilingDocument] | None = None,
) -> FilingDocument | None:
    return _latest_filing_for_forms(
        cik,
        http=http,
        gateway=gateway,
        cutoff=cutoff,
        allowed_forms=STATEMENT_FORMS,
        submissions_cache=submissions_cache,
        document_cache=document_cache,
    )


def _pick_ex991_document(index_payload: dict[str, Any]) -> str | None:
    """Return the EX-99.1 (else any EX-99) exhibit filename from EDGAR index.json."""
    items = (index_payload.get("directory") or {}).get("item") or ()
    names = [str(item.get("name") or "").strip() for item in items if isinstance(item, dict)]
    for pattern in (_EX991_DOC_RE, _EX99_ANY_RE):
        for name in names:
            if name and "index" not in name.lower() and pattern.search(name):
                return name
    return None


def latest_guidance_filings(
    cik: int,
    *,
    http: Any,
    gateway: SourceGateway | None = None,
    cutoff: datetime,
    limit_8k: int = 2,
    max_age_days: int = 180,
    submissions_cache: dict[tuple[int, str | None], dict[str, Any]] | None = None,
    document_cache: dict[tuple[int, str], FilingDocument] | None = None,
) -> list[FilingDocument]:
    """Return Item 2.02 8-K EX-99.1 (else 8-K primary) docs within 180d, plus 10-K/20-F fallback."""
    from datetime import timedelta

    cutoff_date = cutoff.astimezone(UTC).date()
    earliest_8k = cutoff_date - timedelta(days=max_age_days)
    docs: list[FilingDocument] = []
    seen_accessions: set[str] = set()

    def fetch_json_cached(url: str, key: FetchKey, overflow: str | None = None) -> dict[str, Any]:
        cache_key = (cik, overflow)
        if submissions_cache is not None and cache_key in submissions_cache:
            return submissions_cache[cache_key]
        parsed = dict(json.loads(_fetch_bytes_via_gateway(http, gateway, "submissions", url, key=key).decode()))
        if submissions_cache is not None:
            submissions_cache[cache_key] = parsed
        return parsed

    filings = fetch_json_cached(SUBMISSIONS_URL.format(cik=cik), submissions_key(cik)).get("filings") or {}
    recent = filings.get("recent") or {}
    forms = recent.get("form") or ()
    dates = recent.get("filingDate") or ()
    accessions = recent.get("accessionNumber") or ()
    primary_docs = recent.get("primaryDocument") or ()
    items_col = recent.get("items") or ()

    for idx, form in enumerate(forms):
        if len(docs) >= limit_8k:
            break
        if form not in CURRENT_EARNINGS_FORMS or idx >= len(dates) or idx >= len(accessions):
            continue
        try:
            fdate = date.fromisoformat(str(dates[idx]))
        except ValueError:
            continue
        if fdate > cutoff_date or fdate < earliest_8k:
            continue
        if idx < len(items_col):
            raw_items = items_col[idx]
            item_tokens = (
                [str(x).strip() for x in raw_items]
                if isinstance(raw_items, (list, tuple))
                else [x.strip() for x in str(raw_items or "").split(",") if x.strip()]
            )
            if item_tokens and "2.02" not in item_tokens:
                continue
        accession = str(accessions[idx]).replace("-", "")
        if not accession or accession in seen_accessions:
            continue
        doc_key = (cik, accession)
        if document_cache is not None and doc_key in document_cache:
            docs.append(document_cache[doc_key])
            seen_accessions.add(accession)
            continue
        chosen_doc = str(primary_docs[idx]) if idx < len(primary_docs) and primary_docs[idx] else ""
        try:
            idx_bytes = _fetch_bytes_via_gateway(
                http,
                gateway,
                "archive",
                INDEX_JSON_URL.format(cik=cik, accession=accession),
                key=FetchKey("sec", "archive", f"index:{cik:010d}:{accession}", ACCESSION_AS_OF),
            )
            exhibit = _pick_ex991_document(json.loads(idx_bytes.decode()))
            if exhibit:
                chosen_doc = exhibit
        except Exception:  # noqa: BLE001
            pass
        if not chosen_doc:
            continue
        url = ARCHIVE_URL.format(cik=cik, accession=accession, document=chosen_doc)
        body = _fetch_bytes_via_gateway(
            http,
            gateway,
            "archive",
            url,
            key=FetchKey("sec", "archive", f"filing:{cik:010d}:{accession}:{chosen_doc}", ACCESSION_AS_OF),
        )
        doc = FilingDocument(cik, accession, str(form), fdate, chosen_doc, url, body)
        if document_cache is not None:
            document_cache[doc_key] = doc
        docs.append(doc)
        seen_accessions.add(accession)

    annual = latest_annual_filing(
        cik,
        http=http,
        gateway=gateway,
        cutoff=cutoff,
        submissions_cache=submissions_cache,
        document_cache=document_cache,
    )
    if annual is not None and annual.accession not in seen_accessions:
        docs.append(annual)
    return docs


def format_accession(accession: str) -> str:
    digits = accession.replace("-", "")
    return f"{digits[:10]}-{digits[10:12]}-{digits[12:]}" if len(digits) == 18 and digits.isdigit() else accession


_CLASS_OF_STOCK_AXIS = "us-gaap:StatementClassOfStockAxis"
_DEI_EMPLOYEES_CONCEPT = "dei:EntityNumberOfEmployees"
IXBRL_HEADCOUNT_EXTRACTOR = "ixbrl:dei:EntityNumberOfEmployees"
_DEI_SHARES_CONCEPT = "dei:EntityCommonStockSharesOutstanding"
_DEI_TRADING_SYMBOL_CONCEPT = "dei:TradingSymbol"
_PAR_VALUE_CONCEPT = "us-gaap:CommonStockParOrStatedValuePerShare"
_CONVERSION_RATE_CONCEPT = re.compile(
    r"name\s*=\s*[\"']([a-z0-9_-]+:CommonStockConversionRate)[\"']",
    re.IGNORECASE,
)


def _class_member(dimensions: Any, members: Sequence[str], *, single_dim: bool = False) -> str | None:
    dims = dict(dimensions)
    if single_dim and len(dims) != 1:
        return None
    member = dims.get(_CLASS_OF_STOCK_AXIS)
    return member if isinstance(member, str) and member in members else None


def _class_conversion_rates(ix: Any, body: bytes, members: Sequence[str], *, as_of: date) -> dict[str, Decimal] | None:
    concepts = set(_CONVERSION_RATE_CONCEPT.findall(body.decode("utf-8", "ignore")))
    latest_by_member: dict[str, tuple[date, Decimal]] = {}
    for fact in ix.facts(concepts) if concepts else ():
        if fact.value is None or fact.context.start is not None or fact.context.end > as_of:
            continue
        if (member := _class_member(fact.context.dimensions, members, single_dim=True)) is not None and (
            member not in latest_by_member or fact.context.end >= latest_by_member[member][0]
        ):
            latest_by_member[member] = (fact.context.end, fact.value)
    listed = {
        member
        for text_fact in ix.text_facts((_DEI_TRADING_SYMBOL_CONCEPT,), limit=40)
        if (context := ix.contexts.get(text_fact.context_id)) is not None
        and (member := _class_member(context.dimensions, members)) is not None
    }
    base_candidates = sorted(listed) or [
        member
        for member in members
        if latest_by_member.get(member, (as_of, Decimal(-1)))[1] in (Decimal(0), Decimal(1))
    ]
    if len(base_candidates) != 1:
        return None
    base_member = base_candidates[0]
    rates: dict[str, Decimal] = {base_member: Decimal(1)}
    for member in members:
        if member == base_member:
            continue
        tagged = latest_by_member.get(member)
        if tagged is None or tagged[1] <= 0:
            return None
        rates[member] = tagged[1]
    return rates


def multi_class_share_entries(document: FilingDocument) -> list[dict[str, Any]]:
    """Extract cover-page share entries from iXBRL filing (#1265, #1519)."""
    from data_engine.datahub.standards.inline_xbrl import InlineXbrl

    ix = InlineXbrl(document.body)
    by_end: dict[date, dict[str, Decimal]] = {}
    for fact in ix.facts((_DEI_SHARES_CONCEPT,)):
        if fact.value is None or fact.context.start is not None:
            continue
        dims = dict(fact.context.dimensions)
        if len(dims) == 1 and _CLASS_OF_STOCK_AXIS in dims:
            by_end.setdefault(fact.context.end, {})[dims[_CLASS_OF_STOCK_AXIS]] = fact.value
    if not by_end:
        return []
    latest_end = max(by_end)
    by_member = by_end[latest_end]
    members = tuple(by_member)
    par_by_member = {
        member: fact.value
        for fact in ix.facts((_PAR_VALUE_CONCEPT,))
        if fact.value is not None
        and fact.context.start is None
        and (member := _class_member(fact.context.dimensions, members)) is not None
    }
    if len(by_member) < 2 or len(set(par_by_member.values())) > 1:
        return []
    base: dict[str, Any] = {
        "end": latest_end.isoformat(),
        "accn": format_accession(document.accession),
        "fy": latest_end.year,
        "fp": "FY" if document.form in ANNUAL_STATEMENT_FORMS else "Q",
        "form": document.form,
        "filed": document.filing_date.isoformat(),
    }
    rates = _class_conversion_rates(ix, document.body, tuple(by_member), as_of=latest_end)
    items: list[tuple[str | None, Decimal]] = (
        [(None, sum((count * rates[m] for m, count in by_member.items()), Decimal(0)))]
        if rates is not None
        else sorted(by_member.items())
    )
    return [
        {**base, "val": int(val) if val == int(val) else str(val), **({"segment": seg} if seg is not None else {})}
        for seg, val in items
    ]


def _get_bytes(http: Any, url: str) -> bytes:
    response = http.get(url)
    response.raise_for_status()
    return bytes(response.content)


def fetch_annual_filing(
    cik: int, *, http: Any, gateway: SourceGateway, cutoff: datetime
) -> FilingDocument | None | ExtractionOutcome:
    try:
        return latest_annual_filing(cik, http=http, gateway=gateway, cutoff=cutoff)
    except CapacityExceeded as error:
        return ExtractionOutcome(cik, "deferred_capacity", detail=str(error))
    except Exception as error:  # noqa: BLE001
        return ExtractionOutcome(cik, "error", detail=f"{type(error).__name__}: {error}")


def require_annual_filing(
    cik: int,
    *,
    http: Any,
    gateway: SourceGateway,
    cutoff: datetime,
    no_filing_detail: str,
    fetcher: Any = None,
) -> FilingDocument | ExtractionOutcome:
    document = (fetcher or fetch_annual_filing)(cik, http=http, gateway=gateway, cutoff=cutoff)
    if isinstance(document, ExtractionOutcome):
        return document
    return ExtractionOutcome(cik, "no_annual_filing", detail=no_filing_detail) if document is None else document


def _ixbrl_headcount_candidate(document: FilingDocument) -> FilingCandidate | None:
    """Extract unambiguous non-dimensional `dei:EntityNumberOfEmployees` from iXBRL (#1851)."""
    from data_engine.datahub.standards.inline_xbrl import InlineXbrl

    try:
        ix = InlineXbrl(document.body)
        facts = ix.facts((_DEI_EMPLOYEES_CONCEPT,))
    except Exception:  # noqa: BLE001
        return None
    by_end: dict[date, set[int]] = {}
    for fact in facts:
        if fact.value is None or fact.value <= 0 or fact.value != int(fact.value):
            continue
        if fact.context.dimensions or fact.context.end > document.filing_date:
            continue
        by_end.setdefault(fact.context.end, set()).add(int(fact.value))
    if not by_end:
        return None
    latest_end = max(by_end)
    values = by_end[latest_end]
    if len(values) != 1:
        return None
    val = next(iter(values))
    return FilingCandidate(
        value=val,
        as_of=latest_end.isoformat(),
        sentence=f"{_DEI_EMPLOYEES_CONCEPT}={val} end={latest_end.isoformat()}",
        partial=False,
    )


def extract_headcount(
    cik: int,
    *,
    connection: Any,
    http: Any,
    gateway: SourceGateway,
    standard: MetricStandard,
    cutoff: datetime,
    write: bool,
    store: RawObjectStore | None = None,
    now: datetime | None = None,
    record_cik: int | None = None,
    select_with_model: bool = True,
    model_transport: llm.Transport | None = None,
    issuer_label: str | None = None,
    allow_full_filing_fallback: bool = True,
    model: str | None = None,
    decoding: DecodingSpec | None = None,
    exact_decoding_replay: bool = False,
) -> ExtractionOutcome:
    """Extract filing headcount candidates, select, and persist."""
    record_cik = cik if record_cik is None else record_cik
    document = require_annual_filing(
        cik, http=http, gateway=gateway, cutoff=cutoff, no_filing_detail="no 10-K/20-F on file at the cutoff"
    )
    if isinstance(document, ExtractionOutcome):
        return document

    ixbrl_choice = _ixbrl_headcount_candidate(document)
    if ixbrl_choice is not None:
        found = [ixbrl_choice]
        totals = [ixbrl_choice]
        model_runs: list[llm.ModelSelection] = []
        status: ExtractionStatus = "resolved"
        chosen: FilingCandidate | None = ixbrl_choice
        extractor = IXBRL_HEADCOUNT_EXTRACTOR
        model_detail, model_replayed = "", None
    else:
        try:
            plain_text = filing_plain_text(document.body)
            found = candidates(plain_text)
        except Exception as error:  # noqa: BLE001
            return ExtractionOutcome(cik, "error", detail=f"{type(error).__name__}: {error}")
        totals = [c for c in found if not c.partial]
        model_runs = []
        selector: extraction_primitive.Selector | None = None
        if select_with_model and llm.is_configured():
            selector = llm.as_selector(
                connection if write else None,
                cik=cik,
                accession=document.accession,
                form=document.form,
                issuer_label=issuer_label or f"CIK {cik}",
                caller=f"standard-backfill:{standard.metric}",
                standard=standard.metric,
                persist=write,
                transport=model_transport,
                on_model_selection=model_runs.append,
                model=model,
                decoding=decoding,
                exact_decoding_replay=exact_decoding_replay,
            )
        chosen = None
        extractor = RULE_SINGLE_CANDIDATE
        status: ExtractionStatus = "no_candidate"
        model_detail, model_replayed = "", None
        if totals:
            try:
                selection = extraction_primitive.extract_metric(_shared_candidates(totals), selector).selection
            except llm.ModelHTTPError as error:
                # One filing's model error is that filing's outcome; it never ends the backfill of a
                # universe and the lanes after it (#1851). A missing answer is asked again next run.
                status_of_error: ExtractionStatus = "deferred_capacity" if error.no_answer else "error"
                return ExtractionOutcome(cik, status_of_error, detail=f"model selection: {error}")
            if selection is not None:
                status = "resolved"
                chosen = _chosen_total(totals, selection)
                extractor = selection.extractor
            else:
                status = "model_declined" if selector is not None else "needs_model_selection"
            if model_runs:
                (model_run,) = model_runs
                model_replayed = model_run.replayed
                model_detail = f" model={model_run.model} invocation={model_run.invocation_id}" + (
                    " (replayed)" if model_run.replayed else ""
                )
                if status == "model_declined":
                    model_detail += f" reason={model_run.reason!r}"

        if chosen is None and select_with_model and allow_full_filing_fallback and llm.is_configured():
            try:
                fb = llm.extract_headcount_from_filing_text(
                    connection if write else None,
                    cik=cik,
                    accession=document.accession,
                    form=document.form,
                    issuer_label=issuer_label or f"CIK {cik}",
                    filing_text=plain_text,
                    caller=f"standard-backfill:{standard.metric}",
                    standard=standard.metric,
                    persist=write,
                    transport=model_transport,
                    model=model,
                    decoding=decoding,
                    exact_decoding_replay=exact_decoding_replay,
                )
            except llm.ModelHTTPError as error:
                status_of_error = "deferred_capacity" if error.no_answer else "error"
                return ExtractionOutcome(cik, status_of_error, detail=f"model selection: {error}")
            inv = fb.invocation
            model_replayed = inv.replayed
            model_detail = f" model={inv.model} invocation={inv.invocation_id}" + (
                " (replayed)" if inv.replayed else ""
            )
            if fb.value is not None and fb.evidence_quote:
                chosen = FilingCandidate(
                    value=fb.value,
                    as_of=fb.as_of,
                    sentence=fb.evidence_quote,
                    partial=False,
                )
                found = [*found, chosen] if found else [chosen]
                totals = [*totals, chosen] if totals else [chosen]
                status = "resolved"
                extractor = fb.extractor
            else:
                status = "model_declined"
                extractor = RULE_SINGLE_CANDIDATE
                model_detail += f" reason={fb.reason!r}"
    outcome = ExtractionOutcome(
        cik,
        status,
        extractor=extractor,
        value=chosen.value if chosen else None,
        as_of=parse_as_of(chosen.as_of) if chosen else None,
        sentence=chosen.sentence if chosen else None,
        candidates=tuple(found),
        accession=document.accession,
        form=document.form,
        filing_date=document.filing_date,
        detail=f"{len(found)} candidate(s), {len({c.value for c in totals})} distinct total(s){model_detail}",
        model_replayed=model_replayed,
    )
    if status != "resolved" or not write or chosen is None:
        return outcome
    if _already_recorded(connection, record_cik, document.accession):
        return ExtractionOutcome(
            record_cik,
            "already_recorded",
            accession=document.accession,
            value=chosen.value,
            model_replayed=model_replayed,
        )

    landed_at = now or datetime.now(UTC)
    knowable = knowable_instant(AsOfAxis.ACCESSION, document.filing_date)
    raw_id = insert_fetch(
        connection,
        source=DataSource.SEC,
        source_record_id=f"filing-document:CIK{cik:010d}:{document.accession}:{document.primary_document}",
        body=document.body,
        content_type="text/html",
        fetched_at=landed_at,
        source_published_at=knowable,
        metadata={"form": document.form, "accession": document.accession, "cik": cik, "url": document.url},
        store=store,
        recorded_at=landed_at,
    )
    filing_cik = "" if record_cik == cik else f" filing_cik={cik}"
    evidence_ref = (
        f"accession={document.accession} form={document.form} filed={document.filing_date.isoformat()}{filing_cik} "
        f"raw=raw.fetches:{raw_id} extractor={extractor}{model_detail} span={chosen.sentence[:400]!r}"
    )
    fact_id = record_headcount(
        connection,
        cik=record_cik,
        headcount=Decimal(chosen.value),
        knowable_at=knowable,
        period_end=outcome.as_of,
        source=EXTRACTION_SOURCE,
        evidence_ref=evidence_ref,
        confidence=calibrated_confidence_for(
            standard.confidence_policy_id,
            extractor,
            case_id=f"headcount:{record_cik}:{document.accession}",
            evidence_id=f"accession:{document.accession}",
        ),
    )
    return replace(outcome, cik=record_cik, raw_fetch_id=raw_id, fact_id=fact_id)


def _already_recorded(connection: Any, cik: int, accession: str) -> bool:
    row = connection.execute(
        "select 1 from staging.issuer_headcount_facts where cik = %s and source = %s and evidence_ref like %s limit 1",
        (cik, EXTRACTION_SOURCE, f"accession={accession} %"),
    ).fetchone()
    return row is not None
