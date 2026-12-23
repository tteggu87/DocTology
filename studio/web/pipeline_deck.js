// The deck projects run receipts. Only a certified run can certify a written target.
const stages = {
  preflight_and_plan: "사전 점검", plan_units: "유닛 분할", reconcile_conflicts: "충돌 병합",
  review_gate: "검토 게이트", apply_and_gate: "위키 반영·검증", refresh_retrieval: "인덱스 갱신",
};
const applySteps = ["single_writer_apply", "run_loop_gates", "repair_node", "seal_and_certify"];
const columns = {
  queued: "대기 · 스킵", drafting: "병렬 초안 생성 중", review: "병합 · 검토 대기", final: "Studio 검증 완료 · 격리",
};
const labels = {
  idle: "대기", running: "진행 중", done: "완료", waiting: "검토 대기", skipped: "스킵",
  queued: "대기", drafting: "초안 생성 중", review: "검토 대기", certified: "Studio 검증 완료",
  cancelled: "중단", omitted: "생략", quarantined: "격리", failed: "실패", rejected: "거절", stopped: "중단", unknown: "상태 확인 필요",
};
const stageKey = node => applySteps.includes(node) ? "apply_and_gate" : node;
const fileName = path => path.split("/").pop().replace(/\.extracted\.md$/i, "");
const seconds = ms => (ms / 1000).toFixed(1) + "s";
const section = card => (card.headingPath === "(root)" ? "" : card.headingPath) || card.title || "";
const workerKey = n => "worker-" + n;
const laneCount = n => Math.min(6, Math.max(2, Math.floor(Number(n)) || 6));
const workerName = key => stages[key] || "워커 " + key.slice(7);
const columnOf = status => {
  if (["queued", "skipped", "omitted"].includes(status)) return "queued";
  if (status === "drafting" || status === "review") return status;
  return "final";
};

function freshRun(paths, parallelism) {
  const run = {
    id: "", status: "idle", parallelism: laneCount(parallelism), cards: new Map(), sources: new Set(),
    nodes: Object.fromEntries(Object.keys(stages).map(key => [key, { status: "idle", data: {} }])),
    current: "preflight_and_plan", unitCount: 0, recent: new Map(), sequence: 0,
  };
  for (const path of paths) addSource(run, path);
  run.nodes.preflight_and_plan.data.sourcePaths = [...run.sources];
  return run;
}

function addSource(run, path) {
  if (!path || run.sources.has(path)) return;
  run.sources.add(path);
  run.cards.set("source:" + path, { id: "source:" + path, sourcePath: path, status: "queued" });
}

function upsertUnit(run, row, status) {
  if (!row.unitId) return;
  const id = row.unitId;
  const previous = run.cards.get(id);
  const sourcePath = row.sourcePath || row.rawPath || previous?.sourcePath;
  if (!sourcePath) return;
  run.sources.add(sourcePath);
  run.cards.delete("source:" + sourcePath);
  const card = previous || { id, unitId: id, sourcePath, status: "queued" };
  for (const key of ["title", "headingPath", "workerSlot", "durationMs", "error", "reason"]) {
    if (row[key] != null) card[key] = row[key];
  }
  if (row.targetPath) card.targetPath = row.targetPath;
  if (status) card.status = status;
  run.cards.set(id, card);
  return card;
}

function markSkipped(run, paths) {
  for (const path of paths || []) {
    addSource(run, path);
    const card = run.cards.get("source:" + path);
    if (card) card.status = "skipped";
  }
}

function markQuarantine(run, targets) {
  for (const target of targets || []) {
    const path = target.targetPath || target;
    const ids = new Set(target.unitIds || []);
    for (const card of run.cards.values()) {
      if (ids.has(card.id) || path === card.targetPath) {
        Object.assign(card, { targetPath: path, status: "quarantined", error: target.errors?.join(" · ") });
      }
    }
  }
}

function finishCards(run, status, written) {
  const targets = new Set(written || []);
  for (const card of run.cards.values()) {
    if (["quarantined", "failed", "skipped", "omitted"].includes(card.status)) continue;
    if (status === "certified" && targets.has(card.targetPath)) card.status = "certified";
    else if (status === "rejected") card.status = "rejected";
    else if (status === "failed" || (status === "cancelled" && !card.arrived)) card.status = "stopped";
  }
}

function refreshStatus(outcome) {
  return ({ refreshed: "done", skipped: "skipped", error: "failed" })[outcome?.status] || "idle";
}

function applyRecord(run, record) {
  const { nodes } = run;
  run.id = record.run_id || run.id;
  run.status = record.status || run.status;
  if (record.parallelism) run.parallelism = laneCount(record.parallelism);
  for (const path of record.source_paths || []) addSource(run, path);
  markSkipped(run, record.skipped_sources);
  for (const row of record.planned_units || []) upsertUnit(run, row);
  for (const row of record.unit_mappings || []) {
    const card = upsertUnit(run, row, row.status === "omitted" ? "omitted" : "review");
    if (card) card.arrived = true;
  }
  markQuarantine(run, record.quarantined_targets);
  finishCards(run, run.status, record.written_targets);
  run.unitCount = Math.max(run.unitCount, record.planned_units?.length || 0);
  run.current = stageKey(record.current_node) || run.current;
  const inputs = nodes.preflight_and_plan;
  inputs.data.sourceCount ??= record.source_paths?.length ?? run.sources.size;
  if (!inputs.data.sourcePaths.length) inputs.data.sourcePaths = record.source_paths || [...run.sources];
  if (record.skipped_sources) inputs.data.skippedSources = record.skipped_sources;
  nodes.plan_units.data.unitCount = run.unitCount;
  if (record.conflicts) {
    Object.assign(nodes.reconcile_conflicts.data, { conflicts: record.conflicts, conflictCount: record.conflicts.length });
  }
  if (record.draft_manifest) {
    const merged = Object.keys(record.draft_manifest);
    Object.assign(nodes.reconcile_conflicts.data, { mergedTargets: merged, targetCount: merged.length });
  }
  if (record.review_decision) nodes.review_gate.data.decision = record.review_decision;
  if (Object.hasOwn(record, "interrupt")) nodes.review_gate.data.interrupt = record.interrupt;
  for (const [src, dst] of [["repair_attempts", "repairAttempts"], ["gate_errors", "gateErrors"],
    ["written_targets", "writtenTargets"], ["quarantined_targets", "quarantinedTargets"]]) {
    if (record[src] != null) nodes.apply_and_gate.data[dst] = record[src];
  }
  if (record.retrieval_refresh) nodes.refresh_retrieval.data.retrievalRefresh = record.retrieval_refresh;
  const order = Object.keys(stages);
  const index = order.indexOf(run.current);
  for (const key of order.slice(0, Math.max(index, 0))) {
    if (["idle", "running"].includes(nodes[key].status)) nodes[key].status = "done";
  }
  if (run.unitCount) inputs.status = nodes.plan_units.status = "done";
  if (run.status === "certified") {
    inputs.status = "done";
    if (run.sources.size && [...run.cards.values()].every(c => c.status === "skipped")) {
      for (const key of order.slice(1)) nodes[key].status = "skipped";
    } else {
      for (const key of ["plan_units", "reconcile_conflicts", "apply_and_gate"]) nodes[key].status = "done";
      nodes.review_gate.status = nodes.review_gate.data.decision === "approve" ? "done" : "skipped";
    }
  } else if (run.status === "interrupted") nodes.review_gate.status = "waiting";
  else if (run.status === "rejected") nodes.review_gate.status = "rejected";
  else if (run.status === "cancelled") {
    // The persisted cursor points at preflight for a restart. No stage is still running.
    for (const node of Object.values(nodes)) if (node.status === "running") node.status = "stopped";
    if (!run.unitCount) inputs.status = "stopped";
  } else if (run.status === "failed" && nodes[run.current]) nodes[run.current].status = "failed";
  const refresh = nodes.refresh_retrieval.data.retrievalRefresh;
  if (refresh?.status) nodes.refresh_retrieval.status = refreshStatus(refresh);
}

