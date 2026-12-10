// Citation paths and document evidence for the Studio knowledge graph.
const SVG_NS = "http://www.w3.org/2000/svg";
const layoutCache = new Map();
const views = new WeakMap();

function compare(a, b) {
  return a < b ? -1 : a > b ? 1 : 0;
}

function edgeKey(a, b) {
  return a < b ? `${a}\u0000${b}` : `${b}\u0000${a}`;
}

export function computeCitationFocus(nodes = [], edges = [], citedPaths = []) {
  const adjacency = new Map(nodes.map(node => [node.id, []]));
  const cited = new Set(citedPaths.filter(id => adjacency.has(id)));
  const focusNodes = new Set(cited);
  const focusEdges = new Set();
  for (const { source, target } of edges) {
    if (!adjacency.has(source) || !adjacency.has(target)) continue;
    adjacency.get(source).push(target);
    adjacency.get(target).push(source);
  }
  const ids = [...cited].sort(compare);
  if (ids.length === 1) {
    for (const neighbor of adjacency.get(ids[0])) {
      focusNodes.add(neighbor);
      focusEdges.add(edgeKey(ids[0], neighbor));
    }
  } else if (ids.length > 1) {
    for (const neighbors of adjacency.values()) neighbors.sort(compare);
    for (let i = 0; i < ids.length - 1; i++) {
      const queue = [ids[i]];
      const parent = new Map([[ids[i], null]]);
      for (let head = 0; head < queue.length; head++) {
        for (const neighbor of adjacency.get(queue[head])) {
          if (parent.has(neighbor)) continue;
          parent.set(neighbor, queue[head]);
          queue.push(neighbor);
        }
      }
      for (const goal of ids.slice(i + 1)) {
        if (!parent.has(goal)) continue;
        for (let id = goal; id !== ids[i]; id = parent.get(id)) {
          focusNodes.add(id);
          focusEdges.add(edgeKey(id, parent.get(id)));
        }
      }
    }
  }
  return { cited, focusNodes, focusEdges };
}

function mulberry32(seed) {
  return () => {
    seed = (seed + 0x6d2b79f5) | 0;
    let n = Math.imul(seed ^ (seed >>> 15), 1 | seed);
    n ^= n + Math.imul(n ^ (n >>> 7), 61 | n);
    return ((n ^ (n >>> 14)) >>> 0) / 4294967296;
  };
}

function layout(nodes, edges, width, height) {
  const ids = nodes.map(node => node.id).sort(compare);
  const index = new Map(ids.map((id, i) => [id, i]));
  const pairs = edges.map(({ source, target }) => {
    const a = index.get(source), b = index.get(target);
    return a < b ? [a, b] : [b, a];
  }).sort(([a, b], [c, d]) => a - c || b - d);
  const key = JSON.stringify([ids, pairs, width, height]);
  if (layoutCache.has(key)) return layoutCache.get(key);

  let seed = 2166136261;
  for (let i = 0; i < key.length; i++) seed = Math.imul(seed ^ key.charCodeAt(i), 16777619);
  const random = mulberry32(seed);
  const points = ids.map(() => ({
    x: (random() - 0.5) * width, y: (random() - 0.5) * height, dx: 0, dy: 0,
  }));
  const spacing = Math.sqrt(width * height / ids.length);
  for (let step = 0; step < 75; step++) {
    for (const p of points) {
      p.dx = -p.x * 0.28;
      p.dy = -p.y * 0.28;
    }
    for (let i = 0; i < points.length; i++) {
      const p = points[i];
      for (let j = 0; j < i; j++) {
        const q = points[j], dx = p.x - q.x, dy = p.y - q.y;
        const push = spacing * spacing / Math.max(0.01, dx * dx + dy * dy);
        p.dx += dx * push;
        p.dy += dy * push;
        q.dx -= dx * push;
        q.dy -= dy * push;
      }
    }
    for (const [a, b] of pairs) {
      const p = points[a], q = points[b], dx = p.x - q.x, dy = p.y - q.y;
      const pull = Math.hypot(dx, dy) / spacing;
      p.dx -= dx * pull;
      p.dy -= dy * pull;
      q.dx += dx * pull;
      q.dy += dy * pull;
    }
    const temperature = Math.min(width, height) * 0.1 * (1 - step / 75);
    for (const p of points) {
      const factor = Math.min(1, temperature / Math.max(0.01, Math.hypot(p.dx, p.dy)));
      p.x += p.dx * factor;
      p.y += p.dy * factor;
    }
  }

  const xs = points.map(p => p.x), ys = points.map(p => p.y);
  const left = Math.min(...xs), right = Math.max(...xs);
  const top = Math.min(...ys), bottom = Math.max(...ys);
  const fit = Math.min(Math.max(1, width - 52) / Math.max(1, right - left),
    Math.max(1, height - 92) / Math.max(1, bottom - top));
  const positions = new Map(ids.map((id, i) => [id, {
    x: width / 2 + (points[i].x - (left + right) / 2) * fit,
    y: height / 2 + 6 + (points[i].y - (top + bottom) / 2) * fit,
  }]));
  if (layoutCache.size >= 16) layoutCache.delete(layoutCache.keys().next().value);
  layoutCache.set(key, positions);
  return positions;
}

