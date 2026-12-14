// A projection of the ingest event stream. Only paths supplied by the run are selectable.
const C = {
  paper: "#ffffff", field: "#f7f8fa", ink: "#1b2026", steel: "#526171",
  rule: "#c8d0d9", faint: "#e3e8ed", blue: "#2b54c4", pine: "#1d6b57",
  amber: "#945814", red: "#b42318",
};
const phases = {
  pending: "수집 대기", running: "수집 중", preflight_and_plan: "원문 확인", plan_units: "단위 계획",
  unit_drafted: "초안 작성", reconcile_conflicts: "충돌 병합", review_gate: "초안 검토",
  single_writer_apply: "위키 반영", run_loop_gates: "품질 검증", repair_node: "자율 수선",
  quarantined: "문서 격리", seal_and_certify: "검증 기록", certified: "Studio 검증 완료",
  refresh_retrieval: "검색 색인 갱신", interrupted: "검토 대기", interrupt: "검토 대기",
  cancelled: "중단 · 초안 보관", failed: "수집 실패", error: "수집 실패", rejected: "검토 반려",
};
const names = {draft: "초안", applied: "반영", repair: "수선", isolated: "격리", passed: "검증"};
const leaf = path => path.split("/").pop();
const folder = path => path.slice(0, path.lastIndexOf("/") + 1);
const clamp = (n, lo, hi) => Math.max(lo, Math.min(n, hi));
const paths = items => (items || []).map(item => typeof item === "string" ? item : item?.targetPath).filter(Boolean);
const tau = 2 * Math.PI;
const settled = -1000;

// One Mulberry32 sample per path gives stable wire curvature across replay and resize.
function grain(path) {
  let seed = 2166136261;
  for (const ch of path) seed = Math.imul(seed ^ ch.codePointAt(0), 16777619);
  let n = (seed + 0x6d2b79f5) | 0;
  n = Math.imul(n ^ n >>> 15, n | 1);
  n ^= n + Math.imul(n ^ n >>> 7, n | 61);
  return ((n ^ n >>> 14) >>> 0) / 4294967296;
}

function newRun(autonomous, incremental) {
  return {
    sources: new Map(), pages: new Map(), units: new Map(), meta: [], phase: "pending",
    autonomous, incremental, repairs: 0, merges: 0, drafted: 0, serial: 0, scan: settled, repairTargets: [],
  };
}
function source(run, path) {
  if (!run.sources.has(path)) run.sources.set(path, {path, total: 0, done: 0, recent: 0, skipped: false, skipAt: settled});
  return run.sources.get(path);
}
function page(run, path, time) {
  if (!run.pages.has(path)) run.pages.set(path, {
    path, status: "draft", links: new Map(), units: new Set(), diff: "", born: time, mark: settled, merge: settled, merged: false,
  });
  return run.pages.get(path);
}
function connect(target, raw, time) {
  const old = target.links.get(raw);
  const pulses = old?.pulses.filter(t => time - t < 1.6).slice(-3) || [];
  pulses.push(time);
  target.links.set(raw, {time, first: old?.first ?? time, pulses, bend: old?.bend ?? grain(raw + "/" + target.path)});
}
function draft(run, row, time) {
  const path = row.sourcePath || row.rawPath;
  if (!path || !row.unitId || run.units.has(row.unitId)) return;
  const projected = Boolean(row.targetPath && row.status !== "omitted" && row.action !== "omit");
  run.units.set(row.unitId, {path, projected});
  const raw = source(run, path);
  raw.done++;
  raw.recent = ++run.serial;
  if (projected) {
    run.drafted++;
    const target = page(run, row.targetPath, time);
    target.units.add(row.unitId);
    connect(target, raw.path, time);
  }
}
function skip(run, list, time) {
  for (const path of list || []) {
    const raw = source(run, path);
    if (!raw.skipped) raw.skipAt = time;
    raw.skipped = true;
  }
}
function merge(run, payload, time) {
  for (const row of payload.conflicts || []) {
    if (!row.targetPath) continue;
    const target = page(run, row.targetPath, time);
    target.merged = true;
    for (const id of row.unitIds || []) target.units.add(id);
    for (const path of row.sources || []) {
      source(run, path);
      if (!target.links.has(path)) connect(target, path, settled);
    }
  }
  let count = 0;
  for (const target of run.pages.values()) {
    if (target.merged || (!payload.conflicts && target.links.size > 1)) {
      target.merged = true;
      target.merge = time;
      count++;
    }
  }
  run.merges = payload.conflictCount ?? count;
}
function mark(run, list, status, time) {
  for (const path of paths(list)) {
    const target = page(run, path, time);
    if (target.status === "isolated" && status !== "isolated") continue;
    target.status = status;
    target.mark = time;
  }
}
function isolate(run, list, time) {
  mark(run, list, "isolated", time);
  for (const row of list || []) {
    if (!row?.targetPath) continue;
    const target = run.pages.get(row.targetPath);
    // A stored quarantine rewrites the mapping as omitted and clears its target.
    for (const id of row.unitIds || []) {
      target.units.add(id);
      const unit = run.units.get(id);
      if (!unit) continue;
      if (!unit.projected) { unit.projected = true; run.drafted++; }
      if (!target.links.has(unit.path)) connect(target, unit.path, settled);
    }
  }
}
function diffs(run, rows, time) {
  for (const row of rows || []) {
    if (!row.targetPath) continue;
    page(run, row.targetPath, time).diff = "+" + row.addedLines + (row.removedLines ? "/-" + row.removedLines : "");
  }
}