function reduceEvent(run, type, event) {
  run.id ||= event.runId || "";
  if (event.parallelism) run.parallelism = laneCount(event.parallelism);
  const key = stageKey(event.node);
  const node = run.nodes[key];
  if (node && (type === "node_start" || type === "node_end")) {
    run.current = key;
    run.status = "running";
    const { units, runId, node: name, ...data } = event;
    // Inner apply steps have their own durations. Keep the outer stage's timing intact.
    if (name !== key) delete data.durationMs;
    Object.assign(node.data, data);
    node.status = type === "node_start" || name !== key ? "running" : "done";
    if (event.status === "failed") node.status = "failed";
    if (event.retrievalRefresh) node.status = refreshStatus(event.retrievalRefresh);
    if (key === "review_gate") delete node.data.interrupt;
    if (key === "review_gate" && type === "node_end" && (!event.decision || event.decision === "pass")) node.status = "skipped";
    if (name === "repair_node") node.data.repairAttempts = event.attempt;
    if (event.unitCount != null) run.unitCount = event.unitCount;
    for (const unit of units || []) upsertUnit(run, unit);
    markSkipped(run, event.skippedSources);
    markQuarantine(run, event.quarantinedTargets);
    if (key === "apply_and_gate" && event.status === "certified") finishCards(run, "certified", event.writtenTargets);
  } else if (["unit_started", "unit_drafted", "unit_failed"].includes(type)) {
    const status = type === "unit_started" ? "drafting" : type === "unit_failed" ? "failed"
      : event.action === "omit" ? "omitted" : "review";
    const card = upsertUnit(run, event, status);
    if (!card) return;
    if (card.workerSlot) run.recent.set(card.workerSlot, card.id);
    if (type === "unit_started") card.startedAt ??= Date.now();
    else {
      card.arrived = type === "unit_drafted";
      if (type === "unit_drafted") card.arrival = ++run.sequence;
      delete card.startedAt;
    }
  } else if (type === "interrupted" || type === "interrupt") {
    run.status = "interrupted";
    run.nodes.review_gate.status = "waiting";
    run.nodes.review_gate.data.interrupt = event.interrupt;
  } else if (type === "quarantined") {
    const targets = event.quarantinedTargets || event.targets || [];
    run.nodes.apply_and_gate.data.quarantinedTargets = targets;
    markQuarantine(run, targets);
  } else if (type === "gate_result") {
    run.nodes.apply_and_gate.data.gateErrors = event.gate?.errors || [];
  } else if (type === "certified" || type === "rejected") {
    markQuarantine(run, event.quarantinedTargets);
    finishCards(run, type, event.writtenTargets);
    if (type === "rejected") run.nodes.review_gate.status = "rejected";
  } else if (type === "error" || type === "connection_lost") {
    if (type === "connection_lost" && run.status === "failed") return;
    run.status = type === "error" ? "failed" : "unknown";
    const current = run.nodes[run.current] || run.nodes.reconcile_conflicts;
    current.status = run.status;
    current.data.errors = event.errors || [event.error];
    if (type === "error") finishCards(run, "failed");
  }
}

function html(tag, cls, value) {
  const el = document.createElement(tag);
  if (cls) el.className = cls;
  if (value != null) el.textContent = value;
  return el;
}
function svg(tag, attrs) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, String(v));
  return el;
}
function setText(el, value) {
  if (el.textContent !== value) el.textContent = value;
}
function action(cls, label, handle) {
  const button = html("button", cls, label);
  button.type = "button";
  button.addEventListener("click", handle);
  return button;
}

function matchesStage(key, card) {
  if (!key || key === "preflight_and_plan") return true;
  if (key.startsWith("worker-")) return key === workerKey(card.workerSlot);
  if (key === "plan_units") return Boolean(card.unitId);
  if (key === "refresh_retrieval") return card.status === "certified";
  if (key === "apply_and_gate") return Boolean(card.targetPath);
  return Boolean(card.arrived && card.targetPath);
}

function stageDetail(key, run, arrived) {
  const { data, status } = run.nodes[key];
  switch (key) {
    case "preflight_and_plan": return "원문 " + (data.sourceCount ?? run.sources.size);
    case "plan_units": return run.unitCount + " 유닛";
    case "reconcile_conflicts": return arrived + "/" + run.unitCount + " 합류";
    case "review_gate": return status === "waiting" ? "검토 열기 ↗" : status === "skipped" ? "자동 통과" : labels[status];
    case "apply_and_gate": return data.writtenTargets ? "반영 " + data.writtenTargets.length + "건" : labels[status];
    case "refresh_retrieval": return ({ refreshed: "FTS 갱신 완료", error: "갱신 오류", skipped: "갱신 스킵" })[data.retrievalRefresh?.status] || labels[status];
  }
}

