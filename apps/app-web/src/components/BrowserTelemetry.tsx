"use client";

import { OpenPanel } from "@openpanel/nextjs";
import { trace } from "@opentelemetry/api";
import { OTLPTraceExporter } from "@opentelemetry/exporter-trace-otlp-http";
import { resourceFromAttributes } from "@opentelemetry/resources";
import { BatchSpanProcessor } from "@opentelemetry/sdk-trace-base";
import { WebTracerProvider } from "@opentelemetry/sdk-trace-web";
import { useEffect, useRef } from "react";

function normalizeHttpUrl(raw: string | undefined): string | null {
  if (typeof raw !== "string") return null;
  const trimmed = raw.trim();
  if (!trimmed || trimmed.includes("?") || trimmed.includes("#")) return null;
  try {
    const parsed = new URL(trimmed);
    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") return null;
    if (parsed.username || parsed.password) return null;
    return parsed.toString().replace(/\/+$/, "");
  } catch {
    return null;
  }
}

function resolveOtlpTracesUrl(endpoint: string | undefined): string | null {
  const clean = normalizeHttpUrl(endpoint);
  if (!clean) return null;
  return clean.endsWith("/v1/traces") ? clean : `${clean}/v1/traces`;
}

export interface BrowserTelemetryProps {
  otelEndpoint: string;
  otelEnvironment: string;
  gitSha: string;
  serviceName: string;
  serviceVersion?: string;
  openpanelClientId: string;
  openpanelApiUrl: string;
  openpanelEnvironment: string;
}

export function BrowserTelemetry(props: BrowserTelemetryProps): null {
  const startedRef = useRef(false);

  useEffect(() => {
    if (startedRef.current) return;
    startedRef.current = true;

    const serviceName = props.serviceName.trim() || "truealpha-app-web";

    const tracesUrl = resolveOtlpTracesUrl(props.otelEndpoint);
    if (tracesUrl) {
      try {
        const attributes: Record<string, string> = { "service.name": serviceName };
        const environment = props.otelEnvironment.trim();
        if (environment) attributes["deployment.environment.name"] = environment;
        const gitSha = props.gitSha.trim();
        if (gitSha && gitSha.toLowerCase() !== "unknown") attributes["git.commit.sha"] = gitSha;
        const version = (props.serviceVersion ?? "").trim();
        if (version) attributes["service.version"] = version;

        const provider = new WebTracerProvider({
          resource: resourceFromAttributes(attributes),
          spanProcessors: [new BatchSpanProcessor(new OTLPTraceExporter({ url: tracesUrl }))],
        });
        provider.register();

        const span = trace.getTracer(serviceName).startSpan("browser.page_load", {
          attributes: { "url.path": window.location.pathname || "/" },
        });
        span.end();
        void provider.forceFlush();
      } catch (error) {
        console.warn("[telemetry] failed to initialize OpenTelemetry:", error);
      }
    }

    const clientId = props.openpanelClientId.trim();
    const apiUrl = normalizeHttpUrl(props.openpanelApiUrl);
    if (clientId && apiUrl) {
      try {
        const client = new OpenPanel({
          clientId,
          apiUrl,
          sdk: "nextjs",
          trackScreenViews: true,
        });
        const globals: Record<string, unknown> = {
          service: serviceName,
          source: "frontend",
        };
        const environment = props.openpanelEnvironment.trim();
        if (environment) globals.deployment_environment = environment;
        client.setGlobalProperties(globals);
      } catch (error) {
        console.warn("[telemetry] failed to initialize OpenPanel:", error);
      }
    }
  }, [
    props.otelEndpoint,
    props.otelEnvironment,
    props.gitSha,
    props.serviceName,
    props.serviceVersion,
    props.openpanelClientId,
    props.openpanelApiUrl,
    props.openpanelEnvironment,
  ]);

  return null;
}
