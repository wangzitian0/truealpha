"""Export the confidence band thresholds contract for TypeScript conformance."""

from __future__ import annotations

import argparse
from pathlib import Path

from truealpha_contracts.confidence_bands import confidence_band_thresholds

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TS_TARGET = _REPO_ROOT / "apps" / "app-web" / "src" / "contracts" / "confidenceBands.generated.ts"
_REGENERATE = "uv run python common/contracts/conformance/export_confidence_bands.py --write"


def render() -> str:
    """Render canonical confidence band thresholds and classifier for TypeScript."""
    high_from, medium_from = confidence_band_thresholds()
    return "\n".join(
        [
            f"/** GENERATED FILE. DO NOT EDIT. Regenerate: {_REGENERATE} */",
            "",
            'export type ConfidenceBand = "high" | "medium" | "low";',
            "",
            "export interface ConfidenceBandThresholds {",
            "  readonly high_from: number;",
            "  readonly medium_from: number;",
            "}",
            "",
            "export const CONFIDENCE_BAND_THRESHOLDS: ConfidenceBandThresholds = {",
            f"  high_from: {float(high_from)!r},",
            f"  medium_from: {float(medium_from)!r},",
            "} as const;",
            "",
            "export function confidenceBand(confidence: number | null | undefined): ConfidenceBand | null {",
            "  if (confidence === null || confidence === undefined || !Number.isFinite(confidence)) return null;",
            '  if (confidence >= CONFIDENCE_BAND_THRESHOLDS.high_from) return "high";',
            '  if (confidence >= CONFIDENCE_BAND_THRESHOLDS.medium_from) return "medium";',
            '  return "low";',
            "}",
            "",
        ]
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--write", action="store_true", help="Write the generated TypeScript file.")
    group.add_argument("--check", action="store_true", help="Verify the TypeScript file matches the contract.")
    args = parser.parse_args(argv)

    rendered = render()
    if args.write:
        _TS_TARGET.write_text(rendered, encoding="utf-8")
        return 0
    current = _TS_TARGET.read_text(encoding="utf-8") if _TS_TARGET.exists() else ""
    if current != rendered:
        raise SystemExit(f"confidence bands TS out of date: run `{_REGENERATE}`")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
