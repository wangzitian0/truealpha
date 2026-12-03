import { sanitizeRedirectPath } from "@/client/redirect";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

const allowed: Array<[string, string]> = [
  ["/research", "/research"],
  ["/research/rankings?universe=all&convention=consensus", "/research/rankings?universe=all&convention=consensus"],
  ["/research/entities/issuer%3ANVDA#trace", "/research/entities/issuer%3ANVDA#trace"],
  ["/admin/datahub", "/admin/datahub"],
];

for (const [input, expected] of allowed) {
  const actual = sanitizeRedirectPath(input);
  assert(actual === expected, `expected ${expected} for ${input}, got ${actual}`);
}

const blocked = [
  "",
  null,
  undefined,
  "https://evil.example/steal",
  "http://evil.example",
  "//evil.example/steal",
  "/\\evil.example",
  "\\evil.example",
  "javascript:alert(1)",
  "data:text/html,<script>alert(1)</script>",
  "/research\nhttps://evil.example",
  "  //evil.example  ",
  "relative-path",
];

for (const input of blocked) {
  const actual = sanitizeRedirectPath(input);
  assert(actual === "/research", `expected /research fallback for ${String(input)}, got ${actual}`);
}

console.log(`authRedirect: verified ${allowed.length} safe and ${blocked.length} blocked redirect targets`);
