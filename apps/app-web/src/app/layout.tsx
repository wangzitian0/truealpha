import type { Metadata, Viewport } from "next";
import Link from "next/link";
import { AppChrome } from "@/components/app-chrome";
import { BrowserTelemetry } from "@/components/BrowserTelemetry";
import { HydrationMarker } from "@/components/hydration-marker";
import "./globals.css";

// Top bar reads verified session identity dynamically on every request.
export const dynamic = "force-dynamic";

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
  themeColor: "#06080f",
  colorScheme: "dark",
};

export const metadata: Metadata = {
  title: "TrueAlpha",
  description: "Personal fundamental & supply-chain investment research",
  appleWebApp: {
    capable: true,
    statusBarStyle: "black-translucent",
    title: "TrueAlpha",
  },
  formatDetection: {
    telephone: false,
  },
};

function firstNonEmpty(...values: Array<string | undefined>): string | undefined {
  for (const value of values) {
    if (typeof value === "string") {
      const trimmed = value.trim();
      if (trimmed) return trimmed;
    }
  }
  return undefined;
}

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // Read dynamically at request time so Next.js 16 never inlines NEXT_PUBLIC_* during build.
  const env = process.env;
  const openpanelEnvironment = firstNonEmpty(env["OPENPANEL_ENVIRONMENT"], env["ENVIRONMENT"]) ?? "local_dev";
  const otelEnvironment =
    firstNonEmpty(env["NEXT_PUBLIC_DEPLOYMENT_ENVIRONMENT"], env["ENVIRONMENT"]) ?? "local_dev";
  const gitSha = firstNonEmpty(env["NEXT_PUBLIC_GIT_SHA"], env["GIT_COMMIT_SHA"]) ?? "unknown";
  const serviceName = firstNonEmpty(env["OTEL_SERVICE_NAME"]) ?? "truealpha-app-web";
  const serviceVersion = firstNonEmpty(env["SERVICE_VERSION"]) ?? "";
  return (
    <html lang="en">
      <body className="flex min-h-dvh flex-col bg-background text-foreground antialiased">
        <header className="ios-material sticky top-0 z-50 border-b border-border/80 pt-[env(safe-area-inset-top,0px)]">
          <div className="mx-auto flex h-12 max-w-7xl items-center gap-2 pl-[max(0.875rem,env(safe-area-inset-left,0px))] pr-[max(0.875rem,env(safe-area-inset-right,0px))] sm:h-14 sm:gap-3 sm:pl-6 sm:pr-6 lg:pl-8 lg:pr-8">
            <Link href="/research" className="flex shrink-0 items-center gap-2 rounded-xl py-1 pr-0.5 transition active:opacity-80 sm:gap-2.5 sm:pr-1">
              <div className="flex h-7 w-7 items-center justify-center rounded-[8px] bg-gradient-to-tr from-blue-700 via-accent to-sky-400 text-sm font-bold text-white shadow-lg shadow-accent/25 sm:h-8 sm:w-8 sm:rounded-[10px] sm:text-base">
                α
              </div>
              <span className="text-[15px] font-semibold tracking-tight text-white sm:text-lg">
                TrueAlpha
              </span>
            </Link>
            <AppChrome />
          </div>
        </header>
        <main className="mx-auto w-full max-w-7xl grow pb-[calc(5.25rem+env(safe-area-inset-bottom,0px))] pl-[max(0.875rem,env(safe-area-inset-left,0px))] pr-[max(0.875rem,env(safe-area-inset-right,0px))] pt-2.5 sm:pl-6 sm:pr-6 sm:pt-5 md:pb-10 lg:pl-8 lg:pr-8">
          {children}
        </main>
        <BrowserTelemetry
          openpanelClientId={env["OPENPANEL_CLIENT_ID"] ?? ""}
          openpanelApiUrl={env["OPENPANEL_API_URL"] ?? ""}
          openpanelEnvironment={openpanelEnvironment}
          otelEndpoint={env["NEXT_PUBLIC_OTEL_EXPORTER_OTLP_ENDPOINT"] ?? ""}
          otelEnvironment={otelEnvironment}
          gitSha={gitSha}
          serviceName={serviceName}
          serviceVersion={serviceVersion}
        />
        <HydrationMarker />
      </body>
    </html>
  );
}
