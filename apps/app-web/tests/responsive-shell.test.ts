import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import manifest from "../src/app/manifest";
import { ClaimCeilingBanner } from "../src/components/claim-ceiling";
import { InPageTabs } from "../src/components/in-page-tabs";
import { PRIMARY_RESEARCH_LINKS } from "../src/components/research-nav";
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

// 2. ResearchNav primary order starts with Rankings for mobile-first decision scanning
assert(PRIMARY_RESEARCH_LINKS[0]?.href === "/research/rankings", "Primary mobile tab 1 must be Rankings");
assert(PRIMARY_RESEARCH_LINKS.length === 4, "Primary mobile tabs must hold 4 links (+ More button)");

// 3. Compact ClaimCeilingBanner keeps role="note", Not investment advice, and review_state in SSR
const claimHtml = renderToStaticMarkup(
  ClaimCeilingBanner({ claimCeiling: "preview", reviewState: "reviewed", definitionVersion: "0.1.0" }),
);
assert(claimHtml.includes("<details") && claimHtml.includes('role="note"'), "ClaimCeilingBanner must be collapsible <details role='note'>");
assert(claimHtml.includes("Not investment advice"), "ClaimCeilingBanner must keep Not investment advice");
assert(claimHtml.includes("review: reviewed"), "ClaimCeilingBanner must keep review_state in SSR");

// 4. InPageTabs keeps all SSR tab panels rendered (inactive panels hidden)
const tabsHtml = renderToStaticMarkup(
  createElement(InPageTabs, {
    ariaLabel: "Sample sections",
    tabs: [
      { id: "first", label: "First", content: createElement("p", null, "First content") },
      { id: "second", label: "Second", content: createElement("p", null, "Second content") },
    ],
  }),
);
assert(tabsHtml.includes('role="tablist"') && tabsHtml.includes("First content") && tabsHtml.includes("Second content"), "InPageTabs must render all panels in SSR");
assert(tabsHtml.includes('id="panel-second"') && tabsHtml.includes("hidden"), "Inactive InPageTabs panel must carry hidden");

// 5. ResearchTable hides empty VIEW toolbar when no filterPlaceholder is set
const smallTableHtml = renderToStaticMarkup(
  ResearchTable({
    caption: "Small table",
    headers: ["A", "B"],
    children: createElement("tr", null, createElement("td", null, "1"), createElement("td", null, "2")),
  }),
);
assert(!smallTableHtml.includes("Mobile table layout"), "ResearchTable without filterPlaceholder must omit empty View toolbar");

// 6. ResearchTable with filterPlaceholder keeps card variables, scroll accessibility, and quick filter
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
assert(html.includes('placeholder="Filter issuer…"'), "ResearchTable must render quick filter input when configured");
assert(html.includes("Cards") && html.includes("Table"), "ResearchTable must expose mobile Cards/Table view toggle");

console.log("responsive-shell: v2 mobile-first shell, primary tab order, ClaimCeilingBanner, InPageTabs, and ResearchTable verified");
