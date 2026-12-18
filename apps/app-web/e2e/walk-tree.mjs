/**
 * #494 / Wave 4 thin live route smoke: discover every static live page under
 * `src/app` automatically and verify HTTP status, hydration, zero JS/console
 * errors, zero error states, zero undefined/NaN/[object Object] leaks, zero
 * visible raw entity IDs, claim-ceiling on rankings, and role boundaries.
 *
 * Runs against ANY environment:
 *   APP_URL=https://truealpha-staging.truealpha.club \
 *   TA_EMAIL=owner@truealpha.club TA_PASSWORD=… \
 *   node e2e/walk-tree.mjs
 */

import { setDefaultResultOrder } from "node:dns";
import { readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { DETAIL_LINK_TIMEOUT_MS, findDetailLink } from "./detail-link.mjs";
import { createPageErrorLedger, gotoStable } from "./navigation.mjs";
import { preflightIdentities } from "./preflight.mjs";
import { assertNoReadError } from "./read-error.mjs";
import { findValueLeak } from "./value-leaks.mjs";
import { walkSignOutJourney } from "./sign-out-journey.mjs";

const BASE = process.env.APP_URL;
const EMAIL = process.env.TA_EMAIL;
const PASSWORD = process.env.TA_PASSWORD;
const MEMBER_EMAIL = process.env.TA_MEMBER_EMAIL;
const isPreviewHost = (() => {
  if (process.env.ENVIRONMENT === "preview") return true;
  try {
    return Boolean(BASE && new URL(BASE).hostname.startsWith("pr-"));
  } catch {
    return false;
  }
})();
const DATA_STATE = process.env.TA_DATA_STATE || (isPreviewHost ? "empty" : "populated");
if (!BASE || !EMAIL || !PASSWORD) {
  console.error("APP_URL, TA_EMAIL, TA_PASSWORD are required");
  process.exit(2);
}

const APP_DIR = fileURLToPath(new URL("../src/app", import.meta.url));

/** Discover every static live page route under `src/app` without a manual route freeze. */
function discoverStaticPages(dir, segments = []) {
  const routes = [];
  for (const entry of readdirSync(dir)) {
    if (entry === "api" || entry.startsWith("_")) continue;
    const full = join(dir, entry);
    if (statSync(full).isDirectory()) {
      if (entry.includes("[")) continue;
      const nextSegments = entry.startsWith("(") && entry.endsWith(")") ? segments : [...segments, entry];
      routes.push(...discoverStaticPages(full, nextSegments));
    } else if (entry === "page.tsx") {
      routes.push(segments.length > 0 ? `/${segments.join("/")}` : "/");
    }
  }
  return routes;
}

const livePages = discoverStaticPages(APP_DIR).sort();
if (livePages.length === 0) {
  console.error(`no live routes discovered under ${APP_DIR}`);
  process.exit(2);
}

const ID_PATTERN =
  /(issuer:(?:lei|cik):[A-Z0-9]{10,}|security:(?:cusip|figi):[A-Za-z0-9]{9,}|listing:x[a-z]+:[a-z0-9.]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/i;
/** Reject visible leaked JS values (`undefined`, `NaN`, `[object Object]`) on any rendered surface. */
async function assertNoValueLeaks(page, path, problems) {
  const root = (await page.locator("main").count()) > 0 ? page.locator("main").first() : page.locator("body");
  const text = await root.innerText();
  const modelTexts = await root.evaluate((el) => [...el.querySelectorAll("[data-model-text]")].map((n) => n.innerText));
  const leak = findValueLeak(text, modelTexts);
  if (leak) problems.push(`${path} shows "${leak}"`);
}

/** Reject raw entity IDs rendered as visible text on /research pages without mutating live DOM. */
async function assertNoVisibleRawIds(page, path, problems) {
  if (!path.startsWith("/research")) return;
  const visible = await page.evaluate(() => {
    const pieces = [];
    function collect(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        pieces.push(node.nodeValue || "");
        return;
      }
      if (node.nodeType !== Node.ELEMENT_NODE) return;
      const el = node;
      const tag = el.tagName;
      if (tag === "SCRIPT" || tag === "STYLE" || tag === "NOSCRIPT" || tag === "TEMPLATE") return;
      if (el.hasAttribute("data-evidence") || el.hasAttribute("hidden")) return;
      const style = window.getComputedStyle(el);
      if (style.display === "none" || style.visibility === "hidden") return;
      for (const child of el.childNodes) {
        collect(child);
      }
      if (
        style.display === "block" ||
        style.display === "flex" ||
        style.display === "grid" ||
        style.display === "table-row" ||
        style.display === "table-cell" ||
        ["BR", "P", "DIV", "LI", "TR", "TD", "TH"].includes(tag)
      ) {
        pieces.push(" ");
      }
    }
    if (document.body) collect(document.body);
    return pieces.join("");
  });
  const match = visible.match(ID_PATTERN);
  if (match) problems.push(`visible raw id: ${match[0]}`);
}

const POPULATED_RESEARCH_TABLE_SELECTORS = {
  "/research/rankings": "tbody tr",
  "/research/coverage": 'table:has(caption:has-text("Wide panel inputs")) tbody tr',
  "/research/holdings": "tbody tr",
  "/research/themes": "tbody tr",
  "/research/library": "table tbody tr",
  "/research/backtest": "tbody tr",
};
const POPULATED_ADMIN_TABLE_SELECTORS = {
  "/admin": "tbody tr",
  "/admin/datahub": "tbody tr",
  "/admin/settings": "tbody tr",
};

/** Log research/admin table row counts and require non-empty tables in populated mode (#2011, #2128, #2130). */
async function logResearchRowCount(page, path, role, problems) {
  const selector =
    POPULATED_RESEARCH_TABLE_SELECTORS[path] ||
    (role === "administrator" ? POPULATED_ADMIN_TABLE_SELECTORS[path] : undefined);
  if (!selector) return;
  const rowCount = await page.locator(selector).count();
  console.log(`  fact [${role}] ${path} (${DATA_STATE}): ${rowCount} table row(s)`);
  if (DATA_STATE === "populated" && rowCount === 0) {
    problems.push(`${path} rendered 0 table rows (${selector}) in populated mode`);
  }
}

/** Verify /research/trace renders non-empty lineage rows for the first ranked issuer (#2130). */
async function assertFirstRankedIssuerTrace(page, firstEntityHref, problems) {
  if (!firstEntityHref) {
    problems.push("/research/rankings row 1 missing /research/entities/<id> link for trace check");
    return;
  }
  const issuerId = decodeURIComponent(firstEntityHref.slice("/research/entities/".length));
  const tracePath = `/research/trace?issuer_id=${encodeURIComponent(issuerId)}`;
  const response = await gotoStable(page, `${BASE}${tracePath}`);
  const status = response ? response.status() : null;
  if (status === null || status >= 400) {
    problems.push(`${tracePath} answered HTTP ${status}`);
    return;
  }
  await assertNoReadError(page, tracePath, problems);
  await assertNoValueLeaks(page, tracePath, problems);
  await assertNoVisibleRawIds(page, tracePath, problems);
  const unavailable = await page.locator('[data-read-state="unavailable"]').count();
  if (unavailable > 0) {
    problems.push(`${tracePath} rendered unavailable notice for first ranked issuer`);
    return;
  }
  const traceRows = await page.locator('[data-testid="trace-inputs"] tbody tr').count();
  if (traceRows === 0) {
    problems.push(`${tracePath} rendered 0 trace input rows`);
  }
}

/** Claim-ceiling banner remains present on strategy rankings output. */
async function assertClaimCeiling(page, path, problems) {
  if (path !== "/research/rankings") return;
  const banner = await page.getByRole("note").filter({ hasText: "Not investment advice" }).count();
  if (banner === 0) problems.push("claim-ceiling banner missing");
}

/** OPERATE chrome stays strictly inside /admin for administrators only. */
async function assertOperateChromeMembership(page, path, problems, role) {
  const chrome = await page.locator("[data-operate-chrome]").count();
  if (path.startsWith("/admin")) {
    if (role === "administrator" && chrome === 0) problems.push("OPERATE chrome missing");
    if (role !== "administrator" && chrome > 0) problems.push("OPERATE chrome shown to a non-administrator");
  }
  if (path.startsWith("/research") && chrome > 0) problems.push("OPERATE chrome leaked into research");
}

/** World switch links stay gated by role across /research and /admin. */
async function assertWorldSwitch(page, path, problems, role) {
  if (path.startsWith("/research")) {
    const toAdmin = await page.locator('[data-world-switch="admin"]').count();
    if (role === "administrator" && toAdmin === 0) problems.push("no world switch to /admin");
    if (role !== "administrator" && toAdmin > 0) problems.push("world switch to /admin offered to a non-administrator");
  }
  if (path.startsWith("/admin") && role === "administrator") {
    const back = await page.locator('[data-world-switch="research"]').count();
    if (back === 0) problems.push("no way back to /research from the operate world");
  }
}

/** Authenticated routes always show the active principal identity in app chrome. */
async function assertSignedInIdentity(page, path, problems) {
  if (path === "/login") return;
  const shown = await page.locator("[data-signed-in-as]").allInnerTexts();
  const identity = shown.map((t) => t.trim()).filter((t) => t.length > 0);
  if (identity.length === 0) problems.push("no signed-in identity in the top bar");
}

/** Research section nav renders and marks only the matching active destination. */
async function assertCurrentNavLink(page, path, problems) {
  if (!path.startsWith("/research")) return;
  const nav = page.locator('nav[aria-label="Research sections"]');
  if ((await nav.count()) === 0) {
    problems.push("no research nav rendered");
    return;
  }
  const destinations = await nav.locator("a").evaluateAll((links) =>
    links.map((a) => new URL(a.href).pathname),
  );
  const current = nav.locator('[aria-current="page"]');
  const count = await current.count();

  const matchedDest = destinations.find((d) => path === d || path.startsWith(`${d}/`));
  if (!matchedDest) {
    if (count !== 0) problems.push(`${path} is not a nav destination but ${count} link(s) claim to be current`);
    return;
  }
  if (count !== 1) {
    problems.push(`expected exactly 1 nav link marked aria-current="page", found ${count}`);
    return;
  }
  const href = await current.first().getAttribute("href");
  if (href !== matchedDest) problems.push(`nav marks ${href} current on ${path}`);
}

/** Layout, nav, identity, and value/ID-leak invariants checked on both static and dynamic routes. */
async function assertCommonPageChecks(page, path, finalPath, role, problems) {
  if (finalPath === "/login" && path !== "/login") problems.push("bounced to /login while authenticated");
  await assertNoReadError(page, path, problems);
  await assertNoValueLeaks(page, path, problems);
  await assertNoVisibleRawIds(page, path, problems);
  await assertOperateChromeMembership(page, path, problems, role);
  await assertWorldSwitch(page, path, problems, role);
  await assertSignedInIdentity(page, path, problems);
  await assertCurrentNavLink(page, finalPath, problems);
}

/** Follow the first dynamic `[id]` link when present so dynamic routes are smoke-tested when data exists. */
async function assertDynamicDetailRenders(page, path, role, problems, spec) {
  if (path !== spec.listPath || DATA_STATE !== "populated") return;

  const found = await findDetailLink(page, spec.hrefPrefix);
  if (found.kind === "none") {
    problems.push(
      `${spec.name}: ${spec.listPath} shows no ${spec.routePattern} link, no empty-list notice and no read-error notice within ${DETAIL_LINK_TIMEOUT_MS / 1000} s`,
    );
    return;
  }
  if (found.kind === "read-error") {
    problems.push(`${spec.name}: ${spec.listPath} shows a read-error notice in place of its list`);
    return;
  }
  if (found.kind === "empty") {
    if (process.env.TA_REQUIRE_ALL_DYNAMIC === "1" || !spec.ownerScoped) {
      problems.push(`${spec.name}: ${spec.listPath} rendered empty notice in populated mode`);
    } else {
      console.log(
        `  fact [${spec.name}]: ${spec.listPath} rendered empty notice on owner-scoped library, skipping dynamic detail walk`,
      );
    }
    return;
  }

  const href = found.href;
  const response = await gotoStable(page, `${BASE}${href}`);
  const status = response ? response.status() : null;
  if (status === null || status >= 400) {
    problems.push(`${spec.name}: ${href} answered HTTP ${status}`);
    return;
  }
  const detailFinalPath = new URL(page.url()).pathname;
  await assertCommonPageChecks(page, href, detailFinalPath, role, problems);
  const section = page.locator(`section[aria-labelledby="${spec.headingId}"]`);
  try {
    await section.locator(`#${spec.headingId}`).waitFor({ state: "visible", timeout: 15000 });
  } catch {
    problems.push(`${spec.name}: #${spec.headingId} is not visible on ${href}`);
    return;
  }
  const leak = findValueLeak(await section.innerText());
  if (leak) problems.push(`${spec.name}: ${href} shows "${leak}"`);
  if (spec.name === "backtest-detail") {
    const ddBtn = page.getByRole("button", { name: "Underwater Drawdown" });
    if ((await ddBtn.count()) > 0) {
      await ddBtn.click();
      const mBtn = page.getByRole("button", { name: "Month ends" });
      if ((await mBtn.count()) > 0) await mBtn.click();
      await assertNoValueLeaks(page, href, problems);
    }
  }
}

const DYNAMIC_DETAIL_SPECS = [
  {
    name: "entity-detail",
    listPath: "/research/rankings",
    hrefPrefix: "/research/entities/",
    routePattern: "/research/entities/[id]",
    headingId: "entity-heading",
  },
  {
    name: "backtest-detail",
    listPath: "/research/backtest",
    hrefPrefix: "/research/backtest/",
    routePattern: "/research/backtest/[id]",
    headingId: "backtest-detail-heading",
  },
  {
    name: "library-detail",
    listPath: "/research/library",
    hrefPrefix: "/research/library/",
    routePattern: "/research/library/[id]",
    headingId: "doc-detail-heading",
    // app.research_documents enforces per-principal RLS; read-only principal:e2e:* walk
    // accounts own 0 docs unless explicitly seeded or TA_REQUIRE_ALL_DYNAMIC=1.
    ownerScoped: true,
  },
];

async function checkRoute(page, path, role, pageErrors) {
  pageErrors.startRoute(role, path);
  const response = await gotoStable(page, `${BASE}${path}`);
  const status = response ? response.status() : null;
  const finalPath = new URL(page.url()).pathname;
  const problems = [];
  if (status === null || status >= 400) problems.push(`HTTP ${status}`);
  await assertCommonPageChecks(page, path, finalPath, role, problems);
  await logResearchRowCount(page, path, role, problems);
  await assertClaimCeiling(page, path, problems);
  if (path === "/research/library" && DATA_STATE === "populated") {
    const previewBtn = page.locator('[data-testid="library-report-preview-button"]');
    if ((await previewBtn.count()) === 0) {
      problems.push("library-report-preview-button missing on /research/library");
    } else {
      await previewBtn.click();
      try {
        await page.locator('[data-testid="library-report-markdown"]').waitFor({ state: "visible", timeout: 15000 });
        await assertNoValueLeaks(page, path, problems);
      } catch {
        problems.push("library-report-preview-button failed to render report markdown");
      }
    }
  }
  const firstRankedEntityHref =
    path === "/research/rankings" && DATA_STATE === "populated"
      ? await page.locator('tbody tr a[href^="/research/entities/"]').first().getAttribute("href")
      : null;
  // Dynamic detail links navigate away from the current list page, so inspect them last.
  for (const spec of DYNAMIC_DETAIL_SPECS) {
    await assertDynamicDetailRenders(page, path, role, problems, spec);
  }
  if (path === "/research/rankings" && DATA_STATE === "populated") {
    await assertFirstRankedIssuerTrace(page, firstRankedEntityHref, problems);
  }
  problems.push(...pageErrors.problems());
  return problems;
}

/** Walk every discovered live static route under one already-authenticated identity. */
async function walkRoutes(role, context, pageErrors, { warmUp = false } = {}) {
  if (warmUp) {
    for (const warmPath of ["/research/coverage", "/research/rankings", "/research/themes"]) {
      try {
        await context.request.get(`${BASE}${warmPath}`, { timeout: 15000 });
      } catch {
        // Best-effort warm-up; checkRoute performs authoritative assertions.
      }
    }
  }
  const page = await context.newPage();
  const baseOrigin = new URL(BASE).origin;
  page.on("response", (res) => {
    const status = res.status();
    if (status < 400) return;
    let parsedUrl;
    try {
      parsedUrl = new URL(res.url());
    } catch {
      return;
    }
    if (parsedUrl.origin !== baseOrigin) return;
    const reqPath = parsedUrl.pathname;
    const resourceType = res.request().resourceType();
    const isRelevantPath =
      reqPath.startsWith("/api/v1/") ||
      reqPath === "/api/health" ||
      reqPath.startsWith("/_next/") ||
      resourceType === "document" ||
      parsedUrl.searchParams.has("_rsc") ||
      reqPath === "/" ||
      reqPath === "/login" ||
      reqPath.startsWith("/research") ||
      reqPath.startsWith("/admin");
    if (!isRelevantPath) return;
    if (
      role !== "administrator" &&
      (reqPath.startsWith("/api/v1/admin") || reqPath.startsWith("/admin")) &&
      status === 403
    ) {
      return;
    }
    let pagePath = "/";
    try {
      pagePath = new URL(page.url()).pathname;
    } catch {
      // Ignore about:blank/invalid page URL.
    }
    pageErrors.record(`HTTP ${status} on ${reqPath}`, pagePath);
  });
  page.on("pageerror", (error) => {
    pageErrors.record(error.message || String(error), new URL(page.url()).pathname);
  });
  page.on("console", (msg) => {
    if (msg.type() === "error") {
      pageErrors.record(`console.error: ${msg.text()}`, new URL(page.url()).pathname);
    }
  });

  let failures = 0;
  for (const path of livePages) {
    const problems = await checkRoute(page, path, role, pageErrors);
    if (problems.length > 0) {
      failures += 1;
      console.log(`FAIL [${role}] ${path} — ${problems.join("; ")}`);
    } else {
      console.log(`ok   [${role}] ${path}`);
    }
  }
  for (const problem of pageErrors.lateProblems()) {
    failures += 1;
    console.log(`FAIL [${role}] ${problem}`);
  }
  await context.close();
  return failures;
}

setDefaultResultOrder("ipv4first");
const browser = await chromium.launch();
let failures = 0;
let sessions = [];
try {
  const identities = [{ role: "administrator", email: EMAIL, password: PASSWORD }];
  if (MEMBER_EMAIL) {
    identities.push({ role: "member", email: MEMBER_EMAIL, password: PASSWORD });
  }
  sessions = await preflightIdentities(browser, identities, { base: BASE });
  for (let i = 0; i < sessions.length; i += 1) {
    const session = sessions[i];
    failures += await walkRoutes(session.role, session.context, createPageErrorLedger(), { warmUp: i === 0 });
  }
  failures += await walkSignOutJourney(browser, { base: BASE, email: EMAIL, password: PASSWORD, gotoStable });
} finally {
  await browser.close();
}

if (failures > 0) {
  console.error(`${failures} route(s) failed live smoke checks`);
  process.exit(1);
}
console.log(`live route smoke passed: ${livePages.length} discovered static routes conform`);
