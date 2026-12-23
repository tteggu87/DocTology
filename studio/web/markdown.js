/** Workspace links resolve against the loaded file inventory. Document text stays text. */
const CODE_SPAN = /(?<!`)(?<ticks>`+)(?!`)(?<code>.+?)(?<!`)\k<ticks>(?!`)/;
const IMAGE = /!\[(?<imgAlt>[^\]\n]*)\]\((?:<(?<imgAnglePath>[^>\n]+)>|(?<imgPlainPath>(?:[^()\s]|\([^()\n]*\))+))\)/;
const LINK = /\[\[(?<wiki>[^\]\n]+)\]\]|\[(?<label>[^\]\n]+)\]\((?:<(?<anglePath>[^>\n]+)>|(?<plainPath>(?:[^()\s]|\([^()\n]*\))+))\)|\[(?<number>\d+)\]/;
const INLINE = new RegExp([CODE_SPAN.source, IMAGE.source, LINK.source, /\*+|~~/.source].join("|"), "g");
const TABLE_TOKEN = new RegExp([CODE_SPAN.source, /\\[\\|]|\|/.source].join("|"), "g");
const FORMAT_TAG = { "*": "em", "**": "strong", "~~": "del" };
const EXTERNAL = /^(?:[a-z][a-z\d+.-]*:|[\\/]{2})/i;
const LOCAL_IMAGE_EXT = /\.(?:png|jpe?g|gif|webp)$/i;

export function headingSlug(text) {
  return text.normalize("NFKC").toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "-").replace(/^-|-$/g, "");
}

function locationKey(path, anchor) {
  return JSON.stringify([path, anchor || ""]);
}

function pathWithinRoot(base, path) {
  const parts = base.slice();
  for (const part of path.split("/")) {
    if (part === "..") {
      if (!parts.length) return null;
      parts.pop();
    } else if (part && part !== ".") {
      parts.push(part);
    }
  }
  return parts.join("/");
}

function resolvePath(target, ctx, wiki) {
  const [encoded, fragment = ""] = target.trim().split("#", 2);
  let path, heading;
  try {
    path = decodeURIComponent(encoded).replace(/\\/g, "/");
    heading = decodeURIComponent(fragment);
  } catch {
    return null;
  }
  if (EXTERNAL.test(path.trimStart())) return null;
  const directory = ctx.sourcePath.split("/").slice(0, -1);
  const local = pathWithinRoot(directory, path);
  const root = pathWithinRoot([], path);
  const candidates = !path ? [ctx.sourcePath] :
    (wiki || path.startsWith("/") ? [root, local] : [local, root]);
  for (const candidate of candidates) {
    if (!candidate) continue;
    for (const name of [candidate, candidate + ".md"]) {
      if (ctx.knownPaths.has(name)) return { path: name, heading };
    }
  }
  const folded = candidates.filter(Boolean).flatMap(p => [p.toLowerCase(), p.toLowerCase() + ".md"]);
  const samePath = [...ctx.knownPaths].filter(p => folded.includes(p.toLowerCase()));
  if (samePath.length === 1) return { path: samePath[0], heading };
  if (path && !path.includes("/") && (wiki || !ctx.sourcePath)) {
    const stem = path.replace(/\.md$/i, "").toLowerCase();
    const matches = [...ctx.knownPaths].filter((p) =>
      p.split("/").pop().replace(/\.md$/i, "").toLowerCase() === stem);
    if (matches.length === 1) return { path: matches[0], heading };
  }
  return null;
}

function imageNode(fields, ctx) {
  const alt = (fields.imgAlt || "").trim();
  const rawTarget = (fields.imgAnglePath || fields.imgPlainPath || "").trim();
  const [encoded] = rawTarget.split("#", 2);
  let target;
  try {
    target = decodeURIComponent(encoded).replace(/\\/g, "/");
  } catch {
    return { text: alt };
  }
  if (!target || EXTERNAL.test(target.trimStart()) || !LOCAL_IMAGE_EXT.test(target)) {
    return { text: alt };
  }
  const directory = ctx.sourcePath ? ctx.sourcePath.split("/").slice(0, -1) : [];
  const resolved = target.startsWith("/") ? pathWithinRoot([], target) : pathWithinRoot(directory, target);
  if (!resolved || !/^(?:raw|wiki)\//.test(resolved)) {
    return { text: alt };
  }
  const img = document.createElement("img");
  img.className = "md-image";
  img.setAttribute("src", "/api/v2/files/raw?path=" + encodeURIComponent(resolved));
  img.setAttribute("alt", alt || resolved.split("/").pop());
  img.setAttribute("loading", "lazy");
  return { text: alt, node: img };
}

function linkNode(fields, token, ctx) {
  const { wiki, label, anglePath, plainPath, number } = fields;
  const [target, alias] = wiki ? wiki.split("|", 2) : [anglePath || plainPath, label];
  const caption = number ? token : (alias || target).trim();
  const resolved = number ? ctx.citations[Number(number) - 1] : resolvePath(target, ctx, !!wiki);
  if (!resolved?.path || EXTERNAL.test(resolved.path.trimStart())) return { text: caption };

  const index = number ? Number(number) - 1
    : ctx.citationIndex.get(locationKey(resolved.path, resolved.heading)) ?? ctx.legacyIndex.get(resolved.path);
  const receipt = ctx.citations[index];
  const sourceChip = receipt && !number && caption === "출처";
  const button = document.createElement("button");
  button.type = "button";
  button.className = number || sourceChip ? "md-cite-num" : "md-inline-link";
  button.title = sourceChip ? `${receipt.title || resolved.path} (${resolved.path})` : resolved.path;
  button.dataset.anchor = resolved.heading || "";
  button.textContent = sourceChip ? String(index + 1) : caption;
  if (sourceChip) button.setAttribute("aria-label", button.title);
  if (receipt && !number && !sourceChip) {
    button.className += " md-inline-cited";
    const badge = document.createElement("span");
    badge.className = "md-inline-cite-num";
    badge.textContent = `[${index + 1}]`;
    button.append(badge);
  }
  button.addEventListener("click", () => {
    if (receipt && ctx.onOpenCitation) ctx.onOpenCitation(receipt);
    else if (receipt) ctx.onOpenPath(resolved.path, number ? receipt.heading || "" : resolved.heading, receipt.sha256);
    else ctx.onOpenPath(resolved.path, resolved.heading);
  });
  return { text: caption, node: button };
}

function inline(parent, text, ctx, headingParts) {
  const tokens = [];
  const open = [];
  let cursor = 0;
  for (const match of text.matchAll(INLINE)) {
    if (match.index > cursor) tokens.push({ text: text.slice(cursor, match.index) });
    const token = match[0];
    cursor = match.index + token.length;
    if (match.groups.code !== undefined) {
      const node = document.createElement("code");
      node.textContent = match.groups.code;
      tokens.push({ text: node.textContent, node });
    } else if (match.groups.imgAlt !== undefined) {
      tokens.push(imageNode(match.groups, ctx));
    } else if (token.startsWith("[")) {
      tokens.push(linkNode(match.groups, token, ctx));
    } else {
      // Pair delimiters around whole tokens so code and link destinations stay literal.
      const canClose = match.index > 0 && /\S/.test(text[match.index - 1]);
      const canOpen = cursor < text.length && /\S/.test(text[cursor]);
      let remaining = token;
      while (remaining) {
        const at = canClose ? open.findLastIndex(t => remaining.startsWith(t.text)) : -1;
        if (at !== -1) {
          const opener = open[at];
          open.length = at;
          opener.end = tokens.length;
          tokens.push({ text: opener.text });
          remaining = remaining.slice(opener.text.length);
        } else {
          const marker = remaining.slice(0, 2);
          const delimiter = { text: marker };
          tokens.push(delimiter);
          if (canOpen && !open.some(t => t.text === marker)) open.push(delimiter);
          remaining = remaining.slice(marker.length);
        }
      }
    }
  }
  if (cursor < text.length) tokens.push({ text: text.slice(cursor) });

  function appendRange(container, start, end) {
    for (let i = start; i < end; i++) {
      const part = tokens[i];
      if (part.end !== undefined) {
        const el = document.createElement(FORMAT_TAG[part.text]);
        appendRange(el, i + 1, part.end);
        container.append(el);
        i = part.end;
      } else {
        container.append(part.node || part.text);
        headingParts?.push(part.text);
      }
    }
  }
  appendRange(parent, 0, tokens.length);
}

function splitTableCells(line) {
  const value = line.trim();
  const cells = [];
  let cell = "";
  let cursor = 0;
  let hasSeparator = false;
  for (const match of value.matchAll(TABLE_TOKEN)) {
    cell += value.slice(cursor, match.index);
    const token = match[0];
    if (token === "|") {
      hasSeparator = true;
      if (match.index > 0) cells.push(cell.trim());
      cell = "";
    } else {
      cell += token.startsWith("\\") ? token.slice(1) : token;
    }
    cursor = match.index + token.length;
  }
  if (!hasSeparator) return null;
  cell += value.slice(cursor);
  if (cell || !value.endsWith("|")) cells.push(cell.trim());
  return cells;
}

function tableColumns(header, delimiter) {
  if (!header.includes("|") || !delimiter?.includes("-")) return null;
  const labels = splitTableCells(header);
  const rules = splitTableCells(delimiter);
  if (!labels?.length || labels.length !== rules?.length || !rules.every(r => /^:?-{3,}:?$/.test(r))) return null;
  return labels.map((label, i) => {
    const rule = rules[i];
    const align = rule.endsWith(":") ? (rule.startsWith(":") ? "center" : "right") : "left";
    return { label, align };
  });
}

function appendRow(section, tag, cells, columns, ctx, line) {
  const row = section.insertRow();
  row.dataset.sourceLine = String(line);
  columns.forEach(({ align }, i) => {
    const el = document.createElement(tag);
    el.className = "md-align-" + align;
    if (tag === "th") el.setAttribute("scope", "col");
    inline(el, cells[i] || "", ctx);
    row.append(el);
  });
}

export function renderMarkdownDom(text, {
  knownPaths = new Set(),
  citations = [],
  sourcePath = "",
  onOpenCitation,
  onOpenPath = () => {},
} = {}) {
  const citationIndex = new Map();
  const legacyIndex = new Map();
  citations.forEach((receipt, i) => {
    if (!receipt?.path) return;
    const key = locationKey(receipt.path, receipt.anchor);
    if (!citationIndex.has(key)) citationIndex.set(key, i);
    if (sourcePath && receipt.anchor == null && !legacyIndex.has(receipt.path)) legacyIndex.set(receipt.path, i);
  });
  const ctx = { knownPaths, citations, citationIndex, legacyIndex, sourcePath, onOpenPath, onOpenCitation };
  const fragment = document.createDocumentFragment();
  const lines = String(text ?? "").split(/\r\n|[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]/);
  let i = 0;
  let paragraph = null;
  let list = null;

  if (sourcePath && ctx.allowFrontmatter !== false && lines[0] === "---") {
    const end = lines.indexOf("---", 1);
    if (end > 0) {
      const details = document.createElement("details");
      details.className = "md-properties";
      const summary = document.createElement("summary");
      summary.textContent = "문서 속성";
      const pre = document.createElement("pre");
      pre.textContent = lines.slice(1, end).join("\n");
      details.append(summary, pre);
      fragment.append(details);
      i = end + 1;
    }
  }
  while (i < lines.length) {
    const line = lines[i++].trim();
    const fence = /^(`{3,}|~{3,})/.exec(line);
    const heading = /^(#{1,6})\s+(.+)$/.exec(line);
    const item = /^([-*+]|(\d+)\.)\s+(.+)$/.exec(line);
    let columns;
    if (fence) {
      const startLine = i;
      const contents = [];
      const closingFence = new RegExp("^" + fence[1][0] + "{" + fence[1].length + ",}\\s*$");
      while (i < lines.length && !closingFence.test(lines[i].trim())) contents.push(lines[i++]);
      i++;
      const pre = document.createElement("pre");
      pre.dataset.sourceLine = String(startLine);
      pre.dataset.endLine = String(i);
      const code = document.createElement("code");
      code.textContent = contents.join("\n");
      pre.append(code);
      fragment.append(pre);
    } else if (heading) {
      const el = document.createElement("h" + Math.min(6, heading[1].length + 1));
      el.className = "md-heading";
      el.dataset.sourceLine = String(i);
      const headingParts = [];
      inline(el, heading[2], ctx, headingParts);
      el.dataset.headingSlug = headingSlug(headingParts.join(""));
      fragment.append(el);
    } else if (/^(?:---+|\*\*\*+|___+)$/.test(line)) {
      fragment.append(document.createElement("hr"));
    } else if (item) {
      const tag = item[2] ? "ol" : "ul";
      if (list?.localName !== tag) {
        list = document.createElement(tag);
        if (item[2]) list.start = Number(item[2]);
        fragment.append(list);
      }
      const li = document.createElement("li");
      li.dataset.sourceLine = String(i);
      inline(li, item[3], ctx);
      list.append(li);
      paragraph = null;
      continue;
    } else if (line.startsWith(">")) {
      const quote = document.createElement("blockquote");
      let quoted = line;
      for (;;) {
        const p = document.createElement("p");
        p.dataset.sourceLine = String(i);
        inline(p, quoted.replace(/^>\s?/, ""), ctx);
        quote.append(p);
        if (!lines[i]?.trimStart().startsWith(">")) break;
        quoted = lines[i++].trim();
      }
      fragment.append(quote);
    } else if ((columns = tableColumns(line, lines[i]))) {
      const wrap = document.createElement("div");
      wrap.className = "md-table-wrap";
      wrap.setAttribute("role", "region");
      wrap.setAttribute("aria-label", "표");
      wrap.setAttribute("tabindex", "0");
      const table = document.createElement("table");
      appendRow(table.createTHead(), "th", columns.map(c => c.label), columns, ctx, i);
      i++;
      const body = table.createTBody();
      while (i < lines.length && lines[i].includes("|") && !/^\s*(?:`{3,}|~{3,})/.test(lines[i])) {
        const cells = splitTableCells(lines[i]);
        if (!cells) break;
        appendRow(body, "td", cells, columns, ctx, i + 1);
        i++;
      }
      wrap.append(table);
      fragment.append(wrap);
    } else if (line) {
      if (!paragraph) {
        paragraph = document.createElement("p");
        paragraph.dataset.sourceLine = String(i);
        fragment.append(paragraph);
      } else {
        paragraph.append(" ");
      }
      inline(paragraph, line, ctx);
      paragraph.dataset.endLine = String(i);
      list = null;
      continue;
    }
    paragraph = null;
    list = null;
  }
  return fragment;
}