function circle(ctx, x, y, r, fill, stroke) {
  ctx.beginPath();
  ctx.arc(x, y, r, 0, tau);
  if (fill) { ctx.fillStyle = fill; ctx.fill(); }
  if (stroke) { ctx.strokeStyle = stroke; ctx.stroke(); }
}
function line(ctx, x, y, x2, y2, color) {
  ctx.beginPath(); ctx.moveTo(x, y); ctx.lineTo(x2, y2);
  ctx.strokeStyle = color; ctx.stroke();
}
function box(ctx, x, y, w, h, fill, stroke, radius = 3) {
  ctx.beginPath(); ctx.roundRect(x, y, w, h, radius);
  if (fill) { ctx.fillStyle = fill; ctx.fill(); }
  if (stroke) { ctx.strokeStyle = stroke; ctx.stroke(); }
}
function font(ctx, size, weight = 500) {
  ctx.font = weight + " " + size + "px system-ui, sans-serif";
  ctx.textBaseline = "middle";
}
function label(ctx, value, x, y, color = C.ink) {
  ctx.fillStyle = color; ctx.fillText(value, x, y);
}
function fitted(ctx, value, width) {
  if (ctx.measureText(value).width <= width) return value;
  let lo = 0, hi = value.length;
  while (lo < hi) {
    const mid = Math.ceil((lo + hi) / 2);
    if (ctx.measureText(value.slice(0, mid) + "…").width <= width) lo = mid;
    else hi = mid - 1;
  }
  return value.slice(0, lo) + "…";
}
function sourceRows(run, openFolder) {
  const all = [...run.sources.values()];
  const single = raw => ({title: leaf(raw.path), path: raw.path, members: [raw]});
  if (openFolder !== null) return all.filter(raw => folder(raw.path) === openFolder).map(single);
  if (all.length <= 12) return all.map(single);
  const recent = all.filter(raw => raw.recent).sort((a, b) => b.recent - a.recent).slice(0, 2);
  const groups = new Map();
  for (const raw of all) {
    if (recent.includes(raw)) continue;
    const dir = folder(raw.path);
    if (!groups.has(dir)) groups.set(dir, {title: (leaf(dir.slice(0, -1)) || ".") + "/", dir, members: []});
    groups.get(dir).members.push(raw);
  }
  return [...recent.map(single), ...groups.values()];
}

// De Casteljau subdivision draws the precise growing prefix of the cubic.
function filament(ctx, sx, sy, tx, ty, bend, t, color) {
  const span = tx - sx, a = sx + span * (.33 + bend * .16), b = tx - span * .39;
  const u = 1 - t, ux = u * sx + t * a, vx = u * a + t * b, wx = u * b + t * tx;
  const mid = u * ux + t * vx, my = sy + t * t * (ty - sy);
  const x = u * mid + t * (u * vx + t * wx), y = sy + t * t * (3 - 2 * t) * (ty - sy);
  ctx.beginPath(); ctx.moveTo(sx, sy); ctx.bezierCurveTo(ux, sy, mid, my, x, y);
  ctx.strokeStyle = color; ctx.stroke();
}

