import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import manifest from "../src/app/manifest";
import { ResearchTable } from "../src/components/research-table";

const bunTestModuleId = "bun:test";
const { mock } = (await import(bunTestModuleId)) as {
  mock: { module: (id: string, factory: () => Record<string, unknown>) => void };
};

mock.module("@/server/auth/request-context", () => ({
  getServerPrincipal: async () => null,
}));

const { metadata, viewport } = await import("../src/app/layout");

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

// 1. iOS PWA manifest & viewport metadata
const appManifest = manifest();
assert(appManifest.display === "standalone", "manifest display must be standalone");
assert(appManifest.start_url === "/research", "manifest start_url must be /research");
assert(appManifest.theme_color === "#06080f", "manifest theme_color must match OLED background");
assert(appManifest.background_color === "#06080f", "manifest background_color must match OLED background");
assert(viewport.viewportFit === "cover", "viewportFit must be cover for iOS safe areas");
assert(viewport.maximumScale === undefined, "viewport must not disable pinch-zoom");
assert(
  typeof metadata.appleWebApp === "object" && metadata.appleWebApp !== null && metadata.appleWebApp.capable === true,
  "metadata.appleWebApp.capable must be true",
);

// 2. ResearchTable mobile card variables, scroll accessibility, and quick filter
const html = renderToStaticMarkup(
  ResearchTable({
    caption: "Sample rankings",
    headers: ["Rank", "Issuer", "Gap"],
    filterPlaceholder: "Filter issuer…",
    children: createElement(
      "tr",
      null,
      createElement("td", null, "1"),
      createElement("th", { scope: "row" }, "AAPL"),
      createElement("td", null, "+1.2"),
    ),
  }),
);
assert(html.includes('data-mobile-view="cards"'), "ResearchTable must default to mobile card view");
assert(html.includes('role="region"') && html.includes('tabindex="0"'), "ResearchTable scroll region must be keyboard-accessible");
assert(html.includes('<caption class="sr-only">Sample rankings</caption>'), "ResearchTable must keep sr-only caption");
assert(html.includes('--th-1:"Rank"') || html.includes("--th-1:&quot;Rank&quot;"), "ResearchTable must inject --th-1 CSS variable");
assert(html.includes('--th-2:"Issuer"') || html.includes("--th-2:&quot;Issuer&quot;"), "ResearchTable must inject --th-2 CSS variable");
assert(html.includes('--th-3:"Gap"') || html.includes("--th-3:&quot;Gap&quot;"), "ResearchTable must inject --th-3 CSS variable");
assert(html.includes('placeholder="Filter issuer…"'), "ResearchTable must render quick filter input when configured");
assert(html.includes("Cards") && html.includes("Table"), "ResearchTable must expose mobile Cards/Table view toggle");

console.log("responsive-shell: iOS manifest, viewportFit=cover, and responsive ResearchTable verified");
