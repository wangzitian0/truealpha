export const VALUE_LEAK_PATTERN = /\bundefined\b|\[object Object\]|\bNaN\b|\bnull\b/;

/** First leaked JS value in `text`, ignoring the exact strings of `modelTexts` (elements marked `data-model-text`). */
export function findValueLeak(text, modelTexts = []) {
  let rest = text;
  for (const modelText of modelTexts) if (modelText) rest = rest.split(modelText).join("");
  const leak = rest.match(VALUE_LEAK_PATTERN);
  return leak ? leak[0] : null;
}
