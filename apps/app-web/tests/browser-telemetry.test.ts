import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  buildBrowserPageLoadPayload,
  normalizeHttpUrl,
  resolveOpenPanelScriptUrl,
  resolveOtlpTracesUrl,
} from "../src/client/telemetry";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

assert(normalizeHttpUrl("javascript:alert(1)") === null, "reject non-http URLs");
assert(normalizeHttpUrl("https://openpanel.zitian.party/api/") === "https://openpanel.zitian.party/api", "normalize trailing slash");
assert(resolveOtlpTracesUrl("https://ingest.zitian.party") === "https://ingest.zitian.party/v1/traces", "append /v1/traces");
assert(resolveOtlpTracesUrl("https://ingest.zitian.party/v1/traces/") === "https://ingest.zitian.party/v1/traces", "preserve existing /v1/traces");
assert(
  resolveOpenPanelScriptUrl("https://openpanel.zitian.party/api", "") === "https://openpanel.zitian.party/api/op1.js",
  "derive default op1.js script URL",
);

const parsed = JSON.parse(
  buildBrowserPageLoadPayload(
    { otelEnvironment: "staging", gitSha: "v0.3.53", serviceName: "truealpha-app-web" },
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
assert(attrs["deployment.environment.name"] === "staging", "deployment.environment.name");
assert(attrs["git.commit.sha"] === "v0.3.53", "git.commit.sha");
assert(parsed.resourceSpans[0].scopeSpans[0].spans[0].name === "browser.page_load", "span name");

const APP_ROOT = new URL("../", import.meta.url).pathname;
const layoutSrc = readFileSync(join(APP_ROOT, "src/app/layout.tsx"), "utf8");
assert(layoutSrc.includes('force-dynamic'), "layout.tsx stays force-dynamic");
assert(!layoutSrc.includes("process.env.NEXT_PUBLIC_"), "layout.tsx must avoid literal process.env.NEXT_PUBLIC_ inlining");
assert(layoutSrc.includes('env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"]'), "layout.tsx uses bracket lookup");

console.log("browser-telemetry passed");
