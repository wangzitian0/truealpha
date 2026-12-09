import type { Metadata } from "next";
import Link from "next/link";
import { AppChrome } from "@/components/app-chrome";
import { BrowserTelemetry } from "@/components/browser-telemetry";
import { HydrationMarker } from "@/components/hydration-marker";
import "./globals.css";

// Top bar reads verified session identity dynamically on every request.
export const dynamic = "force-dynamic";

export const metadata: Metadata = {
  title: "TrueAlpha",
  description: "Personal fundamental & supply-chain investment research",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // Read dynamically at request time so Next.js 16 never inlines NEXT_PUBLIC_* during build.
  const env = process.env;
  const openpanelEnvironment = env["OPENPANEL_ENVIRONMENT"] ?? env["ENVIRONMENT"] ?? "dev";
  const otelEnvironment =
    env["NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"] ?? env["ENVIRONMENT"] ?? "dev";
  const gitSha = env["NEXT_PUBLIC_GIT_SHA"] ?? env["GIT_COMMIT_SHA"] ?? "unknown";
  const serviceName = env["OTEL_SERVICE_NAME"] ?? "truealpha-app-web";
  return (
    <html lang="en">
      <body className="bg-background text-foreground antialiased min-h-screen flex flex-col">
        <header className="border-b border-border bg-card/60 backdrop-blur-md sticky top-0 z-50">
          <div className="max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 h-16 flex items-center gap-3">
            <Link href="/research" className="flex items-center gap-3">
              <div className="h-8 w-8 rounded-lg bg-gradient-to-tr from-accent to-violet-400 flex items-center justify-center font-bold text-white shadow-lg shadow-accent/20">
                α
              </div>
              <span className="text-xl font-bold bg-gradient-to-r from-white to-gray-400 bg-clip-text text-transparent tracking-tight">
                TrueAlpha
              </span>
            </Link>
            <AppChrome />
          </div>
        </header>
        <main className="grow max-w-7xl mx-auto px-4 sm:px-6 lg:px-8 py-8 w-full">
          {children}
        </main>
        <BrowserTelemetry
          openpanelClientId={env["OPENPANEL_CLIENT_ID"] ?? ""}
          openpanelApiUrl={env["OPENPANEL_API_URL"] ?? ""}
          openpanelScriptUrl={env["OPENPANEL_SCRIPT_URL"] ?? ""}
          openpanelEnvironment={openpanelEnvironment}
          otelEndpoint={env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"] ?? ""}
          otelEnvironment={otelEnvironment}
          gitSha={gitSha}
          serviceName={serviceName}
        />
        <HydrationMarker />
      </body>
    </html>
  );
}
