/**
 * #1716 / #1748: Zero-database frontend dependencies and single OpenAPI 3.1 contract conformance check.
 */

import { execFileSync } from "node:child_process";
import { readdirSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

const APP_ROOT = new URL("../", import.meta.url).pathname;
const openapi = JSON.parse(readFileSync(join(APP_ROOT, "openapi.json"), "utf8")) as {
  paths?: Record<string, Record<string, { operationId?: string }>>;
};
const paths = Object.keys(openapi.paths ?? {});
assert(paths.length > 0, "expected OpenAPI paths to be non-empty");

const opIds = new Set<string>();
for (const [path, methods] of Object.entries(openapi.paths ?? {})) {
  for (const [method, op] of Object.entries(methods)) {
    const id = op.operationId ?? "";
    assert(id.length > 0, `missing operationId on ${method.toUpperCase()} ${path}`);
    assert(!opIds.has(id), `duplicate operationId: ${id}`);
    opIds.add(id);
  }
}
assert(opIds.size > 0, "expected non-empty OpenAPI HTTP operations");

const generatedTs = readFileSync(join(APP_ROOT, "src/client/openapi.generated.ts"), "utf8");
const tmpOut = join(tmpdir(), `openapi-ratchet-${process.pid}.ts`);
try {
  execFileSync(join(APP_ROOT, "node_modules/.bin/openapi-typescript"), [join(APP_ROOT, "openapi.json"), "-o", tmpOut], { stdio: "pipe" });
  const normalized = "// Auto-generated from openapi.json\n" + readFileSync(tmpOut, "utf8")
    .replace(/\/\*[\s\S]*?\*\//g, "").split(/\r?\n/).map((l) => l.trim())
    .filter((l) => l && !/^[a-zA-Z0-9_?]+:\s*never;?$/.test(l) && !/^parameters:\s*\{\s*\};?$/.test(l))
    .join(" ").replace(/\s*([{};:,])\s*/g, "$1")
    .replace(/export(interface|type)/g, "\nexport $1").replace(/("\/[^"]+":\{)/g, "\n$1").trim() + "\n";
  assert(normalized === generatedTs, "src/client/openapi.generated.ts drifted from openapi.json; run bun run generate:api");
} finally {
  rmSync(tmpOut, { force: true });
}

for (const p of paths) {
  assert(generatedTs.includes(`"${p}"`), `openapi.generated.ts missing path ${p}`);
}

const pkg = JSON.parse(readFileSync(join(APP_ROOT, "package.json"), "utf8")) as {
  dependencies?: Record<string, string>;
  devDependencies?: Record<string, string>;
};
const allDeps = { ...(pkg.dependencies ?? {}), ...(pkg.devDependencies ?? {}) };
for (const forbidden of ["pg", "@types/pg", "@aws-sdk/client-s3", "bcryptjs", "@types/bcryptjs", "jose"]) {
  assert(!(forbidden in allDeps), `forbidden DB/auth package ${forbidden} in package.json`);
}

// CF-9: api.ts must bind directly to generated OpenAPI paths, and no UI/component file may issue raw fetch().
const apiTs = readFileSync(join(APP_ROOT, "src/client/api.ts"), "utf8");
assert(
  apiTs.includes('from "./openapi.generated"') && /\bpaths\b/.test(apiTs) && apiTs.includes("keyof paths"),
  "src/client/api.ts must bind API routes to keyof paths from ./openapi.generated",
);
function walkTs(dir: string): string[] {
  const out: string[] = [];
  for (const ent of readdirSync(dir, { withFileTypes: true })) {
    const full = join(dir, ent.name);
    if (ent.isDirectory()) out.push(...walkTs(full));
    else if (/\.(ts|tsx)$/.test(ent.name)) out.push(full);
  }
  return out;
}
const ALLOWED_RAW_FETCH = new Set(["src/client/api.ts", "src/client/telemetry.ts", "src/server/auth/session.ts"]);
for (const file of walkTs(join(APP_ROOT, "src"))) {
  const rel = relative(APP_ROOT, file).replace(/\\/g, "/");
  if (ALLOWED_RAW_FETCH.has(rel)) continue;
  const src = readFileSync(file, "utf8");
  assert(!/\bfetch\s*\(/.test(src), `CF-9 violation: raw fetch() found in ${rel}; route through src/client/api.ts`);
}

console.log(`apiSurfaceRatchet: ${paths.length} OpenAPI paths (${opIds.size} ops) and zero-DB/zero-raw-fetch verified`);
