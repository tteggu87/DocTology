// One document per process. The caller chooses an installed module, never the document.
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const [, , entry, extension, outputLimit] = process.argv;
const expected = {
  ".hwp": ["hwp", "hwp3"], ".hwpx": ["hwpx"], ".hml": ["hwpml"], ".hwpml": ["hwpml"],
  ".xls": ["xls"], ".xlsx": ["xlsx"], ".pdf": ["pdf"],
  ".png": ["image"], ".jpg": ["image"], ".jpeg": ["image"], ".webp": ["image"],
};

// A document heading belongs below its verified page / sheet / section anchor.
// Otherwise a title at level 1 or 2 would immediately close that anchor.
function nestedHeadings(markdown) {
  let fence = "";
  return markdown.split("\n").map(line => {
    const marker = line.match(/^ {0,3}(`{3,}|~{3,})/u)?.[1];
    if (marker) {
      if (!fence) fence = marker;
      else if (marker.startsWith(fence) && line.trim() === marker) fence = "";
      return line;
    }
    return fence ? line : line.replace(/^(#{1,6})(?=[ \t])/u, hash => ("##" + hash).slice(0, 6));
  }).join("\n");
}

function render(result) {
  if (!result.success) return { error: result.code || "PARSE_ERROR" };
  if (!expected[extension]?.includes(result.fileType)) return { error: "FORMAT_MISMATCH" };

  const warnings = new Set((result.warnings || []).map(w => w.code || "PARSER_WARNING"));
  const mode = result.metadata?.pageMode;
  let pageMode = ["xls", "xlsx"].includes(result.fileType) ? "sheet"
    : ["section", "layout"].includes(mode) ? mode : "unknown";
  const count = result.metadata?.pageCount ?? result.pageCount;
  const pageCount = Number.isSafeInteger(count) && count > 0 ? count : null;
  const pages = result.pages || [];
  let body = result.markdown;
  if (!body.trim()) warnings.add("EMPTY_EXTRACTION");
  if (result.isImageBased || result.qualitySummary?.needsOcr ||
      result.pageQuality?.some(page => page.needsOcr)) warnings.add("NEEDS_OCR");

  if (pageMode !== "unknown") {
    // Printed page numbers, section numbers and workbook tabs are different
    // coordinate systems. Never infer a number from a page's array position.
    const label = { layout: "Page", section: "Section", sheet: "Sheet" }[pageMode];
    const compact = text => text.replace(/\s+/gu, "");
    const aligned = pages.length && pages.every((p, i) =>
      Number.isSafeInteger(p.pageNumber) && p.pageNumber > (i ? pages[i - 1].pageNumber : 0)
        && (!pageCount || p.pageNumber <= pageCount))
        && compact(pages.map(p => p.markdown).join("\n")) === compact(body);
    if (aligned) {
      if (pageCount && pages.length !== pageCount) warnings.add("PARTIAL_PARSE");
      if (pages.some(page => !page.markdown.trim())) warnings.add("EMPTY_PAGE");
      body = pages.map(p => `## ${label} ${p.pageNumber}\n\n${nestedHeadings(p.markdown)}`).join("\n\n");
    } else {
      // Some formats append notes to the full Markdown. Preserve them rather
      // than silently discarding material just to produce page headings.
      pageMode = "unknown";
      warnings.add("UNALIGNED_PAGES");
    }
  }
  // GFM has no rowspan or colspan. Attach the original spans to the exact
  // table only when its block rendering can be aligned without guessing.
  const merged = result.blocks?.some(b => b.table?.cells?.some(row =>
    row.some(cell => cell?.rowSpan > 1 || cell?.colSpan > 1)));
  if (merged) {
    const tables = blocksToChunks?.(result.blocks, { tableFormat: "gfm", includeTableCells: true })
      .filter(chunk => chunk.table?.merges?.length) || [];
    if (!tables.length) warnings.add("UNALIGNED_TABLE");
    const inserts = [];
    for (const { text, table } of tables) {
      const at = body.indexOf(text);
      if (!text || at < 0 || body.lastIndexOf(text) !== at || table.merges.length > 128) {
        warnings.add("UNALIGNED_TABLE");
        continue;
      }
      const ranges = table.merges.map(m => "R" + (m.row + 1) + "C" + (m.col + 1) +
        "–R" + (m.row + m.rowSpan) + "C" + (m.col + m.colSpan));
      inserts.push({ at, note: "표 병합 범위(표 내부 행·열): " + ranges.join(", ") + "\n\n" });
    }
    for (const { at, note } of inserts.sort((a, b) => b.at - a.at)) {
      body = body.slice(0, at) + note + body.slice(at);
    }
  }
  return { body, pageMode, pageCount, warnings: [...warnings] };
}

const { parse, blocksToChunks } = await import(pathToFileURL(entry).href);
const result = await parse(readFileSync(0), {
  plain: true, tableFormat: "gfm", keepTrailingEmptyCols: true, memos: true,
  removeHeaderFooter: false, ocr: false, formulaOcr: false, hancomFallback: false,
});
const output = JSON.stringify(render(result));
process.stdout.write(Buffer.byteLength(output) <= Number(outputLimit) ? output : '{"error":"OUTPUT_TOO_LARGE"}');
