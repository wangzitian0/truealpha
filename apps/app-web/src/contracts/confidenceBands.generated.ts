/** GENERATED FILE. DO NOT EDIT. Regenerate: uv run python common/contracts/conformance/export_confidence_bands.py --write */

export type ConfidenceBand = "high" | "medium" | "low";

export interface ConfidenceBandThresholds {
  readonly high_from: number;
  readonly medium_from: number;
}

export const CONFIDENCE_BAND_THRESHOLDS: ConfidenceBandThresholds = {
  high_from: 0.8,
  medium_from: 0.6,
} as const;

export function confidenceBand(confidence: number | null | undefined): ConfidenceBand | null {
  if (confidence === null || confidence === undefined || !Number.isFinite(confidence)) return null;
  if (confidence >= CONFIDENCE_BAND_THRESHOLDS.high_from) return "high";
  if (confidence >= CONFIDENCE_BAND_THRESHOLDS.medium_from) return "medium";
  return "low";
}
