import { readFileSync } from "node:fs";
import { join } from "node:path";
import { __setApiFetch, apiRequest } from "../src/client/api";
import {
  buildBrowserPageLoadPayload,
  firstNonEmpty,
  normalizeHttpUrl,
  resolveOpenPanelScriptUrl,
  resolveOtlpTracesUrl,
} from "../src/client/telemetry";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

assert(normalizeHttpUrl("javascript:alert(1)") === null, "reject non-http URLs");
assert(normalizeHttpUrl("https://user:pass@openpanel.zitian.party/api") === null, "reject credential-bearing URLs");
assert(normalizeHttpUrl("https://openpanel.zitian.party/api?token=secret") === null, "reject query on base URLs");
assert(normalizeHttpUrl("https://openpanel.zitian.party/api/") === "https://openpanel.zitian.party/api", "normalize trailing slash");
assert(resolveOtlpTracesUrl("https://ingest.zitian.party") === "https://ingest.zitian.party/v1/traces", "append /v1/traces");
assert(resolveOtlpTracesUrl("https://ingest.zitian.party/v1/traces/") === "https://ingest.zitian.party/v1/traces", "preserve existing /v1/traces");
assert(
  resolveOpenPanelScriptUrl("https://openpanel.zitian.party/api", "") === "https://openpanel.zitian.party/api/op1.js",
  "derive default op1.js script URL",
);
assert(
  resolveOpenPanelScriptUrl("https://openpanel.zitian.party/api", "https://openpanel.zitian.party/op1.js?v=1") ===
    "https://openpanel.zitian.party/op1.js?v=1",
  "allow query string on openpanelScriptUrl",
);
assert(firstNonEmpty("", "  ", "staging", "dev") === "staging", "firstNonEmpty skips empty strings");

const parsed = JSON.parse(
  buildBrowserPageLoadPayload(
    { otelEnvironment: "staging", gitSha: "v0.3.53", serviceName: "truealpha-app-web", serviceVersion: "v0.3.57" },
    "/research",
  ),
) as {
  resourceSpans: Array<{
    resource: { attributes: Array<{ key: string; value: { stringValue: string } }> };
    scopeSpans: Array<{ spans: Array<{ name: string; attributes: Array<{ key: string; value: { stringValue: string } }> }> }>;
  }>;
};
const attrs = Object.fromEntries(parsed.resourceSpans[0].resource.attributes.map((a) => [a.key, a.value.stringValue]));
assert(attrs["service.name"] === "truealpha-app-web", "service.name");
assert(attrs["service.version"] === "v0.3.57", "service.version");
assert(attrs["deployment.environment.name"] === "staging", "deployment.environment.name");
assert(attrs["git.commit.sha"] === "v0.3.53", "git.commit.sha");
assert(parsed.resourceSpans[0].scopeSpans[0].spans[0].name === "browser.page_load", "span name");

const capturedHeaders = new Headers();
__setApiFetch((async (_input: RequestInfo | URL, init?: RequestInit) => {
  new Headers(init?.headers).forEach((value, key) => capturedHeaders.set(key, value));
  return new Response(JSON.stringify({ ok: true }), { status: 200, headers: { "content-type": "application/json" } });
}) as typeof fetch);
await apiRequest("/api/v1/auth/session", {
  requestId: "req-123",
  traceparent: "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
  tracestate: "congo=t61rcWkgMzE",
});
__setApiFetch(null);
assert(capturedHeaders.get("x-request-id") === "req-123", "forwards x-request-id");
assert(
  capturedHeaders.get("traceparent") === "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
  "forwards traceparent",
);
assert(capturedHeaders.get("tracestate") === "congo=t61rcWkgMzE", "forwards tracestate");

const APP_ROOT = new URL("../", import.meta.url).pathname;
const layoutSrc = readFileSync(join(APP_ROOT, "src/app/layout.tsx"), "utf8");
assert(layoutSrc.includes('force-dynamic'), "layout.tsx stays force-dynamic");
assert(!layoutSrc.includes("process.env.NEXT_PUBLIC_"), "layout.tsx must avoid literal process.env.NEXT_PUBLIC_ inlining");
assert(layoutSrc.includes('env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"]'), "layout.tsx uses bracket lookup");

console.log("browser-telemetry passed");
