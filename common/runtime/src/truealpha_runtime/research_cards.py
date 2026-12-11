"""Deterministic card builder and prompt verifier (#372, #44)."""

from __future__ import annotations

import html as html_lib
import json
import re
from datetime import datetime
from enum import StrEnum
from html.parser import HTMLParser
from typing import Any, Final, Literal

from pydantic import Field, SerializerFunctionWrapHandler, model_serializer, model_validator
from truealpha_contracts.common import (
    StrictFrozenModel,
    canonical_sha256,
    drop_none_fields,
    load_data_json,
    require_aware,
)
from truealpha_contracts.execution import AvailabilityStatus

from truealpha_runtime.research_report import ReportSection, ReportSectionKind, ResearchReport, ResultValue

CARD_SCHEMA_VERSION: Literal["research_card.v1"] = "research_card.v1"
MAX_SUBJECTS_PER_CARD: Final[int] = 4
XHS_CARD_WIDTH_PX, XHS_CARD_HEIGHT_PX = 1080, 1440
TEMPLATE_VERSION: Literal["card_template.v1"] = "card_template.v1"
XHS_CARD_PROMPT_VERSION: Literal["xhs-card-html:v2"] = "xhs-card-html:v2"
_DATA = load_data_json("research_cards.v1.json")
XHS_CARD_INSTRUCTIONS: str = _DATA["instructions"]
_NE = Field(min_length=1)


class CardKind(StrEnum):
    COMPANY = "company"
    COMPARISON = "comparison"
    RANKING = "ranking"
    ETF = "etf"
    SUPPLY_CHAIN = "supply_chain"
    STRATEGY_SUMMARY = "strategy_summary"


class ClaimClass(StrEnum):
    RESEARCH_HYPOTHESIS = "research_hypothesis"
    EMPIRICALLY_VALIDATED = "empirically_validated"
    REJECTED_DO_NOT_USE = "rejected_do_not_use"
    NOT_APPLICABLE = "not_applicable"


_PRESET_IDS: Final[tuple[str, ...]] = tuple(r[0] for r in _DATA["presets"])


class StrategyContext(StrictFrozenModel):
    strategy_id: str = _NE
    definition_version: str = _NE
    valuation_basis: str = _NE
    selection_count: int = Field(ge=1)
    total_universe_count: int = Field(ge=0)
    selected_count: int = Field(ge=0)
    ranked_beyond_selection_count: int = Field(ge=0)
    rejected_above_band_count: int = Field(ge=0)
    excluded_count: int = Field(ge=0)
    tier_ceilings: tuple[tuple[str, str], ...] = ()


