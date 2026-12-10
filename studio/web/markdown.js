/**
 * Safe DOM-based Markdown, [[wikilink]], and [1] citation renderer for DocTology Studio v2.
 * Constructs every node via document.createElement + textContent only for XSS safety.
 */

const INLINE_TOKEN_RE =
  /(`[^`\n]+`|\*\*[^*\n]+\*\*|\[([^\]]+)\]\(([^)\s]+)\)|\[\[([^\]\n]+)\]\]|\[(\d+)\])/g;

function normalizePath(raw) {
  return String(raw || "")
    .replace(/\\/g, "/")
    .replace(/^\/+/, "")
    .split("#")[0];
}

function resolveKnownPath(candidate, knownPaths) {
  const norm = normalizePath(candidate);
  if (!norm) return null;
  if (knownPaths.has(norm)) return norm;
  if (knownPaths.has(`${norm}.md`)) return `${norm}.md`;
  const lower = norm.toLowerCase();
  for (const p of knownPaths) {
    const stem = p.split("/").pop().replace(/\.md$/i, "").toLowerCase();
    if (stem === lower || p.toLowerCase() === lower) {
      return p;
    }
  }
  return null;
}

function appendInlineNodes(parent, text, { knownPaths, citations, onOpenPath }) {
  let cursor = 0;
  INLINE_TOKEN_RE.lastIndex = 0;
  let match;

  while ((match = INLINE_TOKEN_RE.exec(text)) !== null) {
    if (match.index > cursor) {
      parent.appendChild(document.createTextNode(text.slice(cursor, match.index)));
    }
    const token = match[0];

    if (token.startsWith("`") && token.endsWith("`")) {
      const code = document.createElement("code");
      code.className = "md-code";
      code.textContent = token.slice(1, -1);
      parent.appendChild(code);
    } else if (token.startsWith("**") && token.endsWith("**")) {
      const strong = document.createElement("strong");
      strong.textContent = token.slice(2, -2);
      parent.appendChild(strong);
    } else if (match[2] !== undefined && match[3] !== undefined) {
      // [label](href)
      const label = match[2];
      const href = match[3];
      const resolved = resolveKnownPath(href, knownPaths);
      if (resolved) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "md-inline-link";
        btn.textContent = label;
        btn.title = resolved;
        btn.addEventListener("click", () => onOpenPath(resolved));
        parent.appendChild(btn);
      } else {
        parent.appendChild(document.createTextNode(label));
      }
    } else if (match[4] !== undefined) {
      // [[target|label]]
      const [rawTarget, rawLabel] = match[4].split("|");
      const resolved = resolveKnownPath(rawTarget.trim(), knownPaths);
      const label = (rawLabel || rawTarget).trim();
      if (resolved) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "md-inline-link md-wikilink";
        btn.textContent = label;
        btn.title = resolved;
        btn.addEventListener("click", () => onOpenPath(resolved));
        parent.appendChild(btn);
      } else {
        parent.appendChild(document.createTextNode(label));
      }
    } else if (match[5] !== undefined) {
      // [1] citation number
      const idx = Number(match[5]) - 1;
      const cited = citations[idx];
      if (cited && cited.path) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "md-cite-num";
        btn.textContent = `[${match[5]}]`;
        btn.title = cited.path;
        btn.addEventListener("click", () => onOpenPath(cited.path));
        parent.appendChild(btn);
      } else {
        parent.appendChild(document.createTextNode(token));
      }
    }

    cursor = match.index + token.length;
  }

  if (cursor < text.length) {
    parent.appendChild(document.createTextNode(text.slice(cursor)));
  }
}

export function renderMarkdownDom(text, { knownPaths = new Set(), citations = [], onOpenPath = () => {} } = {}) {
  const frag = document.createDocumentFragment();
  const lines = String(text || "").replace(/\r\n/g, "\n").split("\n");
  const ctx = { knownPaths, citations, onOpenPath };

  let inFence = false;
  let fenceLines = [];
  let listEl = null;
  let listType = null;

  const flushList = () => {
    if (listEl) {
      frag.appendChild(listEl);
      listEl = null;
      listType = null;
    }
  };

  for (const line of lines) {
    if (line.trim().startsWith("```")) {
      flushList();
      if (!inFence) {
        inFence = true;
        fenceLines = [];
      } else {
        const pre = document.createElement("pre");
        pre.className = "md-pre";
        const code = document.createElement("code");
        code.textContent = fenceLines.join("\n");
        pre.appendChild(code);
        frag.appendChild(pre);
        inFence = false;
        fenceLines = [];
      }
      continue;
    }

    if (inFence) {
      fenceLines.push(line);
      continue;
    }

    const trimmed = line.trim();
    if (!trimmed) {
      flushList();
      continue;
    }

    const headingMatch = /^(#{1,3})\s+(.+)$/.exec(trimmed);
    if (headingMatch) {
      flushList();
      const level = Math.min(headingMatch[1].length + 2, 5); // h3..h5 inside chat
      const h = document.createElement(`h${level}`);
      h.className = "md-heading";
      appendInlineNodes(h, headingMatch[2], ctx);
      frag.appendChild(h);
      continue;
    }

    const ulMatch = /^[-*]\s+(.+)$/.exec(trimmed);
    if (ulMatch) {
      if (listType !== "ul") {
        flushList();
        listEl = document.createElement("ul");
        listEl.className = "md-list";
        listType = "ul";
      }
      const li = document.createElement("li");
      appendInlineNodes(li, ulMatch[1], ctx);
      listEl.appendChild(li);
      continue;
    }

    const olMatch = /^\d+\.\s+(.+)$/.exec(trimmed);
    if (olMatch) {
      if (listType !== "ol") {
        flushList();
        listEl = document.createElement("ol");
        listEl.className = "md-list";
        listType = "ol";
      }
      const li = document.createElement("li");
      appendInlineNodes(li, olMatch[1], ctx);
      listEl.appendChild(li);
      continue;
    }

    flushList();
    const p = document.createElement("p");
    p.className = "md-p";
    appendInlineNodes(p, trimmed, ctx);
    frag.appendChild(p);
  }

  flushList();
  if (inFence && fenceLines.length) {
    const pre = document.createElement("pre");
    pre.className = "md-pre";
    const code = document.createElement("code");
    code.textContent = fenceLines.join("\n");
    pre.appendChild(code);
    frag.appendChild(pre);
  }

  return frag;
}
