/**
 * Browser telemetry helpers for OpenPanel and OTLP/HTTP trace spans.
 */

export interface BrowserTelemetryConfig {
  openpanelClientId: string;
  openpanelApiUrl: string;
  openpanelScriptUrl: string;
  openpanelEnvironment: string;
  otelEndpoint: string;
  otelEnvironment: string;
  gitSha: string;
  serviceName: string;
  serviceVersion?: string;
}

export function firstNonEmpty(...values: Array<string | undefined>): string | undefined {
  for (const value of values) {
    if (typeof value === "string") {
      const trimmed = value.trim();
      if (trimmed) return trimmed;
    }
  }
  return undefined;
}

export function normalizeHttpUrl(raw: string, opts?: { allowQuery?: boolean }): string | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    if (!opts?.allowQuery && parsed.search) return null;
    if (parsed.hash) return null;
    return parsed.toString().replace(/\/+$/, "");
  } catch {
    return null;
  }
}

export function resolveOtlpTracesUrl(endpoint: string): string | null {
  const clean = normalizeHttpUrl(endpoint);
  if (!clean) return null;
  return clean.endsWith("/v1/traces") ? clean : `${clean}/v1/traces`;
}

export function resolveOpenPanelScriptUrl(apiUrl: string, scriptUrl: string): string | null {
  const cleanApi = normalizeHttpUrl(apiUrl);
  if (!cleanApi) return null;
  const candidate = scriptUrl.trim() ? normalizeHttpUrl(scriptUrl, { allowQuery: true }) : `${cleanApi}/op1.js`;
  return candidate;
}

function randomHex(byteLength: number): string {
  const bytes = new Uint8Array(byteLength);
  if (typeof globalThis.crypto !== "undefined" && typeof globalThis.crypto.getRandomValues === "function") {
    globalThis.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

export function buildBrowserPageLoadPayload(
  cfg: Pick<BrowserTelemetryConfig, "otelEnvironment" | "gitSha" | "serviceName" | "serviceVersion">,
  pathname: string,
): string {
  const attrs: Array<{ key: string; value: { stringValue: string } }> = [
    { key: "service.name", value: { stringValue: cfg.serviceName.trim() || "truealpha-app-web" } },
    { key: "deployment.environment.name", value: { stringValue: cfg.otelEnvironment.trim() || "local_dev" } },
    { key: "telemetry.sdk.name", value: { stringValue: "infra2-browser-otel" } },
  ];
  const version = (cfg.serviceVersion ?? "").trim();
  if (version) {
    attrs.push({ key: "service.version", value: { stringValue: version } });
  }
  const sha = cfg.gitSha.trim();
  if (sha && sha.toLowerCase() !== "unknown") {
    attrs.push({ key: "git.commit.sha", value: { stringValue: sha } });
  }
  const nowNano = String(Date.now() * 1_000_000);
  return JSON.stringify({
    resourceSpans: [
      {
        resource: { attributes: attrs },
        scopeSpans: [
          {
            scope: { name: "infra2.browser" },
            spans: [
              {
                traceId: randomHex(16),
                spanId: randomHex(8),
                name: "browser.page_load",
                kind: 1,
                startTimeUnixNano: nowNano,
                endTimeUnixNano: nowNano,
                attributes: [{ key: "url.path", value: { stringValue: pathname || "/" } }],
              },
            ],
          },
        ],
      },
    ],
  });
}

export function emitBrowserPageLoad(
  cfg: Pick<BrowserTelemetryConfig, "otelEndpoint" | "otelEnvironment" | "gitSha" | "serviceName" | "serviceVersion">,
  pathname: string,
): void {
  const tracesUrl = resolveOtlpTracesUrl(cfg.otelEndpoint);
  if (!tracesUrl || typeof globalThis.fetch !== "function") return;
  const body = buildBrowserPageLoadPayload(cfg, pathname);
  void globalThis
    .fetch(tracesUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body,
      keepalive: true,
    })
    .catch(() => undefined);
}