// Use real HTML text inside fixed SVG node bounds so filenames ellipsize at their actual font width.
function buildDiagram(canvas, count, select, openReview) {
  const pitch = 50, height = Math.max(240, count * pitch + 50), mid = Math.round(height / 2) + 10;
  const nodes = new Map(), edges = [], group = svg("g", {});
  canvas.setAttribute("viewBox", "0 0 700 " + height);
  canvas.replaceChildren(group);
  const edgeLayer = svg("g", { "aria-hidden": "true" });
  group.append(edgeLayer);
  function caption(x, y, value) {
    const el = svg("text", { x, y, class: "dag-caption" });
    el.textContent = value;
    group.append(el);
    return el;
  }
  caption(13, 22, "원문 준비");
  const workerCaption = caption(245, 22, "병렬 초안 · " + count + "개 워커");
  caption(455, 22, "합류 및 반영");
  function node(key, x, y, w, lane = 0) {
    const h = 42;
    const g = svg("g", { class: "dag-node", transform: "translate(" + x + " " + (y - h/2) + ")",
      role: "button", tabindex: "0", "data-node": key });
    g.addEventListener("click", () => select(key));
    g.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(key); }
    });
    const title = svg("title", {});
    const box = svg("rect", { class: "dag-shell", width: w, height: h, rx: 6 });
    const area = svg("foreignObject", { x: 8, y: 2, width: w - 16, height: h - 4 });
    const body = html("div", "dag-body"), head = html("div", "dag-node-head");
    const dot = html("i", "dag-dot");
    head.append(dot, html("strong", lane ? "dag-worker-id" : "", lane ? "W" + lane : stages[key]));
    const stats = html("span", "dag-count");
    if (lane) head.append(stats);
    const detail = html("div", "dag-detail");
    if (key === "review_gate") detail.addEventListener("click", event => {
      if (g.getAttribute("data-status") === "waiting") {
        event.stopPropagation();
        select(key);
        openReview?.();
      }
    });
    body.append(head, detail); area.append(body);
    g.append(title, box, area);
    const port = (px, py) => g.append(svg("circle", { cx: px, cy: py, r: 2.6, class: "dag-port" }));
    if (!["apply_and_gate", "refresh_retrieval"].includes(key)) port(0, h/2);
    if (!["review_gate", "apply_and_gate", "refresh_retrieval"].includes(key)) port(w, h/2);
    if (["apply_and_gate", "refresh_retrieval"].includes(key)) port(w/2, 0);
    if (["review_gate", "apply_and_gate"].includes(key)) port(w/2, h);
    group.append(g);
    nodes.set(key, { g, detail, stats, title, lane });
  }
  function edge(from, to, d) {
    const line = svg("path", { class: "dag-edge", d, "data-from": from, "data-to": to });
    edgeLayer.append(line); edges.push({ from, to, line });
  }
  function pipe(from, to, x1, y1, x2, y2) {
    const bend = (x1 + x2) / 2;
    edge(from, to, "M" + x1 + " " + y1 + " C" + bend + " " + y1 + " " + bend + " " + y2 + " " + x2 + " " + y2);
  }
  node("preflight_and_plan", 13, mid, 90);
  node("plan_units", 124, mid, 83);
  pipe("preflight_and_plan", "plan_units", 103, mid, 124, mid);
  for (let n = 1; n <= count; n++) {
    const key = workerKey(n), y = mid + (n - (count+1)/2) * pitch;
    node(key, 245, y, 173, n);
    pipe("plan_units", key, 207, mid, 245, y);
    pipe(key, "reconcile_conflicts", 418, y, 455, mid);
  }
  node("reconcile_conflicts", 455, mid, 95);
  node("review_gate", 577, mid-65, 110);
  node("apply_and_gate", 577, mid, 110);
  node("refresh_retrieval", 577, mid+65, 110);
  pipe("reconcile_conflicts", "review_gate", 550, mid, 577, mid-65);
  edge("review_gate", "apply_and_gate", "M632 " + (mid-44) + " v23");
  edge("apply_and_gate", "refresh_retrieval", "M632 " + (mid+21) + " v23");
  const skipArc = svg("path", { d: "M45 " + (mid+21) + " v20 q0 9 9 9 h16", class: "dag-bypass" });
  group.append(skipArc);
  const skip = caption(74, mid+54, "");
  const mergeInfo = caption(455, mid+40, "");
  const applyInfo = caption(577, mid+107, "");
  const repairLoop = svg("path", {
    d: "M687 " + (mid+8) + " h3 q5 0 5 -5 v-6 q0 -5 -5 -5 h-3 m3 -2 -3 2 3 2",
    class: "dag-repair-loop",
  });
  group.append(repairLoop);
  return { nodes, edges, skipArc, skip, mergeInfo, applyInfo, repairLoop, workerCaption };
}

const fieldLabels = {
  sourceCount: "원문", sourcePaths: "입력 원문", activeSourceCount: "처리 원문", skippedSources: "증분 스킵",
  unitCount: "계획 유닛", unitCountsBySource: "원문별 유닛", parallelism: "병렬 워커",
  targetCount: "대상 수", conflictCount: "충돌 수", conflicts: "충돌", mergedTargets: "병합 대상",
  decision: "검토 결정", interrupt: "검토 요청", writtenTargets: "반영 대상", repairAttempts: "복구 시도",
  quarantinedTargets: "격리 대상", gateErrors: "게이트 오류", errors: "오류", retrievalRefresh: "검색 인덱스",
  durationMs: "소요 시간", repairedTargets: "복구 대상",
  autonomous: "무인 자율", incremental: "증분 스킵 설정", requireReview: "반영 전 검토",
};
function displayValue(value) {
  if (typeof value === "boolean") return value ? "사용" : "해제";
  if (Array.isArray(value)) return value.map(displayValue).join("\n");
  if (value && typeof value === "object") {
    return Object.entries(value).map(([key, val]) => key + " · " + displayValue(val)).join("\n");
  }
  return String(value ?? "");
}

function createBoardCard(card, onSelectPath) {
  const path = card.status === "certified" && card.targetPath ? card.targetPath : card.sourcePath;
  const name = fileName(card.sourcePath);
  const button = action("kanban-card", "", () => onSelectPath?.(path));
  button.dataset.card = card.id;
  button.dataset.status = card.status;
  button.title = [card.sourcePath, section(card), card.targetPath, card.error || card.reason].filter(Boolean).join("\n");
  const head = html("span", "kanban-card-head");
  head.append(html("span", "file-format", name.includes(".") ? name.split(".").pop().toUpperCase() : "FILE"),
    html("strong", "card-filename", name));
  button.append(head);
  if (section(card)) button.append(html("span", "card-section", section(card)));
  if (card.targetPath) button.append(html("span", "card-target", "→ " + card.targetPath));
  const foot = html("span", "kanban-card-foot");
  foot.append(html("span", "card-status", labels[card.status]));
  if (card.workerSlot) foot.append(html("span", "slot-badge", "W" + card.workerSlot));
  if (card.conflict) foot.append(html("span", "conflict-badge", "충돌 병합"));
  if (card.durationMs != null) foot.append(html("span", "card-duration", seconds(card.durationMs)));
  button.append(foot);
  return button;
}