class CardSubject(StrictFrozenModel):
    subject_id: str = _NE
    display_name: str = _NE
    rank: int | None = Field(default=None, ge=1)
    availability: AvailabilityStatus
    claim_class: ClaimClass
    metrics: tuple[ResultValue, ...]
    causal_claim: Literal["scenario_only"] | None = None
    ticker: str | None = None
    outcome: str | None = None
    exclusion_reason: str | None = None

    @model_serializer(mode="wrap")
    def _omit(self, h: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return drop_none_fields(h(self), "ticker", "outcome", "exclusion_reason")


class ResearchCard(StrictFrozenModel):
    schema_version: Literal["research_card.v1"] = CARD_SCHEMA_VERSION
    card_id: str = ""
    card_kind: CardKind
    template_version: Literal["card_template.v1"] = TEMPLATE_VERSION
    title: str = _NE
    cutoff_at: datetime
    generated_from_report_id: str = _NE
    research_risk_note: str = _NE
    source_attribution: str = _NE
    subjects: tuple[CardSubject, ...] = Field(min_length=1)
    strategy_context: StrategyContext | None = None
    style_preset: str | None = None
    series_index: int | None = Field(default=None, ge=1)
    series_total: int | None = Field(default=None, ge=1)
    rendered_html: str | None = None
    document_id: str | None = None

    @model_serializer(mode="wrap")
    def _omit(self, h: SerializerFunctionWrapHandler) -> dict[str, Any]:
        return drop_none_fields(
            h(self), "strategy_context", "style_preset", "series_index", "series_total", "rendered_html", "document_id"
        )

    @model_validator(mode="after")
    def _identify(self) -> ResearchCard:
        require_aware(self.cutoff_at, "cutoff_at")
        for s in self.subjects:
            if (self.card_kind is CardKind.SUPPLY_CHAIN) != (s.causal_claim == "scenario_only") and not (
                self.card_kind is not CardKind.SUPPLY_CHAIN and s.causal_claim is None
            ):
                raise ValueError("causal_claim invalid for card_kind")
        computed = f"card:{canonical_sha256(self.model_dump(mode='json', exclude={'card_id', 'rendered_html', 'document_id'}))}"
        if self.card_id not in ("", computed):
            raise ValueError("card_id does not match card content")
        object.__setattr__(self, "card_id", computed)
        return self


_CARD_SECTIONS = {CardKind(k): tuple(ReportSectionKind(s) for s in v) for k, v in _DATA["sections"].items()}
_RISK_NOTE = {CardKind(k): v for k, v in _DATA["risk_note"].items()}
_AVAIL_RANK = {
    AvailabilityStatus.ERROR: 0,
    AvailabilityStatus.UNAVAILABLE: 1,
    AvailabilityStatus.EXCLUDED: 2,
    AvailabilityStatus.LOW_CONFIDENCE: 3,
    AvailabilityStatus.STALE: 4,
    AvailabilityStatus.AVAILABLE: 5,
    AvailabilityStatus.NOT_APPLICABLE: 6,
}


def _section_status(
    sections: tuple[ReportSection, ...], wanted: tuple[ReportSectionKind, ...]
) -> tuple[AvailabilityStatus, ClaimClass]:
    matched = [s for s in sections if s.section_kind in wanted]
    if not matched:
        return AvailabilityStatus.UNAVAILABLE, ClaimClass.NOT_APPLICABLE
    avail = min(matched, key=lambda s: _AVAIL_RANK[s.availability]).availability
    claim = ClaimClass.NOT_APPLICABLE if avail is AvailabilityStatus.NOT_APPLICABLE else ClaimClass.RESEARCH_HYPOTHESIS
    return avail, claim


def build_card(report: ResearchReport, card_kind: CardKind, *, title: str | None = None) -> ResearchCard:
    wanted = _CARD_SECTIONS[card_kind]
    causal: Literal["scenario_only"] | None = "scenario_only" if card_kind is CardKind.SUPPLY_CHAIN else None
    subjects = tuple(
        CardSubject(
            subject_id=sub.subject_id,
            display_name=sub.display_name,
            rank=sub.rank,
            availability=(st := _section_status(sub.sections, wanted))[0],
            claim_class=st[1],
            metrics=tuple(r for sec in sub.sections if sec.section_kind in wanted for r in sec.results),
            causal_claim=causal,
        )
        for sub in report.subjects
    )
    return ResearchCard(
        card_kind=card_kind,
        title=title
        if title is not None
        else f"{card_kind.value} card: {', '.join(s.display_name for s in report.subjects)}",
        cutoff_at=report.cutoff_at,
        generated_from_report_id=report.report_id,
        research_risk_note=_RISK_NOTE[card_kind],
        source_attribution=_DATA["source_attribution"],
        subjects=subjects,
    )


def build_strategy_context_from_report(
    report: ResearchReport,
    *,
    strategy_id: str = "large_model_value_v0",
    definition_version: str = "1.1.0",
    selection_count: int = 2,
) -> StrategyContext:
    counts = dict.fromkeys(
        ("selected", "ranked_beyond_selection_count", "rejected_valuation_above_tier_band", "excluded"), 0
    )
    basis, ceilings = "price_to_gross_profit", {k: v for k, v in _DATA["default_tier_ceilings"]}
    for sub in report.subjects:
        f = {
            r.label: r.value
            for sec in sub.sections
            for r in sec.results
            if r.value and r.label in {"outcome", "tier", "target_price_to_gross_profit", "target_price_to_sales"}
        }
        if f.get("target_price_to_sales") and not f.get("target_price_to_gross_profit"):
            basis = "price_to_sales"
        if f.get("tier") and (v := f.get("target_price_to_gross_profit") or f.get("target_price_to_sales")):
            ceilings[f["tier"]] = v
        if f.get("outcome") in counts:
            counts[f["outcome"]] += 1
        elif sub.sections and all(
            s.availability in (AvailabilityStatus.EXCLUDED, AvailabilityStatus.LOW_CONFIDENCE) for s in sub.sections
        ):
            counts["excluded"] += 1
    return StrategyContext(
        strategy_id=strategy_id,
        definition_version=definition_version,
        valuation_basis=basis,
        selection_count=selection_count,
        total_universe_count=len(report.subjects),
        selected_count=counts["selected"],
        ranked_beyond_selection_count=counts["ranked_beyond_selection_count"],
        rejected_above_band_count=counts["rejected_valuation_above_tier_band"],
        excluded_count=counts["excluded"],
        tier_ceilings=tuple(ceilings.items()),
    )


def enrich_card_metadata(
    card: ResearchCard,
    report: ResearchReport,
    *,
    strategy_context: StrategyContext | None = None,
    style_preset: str | None = None,
    series_index: int | None = None,
    series_total: int | None = None,
) -> ResearchCard:
    by_id, enriched = {s.subject_id: s for s in report.subjects}, []
    for sub in card.subjects:
        rep_sub = by_id.get(sub.subject_id)
        ticker = sub.ticker or (sub.display_name.split(" · ", 1)[0].strip() if " · " in sub.display_name else None)
        out, excl = sub.outcome, sub.exclusion_reason
        if rep_sub is not None:
            for sec in (s for s in rep_sub.sections if s.section_kind is ReportSectionKind.STRATEGY_SUMMARY):
                excl = sec.reason_codes[0] if excl is None and sec.reason_codes else excl
                out = (
                    next((r.value for r in sec.results if r.label == "outcome" and r.value), out)
                    if out is None
                    else out
                )
        enriched.append(
            CardSubject(
                **{
                    **sub.model_dump(),
                    "ticker": ticker,
                    "outcome": out,
                    "exclusion_reason": "missing_audited_gross_profit_or_coordinate_join"
                    if out == "excluded" and excl is None
                    else excl,
                }
            )
        )
    data = {
        **card.model_dump(exclude={"card_id", "rendered_html"}),
        "subjects": tuple(enriched),
        "strategy_context": strategy_context if strategy_context is not None else card.strategy_context,
        "style_preset": style_preset if style_preset is not None else card.style_preset,
        "series_index": series_index if series_index is not None else card.series_index,
        "series_total": series_total if series_total is not None else card.series_total,
    }
    base = ResearchCard(**data)
    return base


def paginate_card_series(
    card: ResearchCard, *, max_subjects_per_card: int = MAX_SUBJECTS_PER_CARD, preset: str | None = None
) -> tuple[ResearchCard, ...]:
    if max_subjects_per_card < 1:
        raise ValueError("max_subjects_per_card must be >= 1")
    if len(card.subjects) <= max_subjects_per_card and preset is None:
        return (card,)
    chunks, pkeys = (
        [card.subjects[i : i + max_subjects_per_card] for i in range(0, len(card.subjects), max_subjects_per_card)],
        _PRESET_IDS,
    )
    base = card.model_dump(
        exclude={"card_id", "title", "subjects", "style_preset", "series_index", "series_total", "rendered_html"}
    )
    return tuple(
        ResearchCard(
            **base,
            title=(
                f"{card.card_kind.value} ({i}/{len(chunks)}): {', '.join(s.ticker or s.display_name.split(' · ')[0] for s in ch)}"
                if len(chunks) > 1
                else card.title
            ),
            subjects=ch,
            style_preset=preset or card.style_preset or pkeys[(i - 1) % len(pkeys)],
            series_index=i,
            series_total=len(chunks),
        )
        for i, ch in enumerate(chunks, start=1)
    )


def render_card_json(card: ResearchCard) -> str:
    return json.dumps(card.model_dump(mode="json"), sort_keys=True, indent=2, ensure_ascii=True) + "\n"


def build_card_prompt(card: ResearchCard) -> str:
    payload = {
        "schema_version": card.schema_version,
        "template_version": card.template_version,
        "card_id": card.card_id,
        "card_id_required_prefix": card.card_id[:12],
        "card_kind": card.card_kind.value,
        "title": card.title,
        "cutoff_at": card.cutoff_at.isoformat(),
        "cutoff_date": card.cutoff_at.date().isoformat(),
        "research_risk_note": card.research_risk_note,
        "source_attribution": card.source_attribution,
        "strategy_context": card.strategy_context.model_dump(mode="json")
        if card.strategy_context is not None
        else None,
        "subjects": [
            {
                "subject_id": s.subject_id,
                "display_name": s.display_name,
                "ticker": s.ticker,
                "rank": s.rank,
                "availability": s.availability.value,
                "claim_class": s.claim_class.value,
                "causal_claim": s.causal_claim,
                "metrics": [
                    {
                        "label": m.label,
                        "label_zh": _DATA["metric_labels_zh"].get(m.label),
                        "value": m.value,
                        "currency": m.currency,
                        "unit": m.unit,
                        "period": m.period,
                        "factor_version": m.factor_version,
                        "confidence": str(m.confidence) if m.confidence is not None else None,
                        "trace_prefix": m.trace.reference_id[:16] if m.trace is not None else None,
                    }
                    for m in s.metrics
                ],
            }
            for s in card.subjects
        ],
    }
    return (
        f"{XHS_CARD_INSTRUCTIONS}\n\n"
        f"PROMPT_VERSION: {XHS_CARD_PROMPT_VERSION}\n"
        f"REQUIRED_DIMENSIONS: {XHS_CARD_WIDTH_PX}x{XHS_CARD_HEIGHT_PX}\n"
        "CARD_REQUIREMENTS: Render a visually compelling 1080x1440 Xiaohongshu card in crisp buy-side Chinese. "
        "Include the title, cutoff date, each subject display_name/ticker, natural Chinese risk note & source "
        "attribution, and key metrics with readable editorial formatting (inline SVG charts with "
        'xmlns="http://www.w3.org/2000/svg" encouraged; no scripts or external http/https resources).\n'
        f"INPUT_RESEARCH_CARD_JSON:\n{json.dumps(payload, indent=2, ensure_ascii=False)}"
    )


def extract_html_document(raw_text: str) -> str:
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()[1:]
        cleaned = "\n".join(lines[:-1] if lines and lines[-1].strip().startswith("```") else lines).strip()
    low = cleaned.lower()
    start, end = next((i for i in (low.find("<!doctype html"), low.find("<html")) if i != -1), -1), low.rfind("</html>")
    return cleaned[start : end + 7] if start != -1 and end >= start else cleaned


_TAG_RE, _WS_RE = re.compile(r"<[^>]+>"), re.compile(r"\s+")
_CTRL_WS_RE = re.compile(r"[\x00-\x20]+")
_CSS_HEX_ESCAPE_RE = re.compile(r"\\([0-9a-fA-F]{1,6})\s?")
_CSS_URL_RE = re.compile(r"url\(([^)]+)\)", re.IGNORECASE)
_FORBIDDEN_TAGS = frozenset({"script", "iframe", "object", "embed", "applet", "base", "form"})
_URL_ATTRS = frozenset(
    {"src", "href", "xlink:href", "poster", "action", "formaction", "data", "srcset", "background", "ping"}
)
_ALLOWED_XMLNS = frozenset(
    {
        "http://www.w3.org/2000/svg",
        "https://www.w3.org/2000/svg",
        "http://www.w3.org/1999/xlink",
        "https://www.w3.org/1999/xlink",
    }
)


def _unescape_multi(value: str) -> str:
    cur = value
    for _ in range(3):
        nxt = html_lib.unescape(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _collapse_scheme(value: str) -> str:
    return _CTRL_WS_RE.sub("", _unescape_multi(value)).lower()


def _normalize_css(value: str) -> str:
    unescaped = _unescape_multi(value)

    def _sub_hex(match: re.Match[str]) -> str:
        code = int(match.group(1), 16)
        return chr(code) if 0 < code <= 0x10FFFF else ""

    decoded = _CSS_HEX_ESCAPE_RE.sub(_sub_hex, unescaped)
    return decoded.replace("\\", "")


def _check_css_fragment(css_text: str, violations: list[str]) -> None:
    norm_css = _normalize_css(css_text)
    collapsed = _CTRL_WS_RE.sub("", norm_css).lower()
    if "@import" in collapsed:
        violations.append("forbidden_external_url")
    if (
        "expression(" in collapsed
        or "-moz-binding" in collapsed
        or "javascript:" in collapsed
        or "vbscript:" in collapsed
    ):
        violations.append("forbidden_script_or_event_handler")
    for match in _CSS_URL_RE.finditer(norm_css):
        arg = _CTRL_WS_RE.sub("", match.group(1).strip().strip("\"'")).lower()
        if any(p in arg for p in ("http://", "https://")) or arg.startswith("//"):
            violations.append("forbidden_external_url")
        if any(p in arg for p in ("javascript:", "vbscript:", "data:text/html", "data:image/svg+xml")):
            violations.append("forbidden_script_or_event_handler")


class _CardHtmlSecurityParser(HTMLParser):
    """Fail-closed HTML parser allowlisting inline SVG xmlns while blocking scripts/XSS/external loads."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.violations: list[str] = []
        self._skip_text_depth = 0
        self._in_style = False
        self._in_title = False
        self._in_svg_depth = 0
        self._style_chunks: list[str] = []
        self._title_chunks: list[str] = []
        self.visible_chunks: list[str] = []

    def _flush_style(self) -> None:
        if self._style_chunks:
            css_raw = "".join(self._style_chunks)
            if self._in_svg_depth > 0 and re.search(r"<[a-z]", css_raw, re.IGNORECASE):
                self.violations.append("forbidden_script_or_event_handler")
            _check_css_fragment(css_raw, self.violations)
            self._style_chunks = []
        self._in_style = False

    def _flush_title(self) -> None:
        if self._title_chunks:
            title_raw = "".join(self._title_chunks)
            if self._in_svg_depth > 0 and re.search(r"<[a-z]", title_raw, re.IGNORECASE):
                self.violations.append("forbidden_script_or_event_handler")
            self._title_chunks = []
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low_tag = tag.lower()
        if low_tag == "svg":
            self._in_svg_depth += 1
        if low_tag in _FORBIDDEN_TAGS:
            self.violations.append("forbidden_script_or_event_handler")
        if low_tag in ("style", "title", "script"):
            self._skip_text_depth += 1
        if low_tag == "style":
            self._flush_style()
            self._in_style = True
        elif low_tag == "title":
            self._flush_title()
            self._in_title = True

        attr_map: dict[str, str] = {}
        for raw_name, raw_val in attrs:
            name = raw_name.lower()
            val = raw_val or ""
            attr_map[name] = val
            if name.startswith("on"):
                self.violations.append("forbidden_script_or_event_handler")
                continue
            if name in ("xmlns", "xmlns:xlink"):
                if val.strip().lower() not in _ALLOWED_XMLNS:
                    self.violations.append("forbidden_external_url")
                continue
            collapsed = _collapse_scheme(val)
            if any(bad in collapsed for bad in ("javascript:", "vbscript:", "data:text/html", "data:image/svg+xml")):
                self.violations.append("forbidden_script_or_event_handler")
            if name in _URL_ATTRS:
                if (
                    "http://" in collapsed
                    or "https://" in collapsed
                    or collapsed.startswith("//")
                    or ",//" in collapsed
                ):
                    self.violations.append("forbidden_external_url")
            if name == "style" and val:
                _check_css_fragment(val, self.violations)

        if low_tag == "link" and "href" in attr_map:
            self.violations.append("forbidden_external_url")
        if low_tag == "meta" and attr_map.get("http-equiv", "").strip().lower() == "refresh":
            self.violations.append("forbidden_script_or_event_handler")

    def handle_endtag(self, tag: str) -> None:
        low_tag = tag.lower()
        if low_tag == "style":
            self._flush_style()
        elif low_tag == "title":
            self._flush_title()
        elif low_tag == "svg" and self._in_svg_depth > 0:
            self._in_svg_depth -= 1
        if low_tag in ("style", "title", "script") and self._skip_text_depth > 0:
            self._skip_text_depth -= 1

    def close(self) -> None:
        super().close()
        self._flush_style()
        self._flush_title()

    def handle_data(self, data: str) -> None:
        if self._in_style:
            self._style_chunks.append(data)
        elif self._in_title:
            self._title_chunks.append(data)
        elif self._skip_text_depth == 0:
            self.visible_chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")


def _esc(v: str) -> str:
    return v.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _has(doc: str, raw: str, norm: str) -> bool:
    return raw in doc or _esc(raw) in doc or _WS_RE.sub(" ", _unescape_multi(raw)).strip() in norm


def _has_subject_name(doc: str, display_name: str, subject_id: str, norm: str) -> bool:
    if _has(doc, display_name, norm) or subject_id in doc:
        return True
    parts = [part.strip() for part in display_name.split(" · ") if part.strip()]
    return len(parts) > 1 and all(_has(doc, part, norm) for part in parts)


def verify_card_html(card: ResearchCard, html: str) -> tuple[bool, tuple[str, ...]]:
    parser = _CardHtmlSecurityParser()
    parser.feed(html)
    parser.close()

    visible_text = _WS_RE.sub(" ", _unescape_multi(" ".join(parser.visible_chunks))).strip()
    u = _unescape_multi(_TAG_RE.sub(" ", html))
    norm = _WS_RE.sub(" ", _TAG_RE.sub(" ", u)).strip()
    low = html.lower()
    cutoff = card.cutoff_at.date().isoformat()

    violations: list[str] = list(dict.fromkeys(parser.violations))
    for bad, code in (
        (("<!doctype html" not in low and "<html" not in low) or "</html>" not in low, "missing_html_envelope"),
        (str(XHS_CARD_WIDTH_PX) not in html or str(XHS_CARD_HEIGHT_PX) not in html, "missing_1080x1440_dimensions"),
        (len(visible_text) < 20, "empty_rendered_body"),
        (cutoff not in html and card.cutoff_at.isoformat() not in html, f"missing_cutoff:{cutoff}"),
    ):
        if bad and code not in violations:
            violations.append(code)
    for s in card.subjects:
        has_subj = _has_subject_name(html, s.display_name, s.subject_id, norm) or (
            bool(s.ticker) and _has(html, str(s.ticker), norm)
        )
        if not has_subj:
            violations.append(f"missing_subject:{s.subject_id}")
    return (not violations, tuple(violations))
