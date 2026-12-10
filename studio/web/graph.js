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
  while (container.firstChild) {
    container.removeChild(container.firstChild);
  }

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

  const width = 330;
  const height = 320;
  const cx = width / 2;
  const cy = height / 2;
  const radius = Math.min(width, height) * 0.36;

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
    role: "img",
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

  // Nodes
  for (const node of visibleNodes) {
    const pos = positions.get(node.id);
    if (!pos) continue;
    const g = svgEl("g", { class: "kg-node", tabindex: "0" });
    const isCited = cited.has(node.id);
    const isActive = activePath === node.id;

    const circle = svgEl("circle", {
      cx: pos.x.toFixed(1),
      cy: pos.y.toFixed(1),
      r: isCited ? "8" : "5.5",
      class: `kg-dot${isCited ? " cited" : ""}${isActive ? " active" : ""}`,
    });
    const titleEl = svgEl("title");
    titleEl.textContent = `${node.title} (${node.id})`;
    g.appendChild(titleEl);
    g.appendChild(circle);

    if (visibleNodes.length <= 24 || isCited || isActive) {
      const label = svgEl("text", {
        x: pos.x.toFixed(1),
        y: (pos.y + (isCited ? 18 : 14)).toFixed(1),
        "text-anchor": "middle",
        class: isCited ? "kg-label cited" : "kg-label",
      });
      const shortTitle = node.title.length > 14 ? `${node.title.slice(0, 13)}…` : node.title;
      label.textContent = shortTitle;
      g.appendChild(label);
    }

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