export function createPipelineDeck(hostElement, { onSelectPath, onOpenReview } = {}) {
  let run = freshRun([], 6), selected = "", diagram, drawnCount, frame = 0, timer;
  const history = new Map(), boardColumns = new Map();
  const viewport = html("div", "dag-viewport");
  viewport.tabIndex = 0;
  viewport.setAttribute("role", "region");
  viewport.setAttribute("aria-label", "위키 추가 진행 그래프");
  const canvas = svg("svg", { class: "dag-canvas", role: "group", "aria-label": "단계와 병렬 워커" });
  viewport.append(canvas);
  const inspector = html("section", "node-inspector-bar"), inspectorTitle = html("h4"),
    telemetry = html("dl", "deck-telemetry");
  inspector.setAttribute("aria-label", "노드 상세");
  const review = action("deck-review", "검토 열기 ↗", () => onOpenReview?.());
  const inspectorHead = html("div", "inspector-heading");
  inspectorHead.append(inspectorTitle, review);
  inspector.append(inspectorHead, telemetry);
  const boardHead = html("div", "deck-board-heading"), boardTitle = html("h3", "", "문서 칸반");
  const filter = action("deck-filter", "", () => {
    const old = selected;
    selected = "";
    render();
    diagram.nodes.get(old)?.g.focus();
  });
  filter.setAttribute("aria-label", "필터 해제");
  boardHead.append(boardTitle, filter);
  const board = html("div", "kanban-board");
  for (const [key, label] of Object.entries(columns)) {
    const col = html("section", "kanban-col"), head = html("header"), list = html("div", "kanban-list"),
      count = html("span", "kanban-count"), empty = html("span", "kanban-empty", "문서 없음"),
      more = html("span", "kanban-more");
    col.dataset.column = key;
    head.append(html("h4", "", label), count);
    list.append(empty, more);
    col.append(head, list); board.append(col);
    boardColumns.set(key, { count, list, empty, more, items: new Map() });
  }
  hostElement.replaceChildren(viewport, inspector, boardHead, board);

  function select(key) {
    selected = key;
    render();
  }
  function setIdlePreview({ selectedSources = [], parallelism = 6 } = {}) {
    run = freshRun(Array.from(selectedSources, s => typeof s === "string" ? s : s.path), parallelism);
    selected = "";
    render();
  }
  function beginRun({ sourcePaths = [], parallelism = 6, autonomous, incremental, requireReview } = {}) {
    run = freshRun(sourcePaths, parallelism);
    Object.assign(run.nodes.preflight_and_plan.data, { autonomous, incremental, requireReview, parallelism: run.parallelism });
    run.status = run.nodes.preflight_and_plan.status = "running";
    selected = "";
    render();
  }
  function applyFinalState(record) {
    record = record?.state || record;
    if (!record) return;
    if (record.run_id && record.run_id !== run.id && (run.id || run.status !== "running")) {
      run = history.get(record.run_id) || freshRun([], record.parallelism);
      selected = "";
    }
    applyRecord(run, record);
    if (run.id) {
      history.delete(run.id);
      history.set(run.id, run);
      if (history.size > 6) history.delete(history.keys().next().value);
    }
    render();
  }
  function handleEvent(type, payload = {}) {
    if (type === "done") return applyFinalState(payload.run || payload);
    if (run.id && payload.runId && run.id !== payload.runId) return;
    reduceEvent(run, type, payload);
    if (typeof requestAnimationFrame === "undefined") render();
    else if (!frame) frame = requestAnimationFrame(() => { frame = 0; render(); });
  }

  function projection() {
    const cards = [...run.cards.values()];
    const conflicts = new Set((run.nodes.reconcile_conflicts.data.conflicts || []).map(c => c.targetPath));
    const lanes = Array.from({length: run.parallelism}, (_, i) => ({ slot: i+1, status: "idle", processed: 0, units: [] }));
    const buckets = { queued: [], drafting: [], review: [], final: [] };
    let arrived = 0;
    for (const c of cards) {
      c.conflict = conflicts.has(c.targetPath);
      if (c.arrived) arrived++;
      const lane = lanes[c.workerSlot - 1];
      if (lane) {
        lane.units.push(c.id);
        if (c.arrived || c.status === "failed") lane.processed++;
        if (!lane.last || run.recent.get(c.workerSlot) === c.id) lane.last = c;
        if (c.arrival) lane.arrival = Math.max(lane.arrival || 0, c.arrival);
      }
      if (matchesStage(selected, c)) buckets[columnOf(c.status)].push(c);
    }
    for (const lane of lanes) {
      const c = lane.last;
      if (c) lane.status = c.status === "drafting" ? (run.status === "unknown" ? "unknown" : "running")
        : c.status === "failed" ? "failed" : c.status === "stopped" ? "stopped" : "done";
    }
    const priority = { failed: 0, quarantined: 1, stopped: 2, rejected: 2, certified: 3 };
    buckets.final.sort((a, b) => priority[a.status] - priority[b.status]);
    return { cards, lanes, buckets, arrived };
  }
  function getSnapshot() {
    const { lanes, buckets, arrived } = projection();
    return structuredClone({ runId: run.id, status: run.status, parallelism: run.parallelism, selected,
      stages: run.nodes, lanes: lanes.map(({ slot, status, processed, units }) => ({ slot, status, processed, units })),
      convergence: { arrived, total: run.unitCount }, columns: Object.fromEntries(Object.entries(buckets)
        .map(([k, cards]) => [k, cards.map(({ startedAt, arrival, ...card }) => card)])) });
  }
  function drawDiagram({ lanes, arrived }) {
    if (drawnCount !== run.parallelism) {
      diagram = buildDiagram(canvas, run.parallelism, select, onOpenReview);
      drawnCount = run.parallelism;
      if (selected && !diagram.nodes.has(selected)) selected = "";
    }
    const unknownSlots = run.unitCount > 0 && ["certified", "interrupted", "failed", "rejected", "cancelled"].includes(run.status)
      && lanes.every(lane => !lane.units.length);
    setText(diagram.workerCaption, unknownSlots ? "병렬 초안 · 배정 기록 없음" : "병렬 초안 · " + run.parallelism + "개 워커");
    for (const [key, el] of diagram.nodes) {
      const lane = lanes[el.lane - 1], status = lane?.status || run.nodes[key].status;
      el.g.setAttribute("data-status", status);
      el.g.setAttribute("aria-pressed", String(key === selected));
      const c = lane?.last;
      const detail = lane ? (c ? [fileName(c.sourcePath), section(c)].filter(Boolean).join(" · ") : unknownSlots ? "배정 기록 없음" : "작업 대기")
        : stageDetail(key, run, arrived);
      setText(el.detail, detail);
      if (lane) {
        const ms = status === "running" ? Date.now() - c.startedAt : c?.durationMs;
        setText(el.stats, unknownSlots ? "–" : [lane.processed + "건", ms == null ? "" : seconds(ms)].filter(Boolean).join(" · "));
      }
      const title = [workerName(key), labels[status], detail, el.stats.textContent].filter(Boolean).join(" · ");
      setText(el.title, title);
      el.g.setAttribute("aria-label", title);
    }
    for (const edge of diagram.edges) {
      const to = diagram.nodes.get(edge.to).g.getAttribute("data-status");
      const lane = lanes[diagram.nodes.get(edge.from).lane - 1];
      const cls = lane?.processed && lane.status !== "failed" ? " dag-edge-joined" : to === "running" ? " dag-edge-active"
        : to === "skipped" ? " dag-edge-skipped" : "";
      edge.line.setAttribute("class", "dag-edge" + cls);
      if (edge.arrival !== lane?.arrival) {
        edge.arrival = lane?.arrival;
        edge.alternate = !edge.alternate;
        edge.line.setAttribute("data-arrival", edge.arrival ? (edge.alternate ? "a" : "b") : "");
      }
    }
    const skipped = run.nodes.preflight_and_plan.data.skippedSources?.length || 0;
    diagram.skipArc.setAttribute("visibility", skipped ? "visible" : "hidden");
    setText(diagram.skip, skipped ? "증분 스킵 " + skipped + "건" : "");
    const merge = run.nodes.reconcile_conflicts.data, apply = run.nodes.apply_and_gate.data;
    diagram.repairLoop.setAttribute("visibility", apply.repairAttempts ? "visible" : "hidden");
    setText(diagram.mergeInfo, merge.targetCount == null ? "" : "대상 " + merge.targetCount + " · 충돌 " + (merge.conflictCount || 0));
    setText(diagram.applyInfo, [apply.repairAttempts ? "↻ 복구 " + apply.repairAttempts : "",
      apply.quarantinedTargets?.length ? "격리 " + apply.quarantinedTargets.length : ""].filter(Boolean).join(" · "));
    // Only the running lane clocks tick between frames. Keep focus and scroll positions intact.
    const ticking = lanes.filter(lane => lane.status === "running" && lane.last?.startedAt != null);
    clearInterval(timer);
    if (ticking.length) timer = setInterval(() => {
      for (const lane of ticking) {
        setText(diagram.nodes.get(workerKey(lane.slot)).stats,
          lane.processed + "건 · " + seconds(Date.now() - lane.last.startedAt));
      }
    }, 250);
  }

  function drawInspector({ lanes }) {
    inspector.hidden = filter.hidden = !selected;
    if (!selected) return;
    setText(filter, "필터: " + workerName(selected) + " ×");
    const lane = lanes[diagram.nodes.get(selected).lane - 1], node = run.nodes[selected];
    setText(inspectorTitle, workerName(selected) + " · " + labels[lane?.status || node.status]);
    review.hidden = selected !== "review_gate" || node?.status !== "waiting";
    const fields = [];
    if (lane) {
      fields.push(["처리", lane.processed + "건"]);
      for (const id of lane.units) {
        const c = run.cards.get(id);
        fields.push([fileName(c.sourcePath), [section(c), labels[c.status], c.targetPath, c.error,
          c.durationMs == null ? "" : seconds(c.durationMs)].filter(Boolean).join(" · ")]);
      }
    } else {
      for (const [key, label] of Object.entries(fieldLabels)) {
        const value = node.data[key];
        if (value != null && (!Array.isArray(value) || value.length)) {
          fields.push([label, key === "durationMs" ? seconds(value) : displayValue(value)]);
        }
      }
      if (!fields.length) fields.push(["상태", stageDetail(selected, run, 0)]);
    }
    telemetry.replaceChildren(...fields.flatMap(([label, value]) => [html("dt", "", label), html("dd", "", value)]));
  }
  function drawColumn(col, cards) {
    setText(col.count, String(cards.length));
    col.empty.hidden = Boolean(cards.length);
    col.more.hidden = cards.length <= 60;
    if (!col.more.hidden) setText(col.more, "+" + (cards.length - 60) + "개 더 있음");
    const visible = cards.slice(0, 60), keep = new Set(visible.map(c => c.id));
    for (const [id, entry] of col.items) {
      if (!keep.has(id)) { entry.el.remove(); col.items.delete(id); }
    }
    let next = col.more;
    for (let i = visible.length - 1; i >= 0; i--) {
      const card = visible[i], old = col.items.get(card.id), signature = JSON.stringify(card);
      let button = old?.el;
      if (signature !== old?.signature) {
        const focused = button && button === document.activeElement;
        button?.remove();
        button = createBoardCard(card, onSelectPath);
        col.items.set(card.id, { el: button, signature });
        col.list.insertBefore(button, next);
        if (focused) button.focus({ preventScroll: true });
      } else if (button.nextSibling !== next) col.list.insertBefore(button, next);
      next = button;
    }
  }
  function render() {
    const view = projection();
    drawDiagram(view);
    drawInspector(view);
    for (const [key, col] of boardColumns) drawColumn(col, view.buckets[key]);
  }
  render();
  return { setIdlePreview, beginRun, handleEvent, applyFinalState, getSnapshot };
}

