/** Workspace links resolve against the loaded file inventory. Document text stays text. */
const INLINE = /\x60([^\x60\n]+)\x60|\*\*([^*\n]+)\*\*|\[\[([^\]\n]+)\]\]|\[([^\]\n]+)\]\((?:<([^>\n]+)>|((?:[^()\s]|\([^()\n]*\))+))\)|\[(\d+)\]|\*([^*\n]+)\*/g;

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
  if (/^(?:[a-z][a-z\d+.-]*:|\/\/)/i.test(path)) return null;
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

function inline(parent, text, ctx) {
  let cursor = 0;
  for (const match of text.matchAll(INLINE)) {
    parent.append(text.slice(cursor, match.index));
    const [token, code, bold, wiki, label, anglePath, plainPath, number, italic] = match;
    if (code || bold || italic) {
      const el = document.createElement(code ? "code" : bold ? "strong" : "em");
      el.textContent = code || bold || italic;
      parent.append(el);
    } else {
      const [target, alias] = wiki ? wiki.split("|", 2) : [anglePath || plainPath, label];
      const receipt = number && ctx.citations[Number(number) - 1];
      const resolved = number ? receipt : resolvePath(target, ctx, !!wiki);
      const caption = number ? token : (alias || target).trim();
      if (resolved?.path) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = number ? "md-cite-num" : "md-inline-link";
        button.title = resolved.path;
        button.textContent = caption;
        button.addEventListener("click", () => ctx.onOpenPath(resolved.path, resolved.heading));
        parent.append(button);
      } else {
        parent.append(caption);
      }
    }
    cursor = match.index + token.length;
  }
  parent.append(text.slice(cursor));
}

export function renderMarkdownDom(text, {
  knownPaths = new Set(), citations = [], sourcePath = "", onOpenPath = () => {}
} = {}) {
  const ctx = { knownPaths, citations, sourcePath, onOpenPath };
  const fragment = document.createDocumentFragment();
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  let i = 0;
  let paragraph = null;
  let list = null;

  if (sourcePath && lines[0] === "---") {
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
    if (fence) {
      const contents = [];
      const closingFence = new RegExp("^" + fence[1][0] + "{" + fence[1].length + ",}\\s*$");
      while (i < lines.length && !closingFence.test(lines[i].trim())) contents.push(lines[i++]);
      i++;
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      code.textContent = contents.join("\n");
      pre.append(code);
      fragment.append(pre);
    } else if (heading) {
      const el = document.createElement("h" + Math.min(6, heading[1].length + 1));
      el.className = "md-heading";
      inline(el, heading[2], ctx);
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
      inline(li, item[3], ctx);
      list.append(li);
      paragraph = null;
      continue;
    } else if (line.startsWith(">")) {
      const quote = document.createElement("blockquote");
      inline(quote, line.replace(/^>\s?/, ""), ctx);
      fragment.append(quote);
    } else if (line.includes("|") && /^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$/.test(lines[i] || "")) {
      const wrap = document.createElement("div");
      wrap.className = "md-table-wrap";
      const table = document.createElement("table");
      const addCells = (row, tag, section) => {
        const tr = section.insertRow();
        for (const cell of row.trim().replace(/^\||\|$/g, "").split("|")) {
          const el = document.createElement(tag);
          inline(el, cell.trim(), ctx);
          tr.append(el);
        }
      };
      addCells(line, "th", table.createTHead());
      i++;
      const body = table.createTBody();
      while (i < lines.length && lines[i].includes("|")) addCells(lines[i++], "td", body);
      wrap.append(table);
      fragment.append(wrap);
    } else if (line) {
      if (!paragraph) {
        paragraph = document.createElement("p");
        fragment.append(paragraph);
      } else {
        paragraph.append(" ");
      }
      inline(paragraph, line, ctx);
      list = null;
      continue;
    }
    paragraph = null;
    list = null;
  }
  return fragment;
}
