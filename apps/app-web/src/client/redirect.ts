const FALLBACK_REDIRECT = "/research";

/** Accept only same-origin relative paths (reject protocol-relative, backslash, or scheme URLs). */
export function sanitizeRedirectPath(raw: string | null | undefined): string {
  if (!raw) return FALLBACK_REDIRECT;
  const trimmed = raw.trim();
  if (!trimmed.startsWith("/")) return FALLBACK_REDIRECT;
  if (trimmed.startsWith("//") || trimmed.startsWith("/\\")) return FALLBACK_REDIRECT;
  if (trimmed.includes("://") || trimmed.includes("\\")) return FALLBACK_REDIRECT;
  if (/[\u0000-\u001f\u007f]/.test(trimmed)) return FALLBACK_REDIRECT;
  try {
    const parsed = new URL(trimmed, "https://truealpha.local");
    if (parsed.origin !== "https://truealpha.local") return FALLBACK_REDIRECT;
    const normalized = `${parsed.pathname}${parsed.search}${parsed.hash}`;
    if (!normalized.startsWith("/") || normalized.startsWith("//")) return FALLBACK_REDIRECT;
    return normalized;
  } catch {
    return FALLBACK_REDIRECT;
  }
}