const trackerStages = {
  scan_and_batch: "스캔·분류",
  verify_and_store: "검증·저장",
  embed_and_cluster: "임베딩·군집",
  tie_break_links: "경계 판정",
  project_radar: "레이더 투영",
};
const trackerColumns = {
  queued: "대기 · 빈 스킵",
  extracting: "배치 추출 중",
  verifying: "검증 · 클러스터링",
  done: "완료 · 실패",
};
const trackerLabels = {
  idle: "대기", running: "진행 중", done: "완료", skipped: "빈 스킵",
  queued: "대기", extracting: "배치 추출 중", verifying: "검증·군집",
  failed: "실패", cancelled: "취소",
};
const trackerFieldLabels = {
  sourceCount: "발견 보고서", activeSourceCount: "대상 보고서", emptySkipped: "0-LLM 빈 스킵",
  batchCount: "마이크로 배치", parallelism: "병렬 워커",
  completed: "추출 완료", quarantinedCount: "격리 항목", failedCount: "실패",
  totalTitles: "고유 과제명", cachedVectors: "벡터 캐시 히트", embeddedVectors: "신규 임베딩",
  pairCount: "경계 후보 쌍", linkedPairs: "병합 확정 쌍",
  itemCount: "투영 과제", durationMs: "소요 시간", error: "오류",
};
const trackerLaneCount = n => Math.min(8, Math.max(1, Math.floor(Number(n)) || 4));
const trackerColumnOf = status => {
  if (status === "queued" || status === "skipped") return "queued";
  if (status === "extracting") return "extracting";
  if (status === "verifying") return "verifying";
  return "done";
};

