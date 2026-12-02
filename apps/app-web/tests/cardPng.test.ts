/**
 * #44: Client-side 1080x1440 foreignObject SVG packaging for Xiaohongshu PNG export.
 */

import { buildCardForeignObjectSvg, XHS_CARD_HEIGHT, XHS_CARD_WIDTH } from "../src/client/card-png";

function assert(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message);
}

const sampleHtml = "<!DOCTYPE html><html><head><title>Card</title></head><body><div>NVDA 1080x1440</div></body></html>";
const svg = buildCardForeignObjectSvg(sampleHtml);

assert(svg.includes(`width="${XHS_CARD_WIDTH}"`), "SVG must declare 1080 width");
assert(svg.includes(`height="${XHS_CARD_HEIGHT}"`), "SVG must declare 1440 height");
assert(svg.includes("<foreignObject "), "SVG must wrap card in foreignObject");
assert(svg.includes('xmlns="http://www.w3.org/1999/xhtml"'), "foreignObject HTML root must declare XHTML namespace");
assert(svg.includes("NVDA 1080x1440"), "SVG must preserve card markup");

let threwEmpty = false;
try {
  buildCardForeignObjectSvg("   ");
} catch {
  threwEmpty = true;
}
assert(threwEmpty, "empty card HTML must fail closed");

console.log("cardPng: 1080x1440 foreignObject SVG serializer verified");