export function createKnowledgeLoom(container, { mode = "full", onSelectPath = () => {} } = {}) {
  const mini = mode === "mini";
  const doc = container.ownerDocument || document;
  const win = doc.defaultView || window;
  const make = (tag, cls) => {
    const element = doc.createElement(tag);
    element.className = cls;
    return element;
  };
  const hud = make("div", "loom-hud");
  const phase = make("span", "loom-phase"), counts = make("span", "loom-counts"), modeTag = make("span", "loom-mode");
  phase.setAttribute("role", "status");
  hud.append(phase, counts, modeTag);
  const canvas = make("canvas", "loom-canvas");
  canvas.tabIndex = 0;
  canvas.height = mini ? 195 : 360;
  const navigationLabel = "수집 관계도 · 방향키로 문서를 선택하고 Enter로 열기";
  canvas.setAttribute("aria-label", navigationLabel);
  container.classList.add(mini ? "loom-mini" : "loom-full");
  container.append(hud, canvas);
  const ctx = canvas.getContext("2d");
  const back = doc.createElement("canvas");
  const media = win.matchMedia("(prefers-reduced-motion: reduce)");
  const step = 1 / 60;
  let run, scene, width, height, ratio, clock = 0, remainder = 0, last = null, until = 0;
  let frame = null, disposed = false, dirty = true, backgroundDirty = true;
  let leftPage = 0, rightPage = 0, openFolder = null, hoverKey = null, hoverAmount = 0;

  function updateHud() {
    const pages = [...run.pages.values()];
    const stage = phases[run.phase] || phases.running;
    const passed = pages.filter(p => p.status === "passed").length;
    const skipped = [...run.sources.values()].filter(s => s.skipped).length;
    const values = [
      ["원문", run.sources.size], ["스킵", skipped],
      ["작성", run.drafted], ["병합", run.merges], ["수선", run.repairs],
      ["격리", pages.filter(p => p.status === "isolated").length],
      ["검증", passed],
    ];
    counts.textContent = values.map(([k, n]) => k + " " + n).join(" · ");
    counts.hidden = mini;
    const summary = run.phase === "certified" || run.phase === "refresh_retrieval"
      ? (passed ? "문서 " + passed + "개" : "스킵 " + skipped)
      : run.drafted ? "작성 " + run.drafted : "원문 " + run.sources.size;
    phase.textContent = mini ? stage + " · " + summary : stage;
    modeTag.textContent = run.autonomous ? "무인 자율" : "표준";
    modeTag.title = run.incremental ? "증분 수집" : "전체 수집";
  }
  function schedule() {
    if (!disposed && frame === null && ctx) frame = win.requestAnimationFrame(tick);
  }
  function changed(duration = 0) {
    dirty = true;
    until = Math.max(until, clock + duration);
    schedule();
  }
  function reset({sourcePaths = [], autonomous = false, incremental = false} = {}) {
    if (disposed) return;
    run = newRun(autonomous, incremental);
    scene = null;
    for (const path of sourcePaths) source(run, path);
    leftPage = rightPage = 0;
    openFolder = hoverKey = null;
    canvas.classList.remove("is-hovering");
    canvas.setAttribute("aria-label", navigationLabel);
    hoverAmount = until = clock = remainder = 0;
    last = null;
    updateHud(); changed();
  }
  function ingestEvent(eventType, payload = {}) {
    if (disposed) return;
    const node = eventType === "node_start" || eventType === "node_end" ? payload.node : eventType;
    if (node === "gate_result") {
      const errors = payload.gate?.errors || [];
      run.repairTargets = [...run.pages.keys()].filter(path =>
        errors.some(error => error.endsWith(": " + path) || error.includes(": " + path + " ")));
      return;
    }
    if (!Object.hasOwn(phases, node)) return;
    run.phase = node;
    const time = media.matches ? settled : clock;
    let duration = 0;
    skip(run, payload.skippedSources, time);
    if (payload.skippedSources?.length) duration = .5;
    if (node === "preflight_and_plan") {
      for (const path of payload.sourcePaths || []) source(run, path);
    } else if (node === "plan_units") {
      for (const [path, count] of Object.entries(payload.unitCountsBySource || {})) source(run, path).total = count;
    } else if (node === "unit_drafted") {
      draft(run, payload, time); duration = 1.6;
    } else if (node === "reconcile_conflicts" && eventType !== "node_start") {
      merge(run, payload, time); duration = 1.25;
    } else if (node === "single_writer_apply") {
      mark(run, payload.writtenTargets, "applied", time); diffs(run, payload.diffSummary, time);
    } else if (node === "repair_node") {
      run.repairs = Math.max(run.repairs, payload.attempt || 1);
      mark(run, payload.repairedTargets || payload.targets || payload.targetPaths || run.repairTargets, "repair", time);
      duration = 1.4;
    } else if (node === "quarantined") {
      isolate(run, payload.targets || payload.quarantinedTargets, time); duration = .65;
    } else if (node === "certified") {
      mark(run, payload.writtenTargets, "passed", time);
      isolate(run, payload.quarantinedTargets, time);
      diffs(run, payload.diffSummary, time);
      run.meta = paths(payload.metaUpdates);
      duration = 1.35;
    } else if (node === "refresh_retrieval") {
      if (eventType !== "node_end" || run.scan === settled) run.scan = time;
      duration = 1.2;
    }
    updateHud(); changed(duration);
  }
  function hydrateRun(runRecord = {}) {
    if (disposed) return;
    const record = runRecord.state || runRecord;
    reset({sourcePaths: record.source_paths, autonomous: record.autonomous, incremental: record.incremental});
    for (const row of record.planned_units || []) source(run, row.sourcePath).total++;
    for (const row of record.unit_mappings || []) draft(run, row, settled);
    skip(run, record.skipped_sources, settled);
    merge(run, record, settled);
    run.phase = record.status || "pending";
    mark(run, record.written_targets, run.phase === "certified" ? "passed" : "applied", settled);
    isolate(run, record.quarantined_targets, settled);
    diffs(run, record.diff_summary, settled);
    run.repairs = record.repair_attempts || 0;
    run.meta = paths(record.meta_updates);
    updateHud(); changed();
  }

  function layout() {
    const pad = width < 400 ? 12 : 18;
    const rawW = Math.min(186, width * .29);
    const top = mini ? 32 : 43, bottom = height - (mini ? 26 : 31);
    const capacity = Math.max(1, Math.floor((bottom - top) / (mini ? 25 : 26)));
    const hubInFooter = width < 560;
    const pageX = width * (hubInFooter ? .54 : .55);
    const hubX = width - Math.min(112, width * .16);
    const members = new Map(), tiles = [], targets = [], hubs = [], links = [], controls = [];
    const allRows = sourceRows(run, openFolder);
    const ordered = [...run.pages.values()].sort((a, b) => Number(a.status === "isolated") - Number(b.status === "isolated"));
    const pageCap = Math.max(1, capacity - 1);
    const spread = (idx, count, start, end, gap) => (start + end) / 2 + (idx - (count - 1) / 2) * Math.min(gap, (end - start) / Math.max(count, 1));
    leftPage = Math.min(leftPage, Math.max(0, Math.ceil(allRows.length / capacity) - 1));
    rightPage = Math.min(rightPage, Math.max(0, Math.ceil(ordered.length / pageCap) - 1));
    const left = allRows.slice(leftPage * capacity, (leftPage + 1) * capacity);
    const right = ordered.slice(rightPage * pageCap, (rightPage + 1) * pageCap);
    const cardH = Math.min(mini ? 33 : 42, (bottom - top) / Math.max(1, left.length) - 4);
    font(ctx, mini ? 11 : 12, 600);
    for (const [i, row] of left.entries()) {
      const y = spread(i, left.length, top, bottom, cardH + 10);
      const count = row.members.length;
      const skipped = row.members.filter(raw => raw.skipped).length;
      const done = row.members.reduce((n, raw) => n + raw.done, 0);
      const total = row.members.reduce((n, raw) => n + Math.max(raw.total, raw.done), 0);
      const badge = [row.dir !== undefined ? count : "", skipped === count ? "SKIP" : ""].filter(Boolean).join(" ");
      const tile = {
        key: row.path || "dir:" + row.dir, path: row.path, dir: row.dir,
        x: pad, y, w: rawW, h: cardH, title: fitted(ctx, row.title, rawW - 18 - (badge ? ctx.measureText(badge).width + 4 : 0)),
        badge, skipped: skipped === count, done, total, skipAt: row.members[0].skipAt,
        tip: [row.path || row.dir || row.title, [row.dir !== undefined ? count + "개 원문" : "원문", skipped ? "스킵 " + skipped : "", total ? "단위 " + done + "/" + total : ""].filter(Boolean).join(" · ")],
      };
      tiles.push(tile);
      for (const raw of row.members) members.set(raw.path, tile);
    }
    const bad = right.filter(p => p.status === "isolated").length;
    const good = right.length - bad;
    const split = bad ? bottom - Math.max(36, (bottom - top - 15) * bad / Math.max(2, right.length)) : bottom;
    for (const [i, p] of right.entries()) {
      const isolated = p.status === "isolated";
      const y = isolated ? spread(i - good, bad, split + 12, bottom + 2, 35)
        : spread(i, good, top, bad ? split - 14 : bottom, mini ? 39 : 58);
      const x = pageX + (mini ? 0 : i % 2 * Math.min(14, width * .018)) + (isolated ? 8 : 0);
      const w = Math.max(48, (hubInFooter || isolated || !run.meta.length ? width - pad : hubX - 9) - x);
      const target = {
        key: p.path, path: p.path, p, x, y, w, h: Math.min(mini ? 24 : 30, (bottom - top) / Math.max(1, right.length)),
        title: fitted(ctx, leaf(p.path), w - 18),
        tip: [p.path, [names[p.status], p.links.size + "개 원문", "단위 " + p.units.size, p.diff].filter(Boolean).join(" · ")],
      };
      targets.push(target);
      const grouped = new Map();
      for (const [raw, link] of p.links) {
        const tile = members.get(raw);
        if (tile && (!grouped.has(tile) || grouped.get(tile).time < link.time)) grouped.set(tile, link);
      }
      for (const [tile, link] of grouped) links.push({tile, target, ...link});
    }
    const meta = run.meta.filter(path => leaf(path) === "index.md" || path.includes("/ingest_reports/"));
    for (const [i, path] of meta.entries()) {
      const title = leaf(path) === "index.md" ? "index.md" : "감사 리포트";
      const x = hubInFooter ? width - pad - (meta.length - i) * (mini ? 60 : 68) + 3 : hubX;
      const y = hubInFooter ? height - 13 : (top + bottom) / 2 + (i - (meta.length - 1) / 2) * 38;
      hubs.push({key: path, path, x, y, w: hubInFooter ? (mini ? 59 : 66) : width - pad - x, h: 19, title, tip: [path, title]});
    }
    function pager(side, current, count, cap, x) {
      const pages = Math.ceil(count / cap);
      if (pages > 1) controls.push({
        key: side, x, y: top / 2, w: 44, h: 23, title: (current + 1) + "/" + pages + " ›",
        action: () => { if (side === "left") leftPage = (current + 1) % pages; else rightPage = (current + 1) % pages; },
        tip: ["다음 " + (side === "left" ? "원문" : "위키") + " 페이지"],
      });
    }
    pager("left", leftPage, allRows.length, capacity, pad + rawW - 43);
    pager("right", rightPage, ordered.length, pageCap, width - pad - 43);
    if (openFolder !== null) controls.push({
      key: "back", x: pad, y: height - 13, w: 67, h: 20, title: "‹ 폴더 목록",
      action: () => { openFolder = null; leftPage = 0; }, tip: ["폴더 목록으로"],
    });
    return {pad, top, bottom, split, pageX, rawW, hubInFooter, tiles, targets, hubs, links, controls, bad,
      hits: [...tiles, ...targets, ...hubs, ...controls]};
  }

  function backdrop() {
    back.width = canvas.width; back.height = canvas.height;
    const g = back.getContext("2d");
    g.setTransform(ratio, 0, 0, ratio, 0, 0);
    g.fillStyle = C.field; g.fillRect(0, 0, width, height);
    g.fillStyle = C.paper; g.fillRect(0, 0, width, scene.top - 3);
    g.fillRect(scene.pad + scene.rawW + 10, scene.top - 2, scene.pageX - scene.pad - scene.rawW - 30, height - scene.top);
    g.fillStyle = "#d9dfe5";
    for (let y = scene.top + 8; y < height - 10; y += 16) {
      for (let x = scene.pad + 1; x < width - 8; x += 16) g.fillRect(x, y, 1, 1);
    }
    line(g, scene.pad, scene.top - 3.5, width - scene.pad, scene.top - 3.5, C.rule);
    for (const x of [5.5, width - 5.5]) {
      for (const y of [5.5, height - 5.5]) {
        line(g, x, y, x + (x < width / 2 ? 7 : -7), y, C.steel);
        line(g, x, y, x, y + (y < height / 2 ? 7 : -7), C.steel);
      }
    }
    font(g, mini ? 11 : 12, 650);
    box(g, scene.pad, scene.top / 2 - 4, 8, 8, null, C.steel, 1);
    label(g, "raw/", scene.pad + 15, scene.top / 2, C.steel);
    circle(g, scene.pageX, scene.top / 2, 4, null, C.steel);
    label(g, "wiki/", scene.pageX + 10, scene.top / 2, C.steel);
    if (width >= 680 && !mini) {
      font(g, 11); label(g, "단위 연결", (scene.pad + scene.rawW + scene.pageX) / 2 - 18, scene.top / 2, C.steel);
    }
  }
  function drawTile(tile, lit) {
    const {x, y, w, h} = tile;
    const dim = tile.skipped ? clamp((clock - tile.skipAt) * 3, 0, 1) : 0;
    ctx.globalAlpha = 1 - .17 * dim;
    if (tile.dir !== undefined) box(ctx, x + 3, y - h / 2 - 2, w - 5, h, C.field, C.rule);
    ctx.setLineDash(tile.skipped ? [3, 3] : []);
    box(ctx, x, y - h / 2, w, h, lit ? "#edf2ff" : C.paper, lit ? C.blue : tile.skipped ? C.steel : C.rule);
    ctx.setLineDash([]);
    line(ctx, x, y - h / 2 + 5, x, y - h / 2 + 1, lit ? C.blue : C.ink);
    line(ctx, x, y - h / 2 + 1, x + 8, y - h / 2 + 1, lit ? C.blue : C.ink);
    font(ctx, mini ? 11 : 12, 600);
    const baseline = y - (tile.total ? 3 : 0);
    label(ctx, tile.title, x + 8, baseline);
    if (tile.badge) {
      font(ctx, 10, 650); ctx.textAlign = "right";
      label(ctx, tile.badge, x + w - 7, baseline, C.steel); ctx.textAlign = "left";
    }
    if (tile.total) {
      const bar = w - 16, n = Math.min(tile.total, Math.floor(bar / 4)), pitch = bar / n;
      for (let i = 0; i < n; i++) {
        const bx = x + 8 + i * pitch, by = y + h / 2 - 5, bw = Math.max(1, pitch - 1);
        ctx.fillStyle = C.faint; ctx.fillRect(bx, by, bw, 2);
        ctx.fillStyle = C.blue; ctx.fillRect(bx, by, bw * clamp(tile.done / tile.total * n - i, 0, 1), 2);
      }
    }
    circle(ctx, x + w, y, 2.6, C.paper, lit ? C.blue : C.steel);
    ctx.globalAlpha = 1;
  }
  function drawPage(node, lit, scanX) {
    const {p, x, y} = node, isolated = p.status === "isolated";
    const color = isolated ? C.red : p.status === "passed" ? C.pine : p.status === "repair" ? C.amber : lit ? C.blue : C.ink;
    const age = clock - p.mark, birth = clamp((clock - p.born) * 3, 0, 1);
    const r = (mini ? 6.5 : 8) * (.68 + .32 * birth);
    if (birth < 1 || (age < 1.35 && (p.status === "repair" || p.status === "passed"))) {
      const wave = birth < 1 ? birth : clamp((age - .25 * y / height) / 1.1, 0, 1);
      ctx.globalAlpha = (1 - wave) * .7;
      circle(ctx, x, y, r + 3 + wave * 14, null, color); ctx.globalAlpha = 1;
    }
    if (lit || (p.status === "passed" && Math.abs(scanX - x) < 24)) {
      ctx.globalAlpha = lit ? .3 + .5 * hoverAmount : .7;
      circle(ctx, x, y, r + 3.5, null, lit ? C.blue : C.pine); ctx.globalAlpha = 1;
    }
    ctx.lineWidth = p.status === "draft" ? 1 : 1.6;
    ctx.setLineDash(p.status === "draft" || isolated ? [3, 2] : []);
    circle(ctx, x, y, r, C.paper, color); ctx.setLineDash([]);
    if (p.status === "passed") {
      ctx.beginPath(); ctx.moveTo(x - 3.6, y); ctx.lineTo(x - 1, y + 2.6); ctx.lineTo(x + 4, y - 3.5);
      ctx.strokeStyle = color; ctx.stroke();
    } else if (isolated) {
      line(ctx, x - 3, y + 4, x + 2, y - 4, color);
    } else {
      circle(ctx, x, y, 2.5, color);
      for (const a of [-.6, 1.52, 3.34]) line(ctx, x, y, x + Math.cos(a) * r, y + Math.sin(a) * r, color);
    }
    ctx.lineWidth = 1;
    font(ctx, mini ? 11 : 12, 600);
    label(ctx, node.title, x + r + 5, y - (p.diff ? 5 : 0), color);
    if (p.diff) {
      font(ctx, 10, 620);
      const bw = ctx.measureText(p.diff).width + 7;
      box(ctx, x + r + 5, y + 3, bw, 12, "#e5eee9", null, 2);
      label(ctx, p.diff, x + r + 8, y + 9, C.pine);
    }
  }

  function drawWires(hover, partners) {
    for (const {tile, target, first, time, pulses, bend} of scene.links) {
      const selected = hover === tile || hover === target;
      if (selected) { partners.add(tile); partners.add(target); }
      const p = target.p, isolated = p.status === "isolated";
      const sx = tile.x + tile.w, sy = tile.y;
      const tx = p.merged ? target.x - 23 : target.x - 7, ty = target.y;
      const age = clock - time, progress = clamp((clock - first) / .52, 0, 1);
      const color = isolated ? C.red : selected || age < 1.6 ? C.blue : C.steel;
      ctx.globalAlpha = selected ? .8 + hoverAmount * .2 : isolated || age < 1.6 ? .8 : hover ? .24 : .48;
      ctx.lineWidth = selected ? 1.6 : 1;
      if (isolated) ctx.setLineDash([4, 4]);
      filament(ctx, sx, sy, tx, ty, bend, progress, color);
      ctx.setLineDash([]); ctx.lineWidth = 1;
      for (const pulse of pulses) {
        const elapsed = clock - pulse;
        if (isolated || elapsed >= 1.6) continue;
        const t = elapsed < .52 ? elapsed / .52 : (elapsed - .52) / 1.08, u = 1 - t;
        const span = tx - sx;
        const x = u ** 3 * sx + 3 * u * u * t * (sx + span * (.33 + bend * .16))
          + 3 * u * t * t * (tx - span * .39) + t ** 3 * tx;
        const y = sy + t * t * (3 - 2 * t) * (ty - sy);
        ctx.globalAlpha = .16; circle(ctx, x, y, 5, C.blue);
        ctx.globalAlpha = 1; circle(ctx, x, y, 2.2, C.blue);
      }
      ctx.globalAlpha = 1;
    }
    for (const target of scene.targets) {
      const {p, x, y} = target;
      if (p.merged) {
        const age = clock - p.merge;
        line(ctx, x - 23, y, x, y, age < 1.25 ? C.amber : C.steel);
        circle(ctx, x - 23, y, 2.5, C.paper, C.steel);
        if (age < 1.25) {
          ctx.globalAlpha = 1 - age / 1.25; circle(ctx, x - 23, y, 4 + age * 10, null, C.amber); ctx.globalAlpha = 1;
        }
      }
      if (p.status !== "passed") continue;
      for (const hub of scene.hubs) {
        const linked = hover === target || hover === hub;
        if (linked) { partners.add(target); partners.add(hub); }
        ctx.globalAlpha = linked ? .65 : .23;
        // Route above the page label, then descend on the meta rail.
        const portY = y - 12, railX = scene.hubInFooter ? width - 8 : hub.x - 7;
        ctx.beginPath(); ctx.moveTo(x, y - 6); ctx.lineTo(x + 5, portY); ctx.lineTo(railX, portY);
        ctx.lineTo(railX, hub.y); ctx.lineTo(hub.x, hub.y); ctx.strokeStyle = C.pine; ctx.stroke();
        ctx.globalAlpha = 1;
      }
    }
  }
  function tooltip(hit) {
    font(ctx, 12);
    const max = Math.max(32, width - 32), lines = [];
    for (const text of hit.tip) {
      let current = "";
      for (const ch of text) {
        if (current && ctx.measureText(current + ch).width > max - 18) { lines.push(current); current = ""; }
        current += ch;
      }
      lines.push(current);
    }
    const w = Math.min(max, Math.max(...lines.map(s => ctx.measureText(s).width)) + 18);
    const h = lines.length * 15 + 10;
    const x = clamp(hit.x + 10, 7, width - w - 7);
    const y = hit.y - h - 13 > 5 ? hit.y - h - 13 : Math.min(height - h - 5, hit.y + 15);
    box(ctx, x, y, w, h, C.ink, null);
    lines.forEach((s, i) => label(ctx, s, x + 9, y + 13 + i * 15, C.paper));
  }
  function render() {
    if (dirty) {
      scene = layout(); dirty = false;
      if (!scene.hits.some(hit => hit.key === hoverKey)) {
        hoverKey = null; canvas.classList.remove("is-hovering");
      }
    }
    if (backgroundDirty) { backdrop(); backgroundDirty = false; }
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.drawImage(back, 0, 0, width, height);
    const hover = hoverKey && scene.hits.find(item => item.key === hoverKey);
    const partners = new Set();
    if (scene.bad) {
      const x = scene.pageX - 22, y = scene.split - 7;
      ctx.fillStyle = "#fcf1ef"; ctx.fillRect(x, y, width - scene.pad - x, scene.bottom + 8 - y);
      ctx.setLineDash([3, 3]); line(ctx, x, y, width - scene.pad, y, C.red); ctx.setLineDash([]);
      font(ctx, 10, 650); label(ctx, "격리", x + 4, y + 8, C.red);
    }
    drawWires(hover, partners);
    const scan = (clock - run.scan) / 1.2, scanX = scan <= 1 ? scan * (width + 32) - 12 : -100;
    if (scan >= 0 && scan < 1) {
      const beam = ctx.createLinearGradient(scanX - 26, 0, scanX, 0);
      beam.addColorStop(0, "rgba(29,107,87,0)"); beam.addColorStop(1, "rgba(29,107,87,.13)");
      ctx.fillStyle = beam; ctx.fillRect(scanX - 26, scene.top, 26, height - scene.top - 8);
      line(ctx, scanX, scene.top, scanX, height - 8, C.pine);
    }
    for (const tile of scene.tiles) drawTile(tile, hover === tile || partners.has(tile));
    for (const target of scene.targets) drawPage(target, hover === target || partners.has(target), scanX);
    for (const hub of scene.hubs) {
      const color = hover === hub || partners.has(hub) ? C.blue : C.pine;
      box(ctx, hub.x, hub.y - 8, hub.w, 16, C.paper, C.rule, 2);
      line(ctx, hub.x, hub.y - 5, hub.x, hub.y + 5, color);
      font(ctx, mini ? 10 : 11, 620);
      label(ctx, hub.title, hub.x + 5, hub.y, color);
    }
    for (const control of scene.controls) {
      font(ctx, 11, 600);
      label(ctx, control.title, control.x, control.y, hover === control ? C.blue : C.steel);
    }
    if (!scene.tiles.length) {
      font(ctx, mini ? 11 : 12); label(ctx, "원문 선택 대기", scene.pad, height / 2, C.steel);
    }
    if (!scene.targets.length) {
      font(ctx, mini ? 11 : 12); label(ctx, run.phase === "certified" ? "새 문서 없음" : "초안 대기", scene.pageX, height / 2, C.steel);
    }
    if (hover) tooltip(hover);
  }
  function tick(timestamp) {
    frame = null;
    if (disposed) return;
    if (!media.matches) {
      remainder += last === null ? step : clamp((timestamp - last) / 1000, 0, .1);
      while (remainder >= step) {
        clock += step; remainder -= step;
        hoverAmount += ((hoverKey ? 1 : 0) - hoverAmount) * (1 - Math.exp(-16 * step));
      }
    }
    render();
    if (!media.matches && clock < until) { last = timestamp; schedule(); }
    else last = null;
  }
  function resize() {
    if (disposed) return;
    const rect = canvas.getBoundingClientRect();
    const w = Math.max(1, Math.round(rect.width || container.clientWidth || 320));
    const h = Math.max(1, Math.round(rect.height || (mini ? 195 : 360)));
    const dpr = Math.min(3, win.devicePixelRatio || 1);
    if (width === w && height === h && ratio === dpr) return;
    width = w; height = h; ratio = dpr;
    canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
    backgroundDirty = true; changed();
  }
  function atPointer(e) {
    if (!scene) return null;
    const rect = canvas.getBoundingClientRect();
    const x = (e.clientX - rect.left) * width / rect.width;
    const y = (e.clientY - rect.top) * height / rect.height;
    return scene.hits.find(hit => {
      const left = hit.p ? hit.x - 11 : hit.x - 2;
      return Math.abs(y - hit.y) <= hit.h / 2 + 2 && x >= left && x <= hit.x + hit.w + 2;
    });
  }
  function focus(hit) {
    const key = hit?.key ?? null;
    if (key === hoverKey) return;
    hoverKey = key;
    canvas.classList.toggle("is-hovering", Boolean(hit));
    canvas.setAttribute("aria-label", hit ? hit.tip.join(" · ") + " · Enter로 열기" : navigationLabel);
    until = Math.max(until, clock + .25); schedule();
  }
  function activate(hit) {
    if (!hit) return;
    if (hit.path) { onSelectPath(hit.path); return; }
    if (hit.action) hit.action();
    else { openFolder = hit.dir; leftPage = 0; }
    focus(null); changed();
  }
  function keyboard(event) {
    if (!scene?.hits.length) return;
    const i = scene.hits.findIndex(hit => hit.key === hoverKey);
    if (event.key === "Enter" || event.key === " ") activate(scene.hits[i]);
    else if (event.key === "Escape") focus(null);
    else if (["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"].includes(event.key)) {
      const dir = ["ArrowRight", "ArrowDown"].includes(event.key) ? 1 : -1;
      focus(scene.hits[(i < 0 ? (dir > 0 ? 0 : scene.hits.length - 1) : i + dir + scene.hits.length) % scene.hits.length]);
    } else return;
    event.preventDefault();
  }
  function motionChange() {
    if (media.matches) {
      // Settle any in-flight transition immediately, including a partially grown wire.
      clock = Math.max(clock, until) + 2;
      hoverAmount = hoverKey ? 1 : 0; last = null;
    }
    schedule();
  }
  const listeners = [
    [canvas, "pointermove", e => focus(atPointer(e))], [canvas, "pointerleave", () => focus(null)],
    [canvas, "click", e => activate(atPointer(e))], [canvas, "keydown", keyboard], [canvas, "blur", () => focus(null)],
    [media, "change", motionChange], [win, "resize", resize],
  ];
  for (const [target, type, handler] of listeners) target.addEventListener(type, handler);
  const observer = new win.ResizeObserver(resize);
  observer.observe(canvas);
  reset(); resize();
  function destroy() {
    if (disposed) return;
    disposed = true;
    if (frame !== null) win.cancelAnimationFrame(frame);
    observer.disconnect();
    for (const [target, type, handler] of listeners) target.removeEventListener(type, handler);
    canvas.remove(); hud.remove();
    container.classList.remove(mini ? "loom-mini" : "loom-full");
    back.width = back.height = 1;
    run = scene = null;
  }
  return {reset, ingestEvent, hydrateRun, destroy};
}