function freshTrackerRun(parallelism) {
  return {
    id: "",
    status: "idle",
    parallelism: trackerLaneCount(parallelism),
    cards: new Map(),
    nodes: Object.fromEntries(Object.keys(trackerStages).map(key => [key, { status: "idle", data: {} }])),
    current: "scan_and_batch",
    llmUsage: null,
  };
}

function trackerStageDetail(key, run) {
  const { data, status } = run.nodes[key];
  switch (key) {
    case "scan_and_batch":
      if (data.batchCount != null) {
        return data.batchCount + "배치" + (data.emptySkipped ? " · 스킵 " + data.emptySkipped : "");
      }
      return trackerLabels[status] || status;
    case "verify_and_store":
      if (data.completed != null) {
        return data.completed + "건" + (data.failedCount ? " · 실패 " + data.failedCount : "");
      }
      return trackerLabels[status] || status;
    case "embed_and_cluster":
      if (data.totalTitles != null) {
        return "캐시 " + (data.cachedVectors || 0) + "/" + data.totalTitles;
      }
      return trackerLabels[status] || status;
    case "tie_break_links":
      if (data.pairCount != null) return (data.linkedPairs || 0) + "/" + data.pairCount + "쌍";
      return trackerLabels[status] || status;
    case "project_radar":
      if (data.itemCount != null) return data.itemCount + "과제 투영";
      return trackerLabels[status] || status;
    default:
      return trackerLabels[status] || status;
  }
}

function buildTrackerDiagram(canvas, count, select) {
  const pitch = 48, height = Math.max(230, count * pitch + 52), mid = Math.round(height / 2) + 10;
  const nodes = new Map(), edges = [], group = svg("g", {});
  canvas.setAttribute("viewBox", "0 0 700 " + height);
  canvas.replaceChildren(group);
  const edgeLayer = svg("g", { "aria-hidden": "true" });
  group.append(edgeLayer);
  function caption(x, y, value) {
    const el = svg("text", { x, y, class: "dag-caption" });
    el.textContent = value;
    group.append(el);
    return el;
  }
  caption(13, 22, "스캔 · 배치");
  const workerCaption = caption(165, 22, "병렬 배치 추출 · " + count + "개 워커");
  caption(405, 22, "검증 · 군집 · 레이더");

  function node(key, x, y, w, lane = 0) {
    const h = 40;
    const g = svg("g", {
      class: "dag-node",
      transform: "translate(" + x + " " + (y - h / 2) + ")",
      role: "button",
      tabindex: "0",
      "data-node": key,
    });
    g.addEventListener("click", () => select(key));
    g.addEventListener("keydown", e => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(key); }
    });
    const title = svg("title", {});
    const box = svg("rect", { class: "dag-shell", width: w, height: h, rx: 6 });
    const area = svg("foreignObject", { x: 8, y: 2, width: w - 16, height: h - 4 });
    const body = html("div", "dag-body"), head = html("div", "dag-node-head");
    head.append(html("i", "dag-dot"), html("strong", lane ? "dag-worker-id" : "", lane ? "W" + lane : trackerStages[key]));
    const stats = html("span", "dag-count");
    if (lane) head.append(stats);
    const detail = html("div", "dag-detail");
    body.append(head, detail);
    area.append(body);
    g.append(title, box, area);
    const port = (px, py) => g.append(svg("circle", { cx: px, cy: py, r: 2.6, class: "dag-port" }));
    if (!["tie_break_links", "project_radar"].includes(key)) port(0, h / 2);
    if (!["embed_and_cluster", "tie_break_links", "project_radar"].includes(key)) port(w, h / 2);
    if (["tie_break_links", "project_radar"].includes(key)) port(w / 2, 0);
    if (["embed_and_cluster", "tie_break_links"].includes(key)) port(w / 2, h);
    group.append(g);
    nodes.set(key, { g, detail, stats, title, lane });
  }
  function edge(from, to, d) {
    const line = svg("path", { class: "dag-edge", d, "data-from": from, "data-to": to });
    edgeLayer.append(line);
    edges.push({ from, to, line });
  }
  function pipe(from, to, x1, y1, x2, y2) {
    const bend = (x1 + x2) / 2;
    edge(from, to, "M" + x1 + " " + y1 + " C" + bend + " " + y1 + " " + bend + " " + y2 + " " + x2 + " " + y2);
  }
  node("scan_and_batch", 13, mid, 110);
  for (let n = 1; n <= count; n++) {
    const key = workerKey(n), y = mid + (n - (count + 1) / 2) * pitch;
    node(key, 165, y, 195, n);
    pipe("scan_and_batch", key, 123, mid, 165, y);
    pipe(key, "verify_and_store", 360, y, 405, mid);
  }
  node("verify_and_store", 405, mid, 115);
  node("embed_and_cluster", 560, mid - 65, 125);
  node("tie_break_links", 560, mid, 125);
  node("project_radar", 560, mid + 65, 125);
  pipe("verify_and_store", "embed_and_cluster", 520, mid, 560, mid - 65);
  edge("embed_and_cluster", "tie_break_links", "M622.5 " + (mid - 45) + " v25");
  edge("tie_break_links", "project_radar", "M622.5 " + (mid + 20) + " v25");
  return { nodes, edges, workerCaption };
}

