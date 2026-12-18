/**
 * #2149: walk-tree rejects leaked JS values on a page, but not the words of model-written text that the page
 * marks with `data-model-text` (the LLM critic's notes on /admin/datahub may say "null").
 */

export {};

const bunTestModuleId = "bun:test";
const { test, expect } = (await import(bunTestModuleId)) as {
  test: (name: string, fn: () => void) => void;
  expect: (value: unknown) => { toBe: (expected: unknown) => void };
};

const { findValueLeak } = await import("../e2e/value-leaks.mjs");

const NOTE = "rows carry null snapshot/execution/materialized-output ids";

test("a leaked value outside model text is reported", () => {
  expect(findValueLeak(`Violations null\n${NOTE}`, [NOTE])).toBe("null");
  expect(findValueLeak("price NaN", [])).toBe("NaN");
  expect(findValueLeak("[object Object]", [NOTE])).toBe("[object Object]");
});

test("the word null inside marked model text is not a leak", () => {
  expect(findValueLeak(`Violations 4\n${NOTE}`, [NOTE])).toBe(null);
});

test("a marked text that also carries undefined is still reported", () => {
  expect(findValueLeak(`ok ${NOTE} undefined`, [NOTE])).toBe("undefined");
});
