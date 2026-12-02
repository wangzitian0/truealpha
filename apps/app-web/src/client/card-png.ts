/**
 * Client-side 1080x1440 Xiaohongshu PNG renderer and download helper for verified HTML cards (#44).
 */

export const XHS_CARD_WIDTH = 1080;
export const XHS_CARD_HEIGHT = 1440;

function serializeHtmlAsXhtml(html: string): string {
  const trimmed = html.trim();
  if (!trimmed) {
    throw new Error("Card HTML content is empty.");
  }
  if (typeof DOMParser !== "undefined" && typeof XMLSerializer !== "undefined") {
    const doc = new DOMParser().parseFromString(trimmed, "text/html");
    const serialized = new XMLSerializer().serializeToString(doc.documentElement);
    return serialized.replace(/^<html(?![^>]*xmlns=)/i, '<html xmlns="http://www.w3.org/1999/xhtml"');
  }
  const hasHtml = /<html\b/i.test(trimmed);
  const body = trimmed.replace(/^<!doctype[^>]*>/i, "").trim();
  if (!hasHtml) {
    return `<html xmlns="http://www.w3.org/1999/xhtml"><head><meta charset="utf-8" /></head><body>${body}</body></html>`;
  }
  return body.replace(/<html(?![^>]*xmlns=)/i, '<html xmlns="http://www.w3.org/1999/xhtml"');
}

export function buildCardForeignObjectSvg(
  html: string,
  width: number = XHS_CARD_WIDTH,
  height: number = XHS_CARD_HEIGHT,
): string {
  const xhtml = serializeHtmlAsXhtml(html);
  return (
    `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">` +
    `<foreignObject x="0" y="0" width="${width}" height="${height}">${xhtml}</foreignObject>` +
    `</svg>`
  );
}

export async function renderCardHtmlToPngBlob(
  html: string,
  width: number = XHS_CARD_WIDTH,
  height: number = XHS_CARD_HEIGHT,
): Promise<Blob> {
  const svg = buildCardForeignObjectSvg(html, width, height);
  const svgUrl = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml;charset=utf-8" }));
  try {
    const img = await new Promise<HTMLImageElement>((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("Failed to rasterize card HTML SVG."));
      el.src = svgUrl;
    });
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) {
      throw new Error("Canvas 2D context is unavailable.");
    }
    ctx.drawImage(img, 0, 0, width, height);
    return await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob((blob) => {
        if (blob) {
          resolve(blob);
        } else {
          reject(new Error("Failed to encode PNG image."));
        }
      }, "image/png");
    });
  } finally {
    URL.revokeObjectURL(svgUrl);
  }
}

export function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}