function createTrackerBoardCard(card, onSelectPath) {
  const path = card.sourcePath || card.sourcePaths?.[0] || "";
  const button = action("kanban-card", "", () => { if (path) onSelectPath?.(path); });
  button.dataset.card = card.id;
  button.dataset.status = card.status;
  const label = card.title || (path ? fileName(path) : card.id);
  button.title = [label, card.error || ""].filter(Boolean).join("\n");
  const head = html("span", "kanban-card-head");
  head.append(
    html("span", "file-format", card.status === "skipped" ? "SKIP" : "MSG"),
    html("strong", "card-filename", label),
  );
  button.append(head);
  if (card.headingPath) button.append(html("span", "card-section", card.headingPath + (card.itemCount != null ? " · 항목 " + card.itemCount + "건" : "")));
  else if (card.itemCount != null) button.append(html("span", "card-section", "항목 " + card.itemCount + "건"));
  if (card.error) button.append(html("span", "card-target", card.error));
  const foot = html("span", "kanban-card-foot");
  foot.append(html("span", "card-status", trackerLabels[card.status] || card.status));
  if (card.workerSlot) foot.append(html("span", "slot-badge", "W" + card.workerSlot));
  if (card.cached) foot.append(html("span", "conflict-badge", "캐시"));
  if (card.durationMs != null) foot.append(html("span", "card-duration", seconds(card.durationMs)));
  button.append(foot);
  return button;
}