function svgEl(tag, attrs = {}) {
  const el = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, String(value));
  return el;
}

function attachCamera(svg, viewport, camera, width, height, signal) {
  // Keep controls in screen space even in hosts that do not position the container.
  const left = Math.max(0, width - 111);
  const overlay = svgEl("foreignObject", { x: left + 3, y: 6, width: 104, height: 34 });
  const backing = svgEl("rect", { x: left, y: 4, width: 107, height: 28, rx: 4,
    fill: "var(--paper, white)", stroke: "var(--wire, #c8d0d9)", "pointer-events": "none" });
  const controls = document.createElement("div");
  controls.className = "kg-zoom-controls";
  controls.setAttribute("role", "group");
  controls.setAttribute("aria-label", "그래프 배율");
  function button(label, caption, action) {
    const el = document.createElement("button");
    el.type = "button";
    el.textContent = caption;
    el.setAttribute("aria-label", label);
    el.addEventListener("click", action, { signal });
    controls.appendChild(el);
    return el;
  }
  const center = { x: width / 2, y: height / 2 };
  const minus = button("그래프 축소", "−", () => zoom(camera.scale / 1.2, center));
  const reset = button("원래 배율과 위치로 복원", "100%", () => {
    Object.assign(camera, { scale: 1, x: 0, y: 0 });
    update();
  });
  const plus = button("그래프 확대", "+", () => zoom(camera.scale * 1.2, center));
  overlay.appendChild(controls);
  svg.append(backing, overlay);

  function update() {
    viewport.setAttribute("transform", `translate(${camera.x} ${camera.y}) scale(${camera.scale})`);
    reset.textContent = Math.round(camera.scale * 100) + "%";
    minus.disabled = camera.scale <= 0.55;
    plus.disabled = camera.scale >= 2.6;
  }
  function zoom(value, point) {
    const next = Math.min(2.6, Math.max(0.55, value));
    const ratio = next / camera.scale;
    camera.x = point.x + (camera.x - point.x) * ratio;
    camera.y = point.y + (camera.y - point.y) * ratio;
    camera.scale = next;
    update();
  }
  function localPoint(event) {
    return new DOMPoint(event.clientX, event.clientY).matrixTransform(svg.getScreenCTM().inverse());
  }
  svg.addEventListener("wheel", event => {
    event.preventDefault();
    const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? height : 1;
    zoom(camera.scale * Math.exp(-event.deltaY * unit * 0.002), localPoint(event));
  }, { passive: false, signal });

  let drag = null;
  // Prevent native touch scrolling only when the drag starts on the canvas.
  svg.addEventListener("touchstart", event => {
    if (!event.target.closest("button, .kg-node, foreignObject")) event.preventDefault();
  }, { passive: false, signal });
  svg.addEventListener("pointerdown", event => {
    if (drag || event.button !== 0 || event.target.closest("button, .kg-node, foreignObject")) return;
    svg.setPointerCapture(event.pointerId);
    drag = { id: event.pointerId, point: localPoint(event) };
    event.preventDefault();
  }, { signal });
  svg.addEventListener("pointermove", event => {
    if (drag?.id !== event.pointerId) return;
    const point = localPoint(event);
    camera.x += point.x - drag.point.x;
    camera.y += point.y - drag.point.y;
    drag.point = point;
    update();
  }, { signal });
  function endDrag() {
    if (drag && svg.hasPointerCapture(drag.id)) svg.releasePointerCapture(drag.id);
    drag = null;
  }
  for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) {
    svg.addEventListener(type, event => { if (drag?.id === event.pointerId) endDrag(); }, { signal });
  }
  signal.addEventListener("abort", endDrag, { once: true });
  update();
}

