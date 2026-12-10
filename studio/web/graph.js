/**
 * Citation-focus Knowledge Graph SVG renderer for DocTology Studio v2.
 * Preserves v1's BFS shortest-path citation focus using pure SVG DOM nodes.
 */

const SVG_NS = "http://www.w3.org/2000/svg";

function edgeKey(a, b) {
  return a < b ? `${a}\u0000${b}` : `${b}\u0000${a}`;
}

export function computeCitationFocus(nodes = [], edges = [], citedPaths = []) {
  const nodeIds = new Set(nodes.map((n) => n.id));
  const cited = new Set(citedPaths.filter((id) => nodeIds.has(id)));
  const adjacency = new Map(nodes.map((n) => [n.id, []]));

  for (const edge of edges) {
    if (!adjacency.has(edge.source) || !adjacency.has(edge.target)) continue;
    adjacency.get(edge.source).push(edge.target);
    adjacency.get(edge.target).push(edge.source);
  }

  const focusNodes = new Set(cited);
  const focusEdges = new Set();
  const citedList = [...cited];

  if (citedList.length === 1) {
    for (const nb of adjacency.get(citedList[0]) || []) {
      focusNodes.add(nb);
      focusEdges.add(edgeKey(citedList[0], nb));
    }
  } else if (citedList.length > 1) {
    for (let i = 0; i < citedList.length; i += 1) {
      for (let j = i + 1; j < citedList.length; j += 1) {
        const start = citedList[i];
        const goal = citedList[j];
        const queue = [start];
        const prev = new Map([[start, null]]);

        while (queue.length && !prev.has(goal)) {
          const cur = queue.shift();
          for (const nb of adjacency.get(cur) || []) {
            if (prev.has(nb)) continue;
            prev.set(nb, cur);
            queue.push(nb);
          }
        }
        if (!prev.has(goal)) continue;
        let cur = goal;
        while (cur && prev.get(cur) !== null) {
          const parent = prev.get(cur);
          focusNodes.add(cur);
          focusNodes.add(parent);
          focusEdges.add(edgeKey(cur, parent));
          cur = parent;
        }
      }
    }
  }

  return { cited, focusNodes, focusEdges };
}

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs)) {
    el.setAttribute(k, String(v));
  }
  return el;
}

export function renderKnowledgeGraph(
  container,
  { nodes = [], edges = [], citedPaths = [], focusOnly = true, activePath = null, onSelectNode = () => {} } = {}
) {
  container.replaceChildren();

  if (!nodes.length) {
    const empty = document.createElement("div");
    empty.className = "doc-meta";
    empty.textContent = "표시할 지식 그래프 노드가 없습니다.";
    container.appendChild(empty);
    return;
  }

  const { cited, focusNodes, focusEdges } = computeCitationFocus(nodes, edges, citedPaths);
  const useFocus = focusOnly && focusNodes.size > 0;
  const visibleNodes = useFocus ? nodes.filter((n) => focusNodes.has(n.id)) : nodes.slice(0, 60);
  const visibleIds = new Set(visibleNodes.map((n) => n.id));
  const visibleEdges = edges.filter((e) => visibleIds.has(e.source) && visibleIds.has(e.target));

  const width = container.clientWidth || 330;
  const height = Math.min(430, Math.max(270, width));

  const cx = width / 2;
  const cy = height / 2;
  const radius = Math.min(width, height) * 0.38;

  // Deterministic circular/concentric layout (cited nodes on inner ring)
  const inner = visibleNodes.filter((n) => cited.has(n.id));
  const outer = visibleNodes.filter((n) => !cited.has(n.id));
  const positions = new Map();

  const placeRing = (list, r) => {
    list.forEach((node, idx) => {
      const angle = (2 * Math.PI * idx) / Math.max(1, list.length) - Math.PI / 2;
      positions.set(node.id, {
        x: cx + (list.length === 1 && r < radius ? 0 : Math.cos(angle) * r),
        y: cy + (list.length === 1 && r < radius ? 0 : Math.sin(angle) * r),
      });
    });
  };

  if (inner.length && outer.length) {
    placeRing(inner, radius * 0.48);
    placeRing(outer, radius);
  } else {
    placeRing(visibleNodes, visibleNodes.length === 1 ? 0 : radius * 0.82);
  }

  const svg = svgEl("svg", {
    viewBox: `0 0 ${width} ${height}`,
    class: "kg-svg",
    role: "group",
    "aria-label": "지식 그래프",
  });

  // Edges
  for (const edge of visibleEdges) {
    const p1 = positions.get(edge.source);
    const p2 = positions.get(edge.target);
    if (!p1 || !p2) continue;
    const isFocusEdge = focusEdges.has(edgeKey(edge.source, edge.target));
    svg.appendChild(
      svgEl("line", {
        x1: p1.x.toFixed(1),
        y1: p1.y.toFixed(1),
        x2: p2.x.toFixed(1),
        y2: p2.y.toFixed(1),
        class: isFocusEdge ? "kg-edge kg-edge-focus" : "kg-edge",
      })
    );
  }

  const labels = [];
  // Reserve labels for cited and selected nodes first. Crowded labels appear on focus.
  const priority = n => n.id === activePath ? 2 : cited.has(n.id) ? 1 : 0;
  const ordered = [...visibleNodes].sort((a, b) => priority(b) - priority(a));
  for (const node of ordered) {
    const pos = positions.get(node.id);
    const isCited = cited.has(node.id);
    const isActive = activePath === node.id;
    const title = node.title || node.id;
    const classes = ["kg-node", isCited && "cited", isActive && "selected"].filter(Boolean);
    const g = svgEl("g", {
      class: classes.join(" "), tabindex: 0, role: "button", "aria-label": title + " 문서 열기"
    });
    const titleEl = svgEl("title");
    titleEl.textContent = title + " (" + node.id + ")";
    const center = { cx: pos.x, cy: pos.y };
    g.append(titleEl,
      svgEl("circle", { ...center, r: 13, fill: "transparent" }),
      svgEl("circle", { ...center, r: 10, class: "kg-halo" }),
      svgEl("circle", { ...center, r: isCited ? 7 : 5.5, class: "kg-dot" })
    );

    const chars = Array.from(title);
    const caption = chars.length > 13 ? chars.slice(0, 12).join("") + "…" : title;
    const half = Array.from(caption).reduce((sum, ch) => sum + (ch.codePointAt(0) > 255 ? 13 : 8), 0) / 2;
    const x = Math.max(half + 4, Math.min(width - half - 4, pos.x));
    const y = pos.y + 22;
    const crowded = labels.some(rect => Math.abs(rect.y - y) < 18 && Math.abs(rect.x - x) < rect.half + half + 4);
    const label = svgEl("text", {
      x, y, "text-anchor": "middle",
      class: ["kg-label", isCited && "cited", crowded && "kg-hover-label"].filter(Boolean).join(" ")
    });
    label.textContent = caption;
    g.append(label);
    if (!crowded) labels.push({ x, y, half });

    g.addEventListener("click", () => onSelectNode(node.id));
    g.addEventListener("keydown", (e) => {
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        onSelectNode(node.id);
      }
    });
    svg.appendChild(g);
  }

  container.appendChild(svg);
}