export function createTrackerPipelineDeck(hostElement, { onSelectPath } = {}) {
  let run = freshTrackerRun(4), selected = "", diagram, drawnCount;
  const boardColumns = new Map();
  const viewport = html("div", "dag-viewport");
  viewport.tabIndex = 0;
  viewport.setAttribute("role", "region");
  viewport.setAttribute("aria-label", "주간 트래커 LangGraph 진행 그래프");
  const canvas = svg("svg", { class: "dag-canvas", role: "group", "aria-label": "추출 단계와 병렬 워커" });
  viewport.append(canvas);

  const inspector = html("section", "node-inspector-bar"), inspectorTitle = html("h4"),
    telemetry = html("dl", "deck-telemetry");
  inspector.setAttribute("aria-label", "단계 상세");
  const inspectorHead = html("div", "inspector-heading");
  inspectorHead.append(inspectorTitle);
  inspector.append(inspectorHead, telemetry);

  const boardHead = html("div", "deck-board-heading"), boardTitle = html("h3", "", "배치 칸반");
  const filter = action("deck-filter", "", () => {
    const old = selected;
    selected = "";
    render();
    diagram?.nodes.get(old)?.g.focus();
  });
  filter.setAttribute("aria-label", "필터 해제");
  boardHead.append(boardTitle, filter);

  const board = html("div", "kanban-board");
  for (const [key, label] of Object.entries(trackerColumns)) {
    const col = html("section", "kanban-col"), head = html("header"), list = html("div", "kanban-list"),
      count = html("span", "kanban-count"), empty = html("span", "kanban-empty", "항목 없음"),
      more = html("span", "kanban-more");
    col.dataset.column = key;
    head.append(html("h4", "", label), count);
    list.append(empty, more);
    col.append(head, list);
    board.append(col);
    boardColumns.set(key, { count, list, empty, more, items: new Map() });
  }
  hostElement.replaceChildren(viewport, inspector, boardHead, board);

  function select(key) {
    selected = selected === key ? "" : key;
    render();
  }
  function beginRun({ parallelism = 4 } = {}) {
    run = freshTrackerRun(parallelism);
    run.status = run.nodes.scan_and_batch.status = "running";
    run.nodes.scan_and_batch.data.parallelism = run.parallelism;
    selected = "";
    render();
  }
  function handleEvent(eventType, event = {}) {
    if (eventType === "start") {
      run.id = event.runId || run.id;
      if (event.parallelism) run.parallelism = trackerLaneCount(event.parallelism);
      run.status = "running";
    } else if (eventType === "node_start" && event.node && run.nodes[event.node]) {
      run.current = event.node;
      run.nodes[event.node].status = "running";
      Object.assign(run.nodes[event.node].data, event);
    } else if (eventType === "node_end" && event.node && run.nodes[event.node]) {
      run.nodes[event.node].status = event.status || "done";
      Object.assign(run.nodes[event.node].data, event);
      if (event.node === "scan_and_batch") {
        for (const unit of event.units || []) {
          if (unit.unitId && !run.cards.has(unit.unitId)) {
            run.cards.set(unit.unitId, {
              id: unit.unitId,
              unitId: unit.unitId,
              sourcePath: unit.sourcePath || "",
              title: unit.title || fileName(unit.sourcePath || unit.unitId),
              headingPath: unit.headingPath || "",
              status: "queued",
            });
          }
        }
      } else if (event.node === "project_radar") {
        for (const card of run.cards.values()) {
          if (card.status === "verifying") card.status = "done";
        }
      }
    } else if (eventType === "unit_started" && event.unitId) {
      const prev = run.cards.get(event.unitId) || {};
      run.cards.set(event.unitId, {
        ...prev,
        id: event.unitId,
        unitId: event.unitId,
        title: event.title || prev.title || event.unitId,
        sourcePath: event.sourcePath || prev.sourcePath || "",
        headingPath: event.headingPath || prev.headingPath || "",
        workerSlot: event.workerSlot || 1,
        status: "extracting",
      });
    } else if (eventType === "unit_done" && event.unitId) {
      const card = run.cards.get(event.unitId) || { id: event.unitId, unitId: event.unitId, title: event.title || event.unitId, sourcePath: event.sourcePath || "" };
      Object.assign(card, {
        title: event.title || card.title,
        sourcePath: event.sourcePath || card.sourcePath,
        headingPath: event.headingPath || card.headingPath || "",
        workerSlot: event.workerSlot ?? card.workerSlot,
        durationMs: event.durationMs,
        itemCount: event.itemCount,
        cached: Boolean(event.cached),
        status: event.action === "empty_skip" ? "skipped" : (run.nodes.project_radar.status === "done" ? "done" : "verifying"),
      });
      run.cards.set(event.unitId, card);
    } else if (eventType === "unit_failed" && event.unitId) {
      const card = run.cards.get(event.unitId) || { id: event.unitId, unitId: event.unitId, title: event.title || event.unitId };
      Object.assign(card, {
        workerSlot: event.workerSlot ?? card.workerSlot,
        durationMs: event.durationMs,
        error: event.error || "추출 실패",
        status: "failed",
      });
      run.cards.set(event.unitId, card);
    } else if (eventType === "done") {
      run.status = event.cancelled ? "cancelled" : "done";
      run.llmUsage = event.llmUsage || null;
      for (const node of Object.values(run.nodes)) {
        if (node.status === "running") node.status = event.cancelled ? "cancelled" : "done";
      }
      for (const card of run.cards.values()) {
        if (card.status === "verifying" || card.status === "extracting") {
          card.status = event.cancelled ? "cancelled" : "done";
        }
      }
    } else if (eventType === "error") {
      run.status = "failed";
      const cur = run.nodes[run.current];
      if (cur) {
        cur.status = "failed";
        cur.data.error = event.error || event.message || "오류";
      }
    }
    render();
  }

  function projection() {
    const workers = new Map();
    for (let n = 1; n <= run.parallelism; n++) {
      workers.set(workerKey(n), { slot: n, status: "idle", active: null, processed: 0, units: [] });
    }
    for (const card of run.cards.values()) {
      const lane = card.workerSlot && workers.get(workerKey(card.workerSlot));
      if (!lane) continue;
      lane.units.push(card.id);
      if (card.status === "extracting") {
        lane.status = "running";
        lane.active = card;
      } else {
        lane.processed += 1;
        if (lane.status === "idle") lane.status = card.status === "failed" ? "failed" : "done";
      }
    }
    const buckets = { queued: [], extracting: [], verifying: [], done: [] };
    for (const card of run.cards.values()) {
      if (selected) {
        if (selected.startsWith("worker-") && workerKey(card.workerSlot) !== selected) continue;
        if (selected === "verify_and_store" && !["verifying", "done", "failed"].includes(card.status)) continue;
        if (["embed_and_cluster", "tie_break_links", "project_radar"].includes(selected)
            && !["verifying", "done"].includes(card.status)) continue;
      }
      buckets[trackerColumnOf(card.status)].push(card);
    }
    return { workers, buckets };
  }

  function drawDiagram(view) {
    if (!diagram || drawnCount !== run.parallelism) {
      diagram = buildTrackerDiagram(canvas, run.parallelism, select);
      drawnCount = run.parallelism;
    }
    setText(diagram.workerCaption, "병렬 배치 추출 · " + run.parallelism + "개 워커");
    for (const [key, item] of diagram.nodes) {
      const lane = view.workers.get(key);
      const status = lane ? lane.status : run.nodes[key].status;
      const detail = lane
        ? (lane.active ? lane.active.title : lane.processed ? lane.processed + "건 완료" : "대기")
        : trackerStageDetail(key, run);
      item.g.setAttribute("data-status", status);
      item.g.setAttribute("aria-pressed", String(selected === key));
      item.g.classList.toggle("selected", selected === key);
      if (lane) setText(item.stats, lane.processed ? lane.processed + "건" : "");
      setText(item.detail, detail);
      setText(item.title, (lane ? "워커 " + lane.slot : trackerStages[key]) + " · " + detail);
    }
    for (const edge of diagram.edges) {
      const fromLane = view.workers.get(edge.from);
      const toLane = view.workers.get(edge.to);
      const fromStatus = fromLane ? fromLane.status : run.nodes[edge.from]?.status;
      const toStatus = toLane ? toLane.status : run.nodes[edge.to]?.status;
      edge.line.setAttribute("data-state",
        toStatus === "running" || fromStatus === "running" ? "active" :
        fromStatus === "done" ? "done" : "idle");
    }
  }

  function drawInspector(view) {
    const key = selected || run.current;
    const lane = view.workers.get(key);
    setText(inspectorTitle, (lane ? "워커 " + lane.slot : trackerStages[key]) + " · " + (trackerLabels[lane ? lane.status : run.nodes[key].status] || ""));
    filter.hidden = !selected;
    if (selected) setText(filter, "필터: " + (lane ? "W" + lane.slot : trackerStages[selected]) + " ✕");
    const fields = [];
    if (lane) {
      fields.push(["처리 보고서", lane.processed + "건"]);
      for (const id of lane.units) {
        const c = run.cards.get(id);
        fields.push([c.title || id, [trackerLabels[c.status], c.durationMs == null ? "" : seconds(c.durationMs), c.error].filter(Boolean).join(" · ")]);
      }
    } else {
      const data = run.nodes[key].data;
      for (const [fKey, fLabel] of Object.entries(trackerFieldLabels)) {
        const val = data[fKey];
        if (val != null && (!Array.isArray(val) || val.length)) {
          fields.push([fLabel, fKey === "durationMs" ? seconds(val) : displayValue(val)]);
        }
      }
      if (run.llmUsage && key === "project_radar") {
        const u = run.llmUsage;
        fields.push(["토큰 사용", (u.totalTokens || 0) + " tok (캐시 " + Math.round((u.cacheHitRate || 0) * 100) + "%)"]);
      }
      if (!fields.length) fields.push(["상태", trackerStageDetail(key, run)]);
    }
    telemetry.replaceChildren(...fields.flatMap(([l, v]) => [html("dt", "", l), html("dd", "", v)]));
  }

  function drawColumn(col, cards) {
    setText(col.count, String(cards.length));
    col.empty.hidden = Boolean(cards.length);
    col.more.hidden = cards.length <= 60;
    if (!col.more.hidden) setText(col.more, "+" + (cards.length - 60) + "개 더 있음");
    const visible = cards.slice(0, 60), keep = new Set(visible.map(c => c.id));
    for (const [id, entry] of col.items) {
      if (!keep.has(id)) { entry.el.remove(); col.items.delete(id); }
    }
    let next = col.more;
    for (let i = visible.length - 1; i >= 0; i--) {
      const card = visible[i], old = col.items.get(card.id), signature = JSON.stringify(card);
      let button = old?.el;
      if (signature !== old?.signature) {
        const focused = button && button === document.activeElement;
        button?.remove();
        button = createTrackerBoardCard(card, onSelectPath);
        col.items.set(card.id, { el: button, signature });
        col.list.insertBefore(button, next);
        if (focused) button.focus({ preventScroll: true });
      } else if (button.nextSibling !== next) col.list.insertBefore(button, next);
      next = button;
    }
  }

  function render() {
    const view = projection();
    drawDiagram(view);
    drawInspector(view);
    for (const [key, col] of boardColumns) drawColumn(col, view.buckets[key]);
  }

  function getSnapshot() {
    const view = projection();
    return {
      runId: run.id,
      status: run.status,
      parallelism: run.parallelism,
      current: run.current,
      stages: Object.fromEntries(Object.entries(run.nodes).map(([k, v]) => [k, v.status])),
      workers: [...view.workers.values()].map(w => ({ slot: w.slot, status: w.status, processed: w.processed })),
      buckets: Object.fromEntries(Object.entries(view.buckets).map(([k, v]) => [k, v.length])),
    };
  }

  render();
  return { beginRun, handleEvent, getSnapshot };
}