export function renderKnowledgeGraph(
  container,
  { nodes = [], edges = [], citedPaths = [], readPaths = [], focusOnly = true, activePath = null, onSelectNode = () => {} } = {}
) {
  const previous = views.get(container);
  const focused = document.activeElement;
  const restoreId = container.contains(focused) ? focused.getAttribute("data-node-id") : null;
  previous?.controller.abort();
  views.delete(container);
  container.replaceChildren();
  if (!nodes.length) {
    const empty = document.createElement("div");
    empty.className = "doc-meta";
    empty.textContent = "표시할 지식 그래프 노드가 없습니다.";
    container.appendChild(empty);
    return;
  }

  const { cited, focusNodes, focusEdges } = computeCitationFocus(nodes, edges, citedPaths);
  const read = new Set(readPaths);
  const degree = new Map(nodes.map(n => [n.id, 0]));
  for (const { source, target } of edges) {
    if (!degree.has(source) || !degree.has(target)) continue;
    degree.set(source, degree.get(source) + 1);
    degree.set(target, degree.get(target) + 1);
  }
  const priority = id => cited.has(id) ? 3 : read.has(id) ? 2 : focusNodes.has(id) ? 1 : 0;
  const ranked = [...nodes].sort((a, b) =>
    priority(b.id) - priority(a.id) || degree.get(b.id) - degree.get(a.id) || compare(a.id, b.id));
  const visible = focusOnly && focusNodes.size ? ranked.filter(n => focusNodes.has(n.id)) : ranked.slice(0, 80);
  const visibleIds = new Set(visible.map(n => n.id));
  const links = edges.filter(e => visibleIds.has(e.source) && visibleIds.has(e.target));
  const width = container.clientWidth || 330;
  const height = Math.min(430, Math.max(270, width));
  const positions = layout(visible, links, width, height);
  const camera = previous?.positions === positions ? previous.camera : { scale: 1, x: 0, y: 0 };
  const controller = new AbortController();
  const signal = controller.signal;
  views.set(container, { positions, camera, controller });

  const svg = svgEl("svg", { class: "kg-svg", viewBox: `0 0 ${width} ${height}`, role: "group", "aria-label": "지식 그래프" });
  const viewport = svgEl("g", { class: "kg-viewport" });
  const wires = svgEl("g", { class: "kg-edges", "pointer-events": "none" });
  const circles = svgEl("g", { class: "kg-nodes" });
  const labels = svgEl("g", { class: "kg-labels", "pointer-events": "none", "aria-hidden": "true" });
  viewport.append(wires, circles, labels);
  svg.appendChild(viewport);

  for (const edge of links) {
    const a = positions.get(edge.source), b = positions.get(edge.target);
    const path = focusEdges.has(edgeKey(edge.source, edge.target));
    const wire = svgEl("g", { class: path ? "kg-edge kg-edge-focus" : "kg-edge" });
    wire.appendChild(svgEl("line", {
      stroke: path ? "var(--ink, #242a30)" : "var(--wire, #c8d0d9)",
      x1: a.x, y1: a.y, x2: b.x, y2: b.y, "vector-effect": "non-scaling-stroke",
    }));
    wires.appendChild(wire);
  }

  const occupied = [];
  let restoreNode;
  // Reserve caption space for active and cited documents first.
  const order = [...visible].sort((a, b) => Number(b.id === activePath) - Number(a.id === activePath));
  for (const node of order) {
    const { x, y } = positions.get(node.id);
    const isCited = cited.has(node.id), isRead = !isCited && read.has(node.id), active = node.id === activePath;
    const title = node.title || node.id;
    const radius = (isCited ? 6 : isRead ? 5 : 3) + Math.min(2, Math.log2(1 + degree.get(node.id)) / 2);
    const classes = ["kg-node", isCited && "kg-node-cited", isRead && "kg-node-read", active && "selected"];
    const g = svgEl("g", {
      class: classes.filter(Boolean).join(" "), tabindex: 0, role: "button", "data-node-id": node.id,
      "aria-label": title + (isCited ? ", 인용한 문서 열기" : isRead ? ", 읽은 문서 열기" : ", 문서 열기"),
    });
    if (node.id === restoreId) restoreNode = g;
    const tooltip = svgEl("title");
    tooltip.textContent = title + " (" + node.id + ")";
    const center = { cx: x, cy: y };
    g.append(tooltip, svgEl("circle", { ...center, r: 13, fill: "transparent" }),
      svgEl("circle", { ...center, r: radius + 4, class: "kg-halo" }),
      svgEl("circle", { ...center, r: radius, class: "kg-dot" }));
    if (isRead) g.appendChild(svgEl("circle", { ...center, r: radius - 1.7, fill: "var(--paper, white)" }));
    circles.appendChild(g);

    const chars = Array.from(title);
    const caption = chars.length > 13 ? chars.slice(0, 12).join("") + "…" : title;
    const half = Array.from(caption).reduce((sum, ch) => sum + (ch.codePointAt(0) > 255 ? 13 : 8), 0) / 2;
    const labelX = Math.max(half + 4, Math.min(width - half - 4, x));
    const slots = [y + radius + 16, y - radius - 6];
    const freeY = slots.find(value => !occupied.some(rect =>
      Math.abs(rect.y - value) < 17 && Math.abs(rect.x - labelX) < rect.half + half + 3));
    const show = freeY !== undefined || active || isRead || isCited;
    const labelY = freeY ?? slots[0];
    if (show) occupied.push({ x: labelX, y: labelY, half });
    const label = svgEl("text", {
      x: labelX, y: labelY, "text-anchor": "middle", class: "kg-label",
      visibility: show ? "visible" : "hidden",
    });
    label.textContent = caption;
    labels.prepend(label);
    if (!show) {
      for (const type of ["pointerenter", "pointerleave", "focus", "blur"]) {
        g.addEventListener(type, () => {
          label.setAttribute("visibility", g.matches(":hover, :focus") ? "visible" : "hidden");
        }, { signal });
      }
    }
    g.addEventListener("click", () => onSelectNode(node.id), { signal });
    g.addEventListener("keydown", event => {
      if (event.key !== "Enter" && event.key !== " ") return;
      event.preventDefault();
      onSelectNode(node.id);
    }, { signal });
  }

  attachCamera(svg, viewport, camera, width, height, signal);
  container.appendChild(svg);
  restoreNode?.focus({ preventScroll: true });
}
