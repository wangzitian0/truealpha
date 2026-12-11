"use client";

import React, { useEffect, useRef } from "react";
import {
  type BrowserTelemetryConfig,
  emitBrowserPageLoad,
  normalizeHttpUrl,
  resolveOpenPanelScriptUrl,
} from "@/client/telemetry";

interface OpenPanelQueueFn {
  (...args: unknown[]): void;
  q?: unknown[];
}

declare global {
  interface Window {
    op?: OpenPanelQueueFn;
  }
}

class TelemetryErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { hasError: boolean }
> {
  constructor(props: { children: React.ReactNode }) {
    super(props);
    this.state = { hasError: false };
  }

  static getDerivedStateFromError(): { hasError: boolean } {
    return { hasError: true };
  }

  render(): React.ReactNode {
    if (this.state.hasError) return null;
    return this.props.children;
  }
}

function BrowserTelemetryInner(props: BrowserTelemetryConfig): null {
  const initKeyRef = useRef<string | null>(null);

  useEffect(() => {
    const clientId = props.openpanelClientId.trim();
    const apiUrl = normalizeHttpUrl(props.openpanelApiUrl);
    const scriptUrl = resolveOpenPanelScriptUrl(props.openpanelApiUrl, props.openpanelScriptUrl);
    const initKey = JSON.stringify([
      clientId,
      apiUrl,
      scriptUrl,
      props.openpanelEnvironment,
      props.otelEndpoint,
      props.otelEnvironment,
      props.gitSha,
      props.serviceName,
      props.serviceVersion ?? "",
    ]);
    if (initKeyRef.current === initKey) return;
    initKeyRef.current = initKey;

    if (clientId && apiUrl && scriptUrl && typeof window !== "undefined") {
      if (typeof window.op !== "function") {
        const queued: OpenPanelQueueFn = (...args: unknown[]) => {
          queued.q = queued.q || [];
          queued.q.push(args);
        };
        queued.q = [];
        window.op = queued;
      }
      window.op("init", {
        clientId,
        apiUrl,
        trackScreenViews: true,
      });
      window.op("setGlobalProperties", {
        deployment_environment: props.openpanelEnvironment.trim() || "local_dev",
        service: props.serviceName.trim() || "truealpha-app-web",
        source: "frontend",
      });
      if (!document.querySelector('script[data-truealpha-openpanel="1"]')) {
        const script = document.createElement("script");
        script.async = true;
        script.defer = true;
        script.src = scriptUrl;
        script.dataset.truealphaOpenpanel = "1";
        document.head.appendChild(script);
      }
    }

    const pathname = typeof window !== "undefined" ? window.location.pathname || "/" : "/";
    emitBrowserPageLoad(props, pathname);
  }, [
    props.openpanelClientId,
    props.openpanelApiUrl,
    props.openpanelScriptUrl,
    props.openpanelEnvironment,
    props.otelEndpoint,
    props.otelEnvironment,
    props.gitSha,
    props.serviceName,
    props.serviceVersion,
  ]);

  return null;
}

export function BrowserTelemetry(props: BrowserTelemetryConfig): React.ReactElement {
  return (
    <TelemetryErrorBoundary>
      <BrowserTelemetryInner {...props} />
    </TelemetryErrorBoundary>
  );
}
