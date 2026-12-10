/**
 * DocTology Studio v2 Frontend
 * Zero-dependency ES module; uses DOM APIs/textContent only to prevent XSS.
 */

import { renderKnowledgeGraph } from "/graph.js";
import { renderMarkdownDom } from "/markdown.js";

const state = {
  token: "",
  mode: "wiki",
  workspaceRoot: "",
  graphs: [],
  files: [],
  filesLoaded: false,
  conversations: [],
  runs: [],
  rawBoard: { sources: [], summary: { total: 0, certified: 0, needsAttention: 0, progressPct: 0 } },
  boardFilter: "all",
  knowledgeGraph: { nodes: [], edges: [] },
  activeCitedPaths: [],
  graphFocusOnly: true,
  retrievalStatus: null,
  latestLint: null,
  activeConversationId: null,
  activeRun: null,
  activeAbort: null,
  activeDocPath: null,
};

const $ = (id) => document.getElementById(id);

async function apiGet(path) {
  const resp = await fetch(path, { headers: { Accept: "application/json" } });
  const body = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(body.error || `HTTP ${resp.status}`);
  }
  return body;
}

async function apiPost(path, payload) {
  const resp = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Studio-Token": state.token,
    },
    body: JSON.stringify({ ...payload, expectedRoot: state.workspaceRoot }),
  });
  const body = await resp.json().catch(() => ({}));
  return { status: resp.status, ok: resp.ok, body };
}

function clearElement(el) {
  while (el.firstChild) {
    el.removeChild(el.firstChild);
  }
}

function setStatusBadge(el, status) {
  el.textContent = status;
  el.className = "badge";
  if (status === "certified" || status === "completed") {
    el.classList.add("badge-success");
  } else if (status === "interrupted") {
    el.classList.add("badge-warn");
  } else if (status === "failed" || status === "rejected") {
    el.classList.add("badge-danger");
  }
}

/* ---------- Workspace Files & Inspector ---------- */

function renderFileList() {
  const filter = $("file-filter").value.trim().toLowerCase();
  const listEl = $("file-list");
  $("file-count").textContent = String(state.files.length);
  clearElement(listEl);

  const filtered = state.files.filter((f) => !filter || f.path.toLowerCase().includes(filter));
  if (!filtered.length) {
    const li = document.createElement("li");
    li.className = "doc-meta";
    li.textContent = "표시할 문서가 없습니다.";
    listEl.appendChild(li);
    return;
  }

  for (const file of filtered) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "item-btn" + (state.activeDocPath === file.path ? " active" : "");

    const nameSpan = document.createElement("span");
    const segments = file.path.split("/");
    nameSpan.className = "file-name";
    nameSpan.textContent = segments.pop();
    btn.title = file.path;
    const tagSpan = document.createElement("span");
    tagSpan.className = "item-sub";
    tagSpan.textContent = segments.join("/") || file.group;

    btn.appendChild(nameSpan);
    btn.appendChild(tagSpan);
    btn.addEventListener("click", () => openDocument(file.path));
    li.appendChild(btn);
    listEl.appendChild(li);
  }
}

const BOARD_STATUS_LABELS = {
  new: ["신규", "badge-warn"],
  changed: ["변경됨", "badge-warn"],
  needs_review: ["검토 필요", "badge-danger"],
  certified: ["인증됨", "badge-success"],
};

function renderRawSourceChecklist() {
  const container = $("raw-source-list");
  clearElement(container);

  const summary = state.rawBoard.summary || { total: 0, certified: 0, needsAttention: 0, progressPct: 0 };
  $("board-progress-label").textContent =
    `인증 완료 ${summary.certified}/${summary.total} (${summary.progressPct}%) · 확인 필요 ${summary.needsAttention}건`;
  $("board-progress-fill").value = summary.progressPct;

  const allSources = state.rawBoard.sources || [];
  const filtered = allSources.filter((src) => {
    if (state.boardFilter === "certified") return src.status === "certified";
    if (state.boardFilter === "attention") return src.status !== "certified";
    return true;
  });

  if (!filtered.length) {
    const p = document.createElement("div");
    p.className = "doc-meta";
    p.textContent = allSources.length
      ? "현재 필터 조건에 해당하는 원문이 없습니다."
      : "raw/ 디렉터리에 인제스트할 원본 문서가 없습니다.";
    container.appendChild(p);
    return;
  }

  for (const src of filtered) {
    const row = document.createElement("div");
    row.className = "source-row";

    const left = document.createElement("label");
    left.className = "source-row-left";
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.value = src.path;
    if (src.status === "new" || src.status === "changed") {
      checkbox.checked = true;
    }
    const span = document.createElement("span");
    span.textContent = src.path;
    left.appendChild(checkbox);
    left.appendChild(span);

    const right = document.createElement("div");
    right.className = "source-row-right";
    const [labelText, badgeClass] = BOARD_STATUS_LABELS[src.status] || [src.status, ""];
    const badge = document.createElement("span");
    badge.className = `badge ${badgeClass}`;
    badge.textContent = labelText;

    const viewBtn = document.createElement("button");
    viewBtn.type = "button";
    viewBtn.className = "btn-sm";
    viewBtn.textContent = "보기";
    viewBtn.addEventListener("click", () => openDocument(src.path));

    right.appendChild(badge);
    right.appendChild(viewBtn);
    row.appendChild(left);
    row.appendChild(right);
    container.appendChild(row);
  }
}

function updatePromoteButtonVisibility() {
  const btn = $("promote-chat-btn");
  const canPromote = state.mode === "wiki" && Boolean(state.activeConversationId);
  btn.classList.toggle("hidden", !canPromote);
}

function knownPathSet() {
  return new Set(state.files.map((f) => f.path));
}

function switchInspectorTab(tab) {
  const isDoc = tab === "doc";
  const isGraph = tab === "graph";
  const isLint = tab === "lint";
  $("inspector-tab-doc").classList.toggle("active", isDoc);
  $("inspector-tab-graph").classList.toggle("active", isGraph);
  $("inspector-tab-lint").classList.toggle("active", isLint);
  $("inspector-doc-view").classList.toggle("active", isDoc);
  $("inspector-graph-view").classList.toggle("active", isGraph);
  $("inspector-lint-view").classList.toggle("active", isLint);
  for (const name of ["doc", "graph", "lint"]) {
    $("inspector-tab-" + name).setAttribute("aria-pressed", String(tab === name));
  }
  if (isGraph) {
    renderGraphPanel();
  } else if (isLint) {
    renderLintReport(state.latestLint);
  }
}

const LINT_SEV_LABELS = {
  error: ["오류", "badge-danger"],
  warning: ["경고", "badge-warn"],
  info: ["참고", ""],
};

function renderLintReport(report) {
  const badge = $("lint-summary-badge");
  const meta = $("lint-meta");
  const list = $("lint-issue-list");
  clearElement(list);

  if (!report) {
    badge.className = "badge";
    badge.textContent = "미점검";
    meta.textContent = "'지금 점검'을 눌러 깨진 링크·고아 문서·색인 누락·변경 원문을 검사하세요.";
    return;
  }

  const score = report.healthScore ?? 100;
  const counts = report.counts || { error: 0, warning: 0, info: 0, total: 0 };
  badge.className = "badge";
  if (counts.error > 0) badge.classList.add("badge-danger");
  else if (counts.warning > 0) badge.classList.add("badge-warn");
  else badge.classList.add("badge-success");
  badge.textContent = `건강 ${score}/100`;

  meta.textContent = `문서 ${report.checkedPages || 0}개 · 오류 ${counts.error || 0} · 경고 ${counts.warning || 0} · 참고 ${counts.info || 0}`;

  const issues = report.issues || [];
  if (!issues.length) {
    const li = document.createElement("li");
    li.className = "doc-meta";
    li.textContent = "발견된 문제가 없습니다.";
    list.appendChild(li);
    return;
  }

  for (const issue of issues) {
    const li = document.createElement("li");
    li.className = "lint-issue-item";

    const head = document.createElement("div");
    head.className = "lint-issue-head";

    const pathBtn = document.createElement("button");
    pathBtn.type = "button";
    pathBtn.className = "lint-issue-path";
    pathBtn.textContent = issue.path || "";
    pathBtn.addEventListener("click", () => {
      if (issue.path) openDocument(issue.path);
    });

    const [sevText, sevClass] = LINT_SEV_LABELS[issue.severity] || [issue.severity || "참고", ""];
    const sevBadge = document.createElement("span");
    sevBadge.className = `badge ${sevClass}`;
    sevBadge.textContent = sevText;

    head.appendChild(pathBtn);
    head.appendChild(sevBadge);

    const detail = document.createElement("div");
    detail.className = "lint-issue-detail";
    detail.textContent = issue.detail || "";

    li.appendChild(head);
    li.appendChild(detail);
    list.appendChild(li);
  }
}

async function refreshLatestLint() {
  const data = await apiGet("/api/v2/lint/latest");
  state.latestLint = data.report || null;
  renderLintReport(state.latestLint);
}

async function runWikiLint() {
  const btn = $("run-lint-btn");
  btn.disabled = true;
  btn.textContent = "점검 중...";
  try {
    const res = await apiPost("/api/v2/lint/run", {});
    if (res.ok && res.body && res.body.run_id) {
      state.latestLint = res.body;
      renderLintReport(state.latestLint);
    } else {
      alert(res.body.error || `건강 점검 실패 (${res.status})`);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "지금 점검";
  }
}

function renderGraphPanel() {
  const nodes = state.knowledgeGraph.nodes || [];
  const edges = state.knowledgeGraph.edges || [];
  const focusCount = state.activeCitedPaths.length;
  $("graph-meta").textContent =
    `노드 ${nodes.length} · 연결 ${edges.length}${focusCount ? ` · 인용 ${focusCount}개` : ""}`;
  $("graph-focus-toggle").textContent = state.graphFocusOnly ? "인용 포커스" : "전체 그래프";
  $("graph-focus-toggle").setAttribute("aria-pressed", String(state.graphFocusOnly));
  renderKnowledgeGraph($("graph-canvas"), {
    nodes,
    edges,
    citedPaths: state.activeCitedPaths,
    focusOnly: state.graphFocusOnly,
    activePath: state.activeDocPath,
    onSelectNode: (path) => openDocument(path),
  });
}

function renderRetrievalStatusBadge(status) {
  const badge = $("retrieval-badge");
  if (!status) return;
  const sqliteState = status.sqlite?.state || "missing";
  const hasFts = Boolean(status.sqlite?.fts);
  const onnxReady = Boolean(status.onnx?.available);
  const onnxState = status.onnx?.state || "unconfigured";
  const onnxVectors = Number(status.onnx?.vectorsRows ?? status.onnx?.vectors ?? 0);
  const pkgReady = Boolean(status.onnx?.packages?.allReady);
  const modelConfigured = Boolean(status.onnx?.modelConfigured);
  const modelPresent = Boolean(status.onnx?.modelPresent);
  const docs = status.inventoryDocs ?? 0;
  badge.className = "badge";
  if (onnxReady && hasFts) {
    badge.textContent = `ONNX+FTS · ${docs}문서`;
    badge.classList.add("badge-success");
  } else if (onnxReady) {
    badge.textContent = `ONNX 준비됨 · ${docs}문서`;
    badge.classList.add("badge-success");
  } else if (sqliteState === "current" && hasFts) {
    badge.textContent = `FTS 준비됨 · ${docs}문서`;
    badge.classList.add("badge-success");
  } else if (sqliteState === "current") {
    badge.textContent = `SQLite · ${docs}문서`;
    badge.classList.add("badge-success");
  } else {
    badge.textContent = `스캔 모드 · ${docs}문서`;
    badge.classList.add("badge-warn");
  }
  badge.title = `ONNX: ${onnxState} (패키지=${pkgReady ? "OK" : "미설치"}, 설정=${modelConfigured ? "OK" : "미설정"}, 모델파일=${modelPresent ? "OK" : "없음"}, ${onnxVectors}벡터), SQLite: ${sqliteState}, FTS: ${hasFts ? "사용 가능" : "미생성"}, 문서 ${docs}개`;
}

function appendUsageBar(container, usage) {
  if (!usage || !usage.lanes) return;
  const lanes = usage.lanes;
  const onnx = Number(lanes.onnx || 0);
  const fts = Number(lanes.fts || 0);
  const scan = Number(lanes.scan || 0);
  const pprBridge = Number(lanes.ppr_bridge || 0);
  const wikilink = Number(lanes.wikilink || 0);
  const reads = Number(usage.readCalls || 0);
  const total = onnx + fts + scan + pprBridge + wikilink;
  const bar = document.createElement("div");
  bar.className = "usage-bar";

  const addPill = (label, extraClass = "") => {
    const span = document.createElement("span");
    span.className = extraClass ? `usage-lane ${extraClass}` : "usage-lane";
    span.textContent = label;
    bar.appendChild(span);
  };
  if (total > 0) {
    if (onnx > 0) addPill(`ONNX ${Math.round((onnx * 100) / total)}% (${onnx})`, "usage-lane-onnx");
    if (fts > 0) addPill(`FTS ${Math.round((fts * 100) / total)}% (${fts})`);
    if (scan > 0) addPill(`스캔 ${Math.round((scan * 100) / total)}% (${scan})`);
    if (pprBridge > 0) addPill(`PPR 브릿지 ${Math.round((pprBridge * 100) / total)}% (${pprBridge})`, "usage-lane-bridge");
    if (wikilink > 0) addPill(`위키링크 ${Math.round((wikilink * 100) / total)}% (${wikilink})`);
  }
  if (usage.fusionMode === "vector_backbone") {
    addPill("벡터 백본", "usage-lane-onnx");
  } else if (usage.fusionMode === "lexical_blend") {
    addPill("하이브리드");
  }
  const missingEntities = Array.isArray(usage.missingEntities) ? usage.missingEntities.filter(Boolean) : [];
  if (missingEntities.length > 0) {
    addPill(`미발견: ${missingEntities.join(", ")}`, "usage-lane-missing");
  }
  const readNote = document.createElement("span");
  readNote.textContent = `본문 읽기 ${reads}회`;
  bar.appendChild(readNote);
  container.appendChild(bar);
}

function citationRow(receipts) {
  const row = document.createElement("div");
  row.className = "citation-row";
  const label = document.createElement("span");
  label.className = "citation-label";
  label.textContent = "검증된 인용";
  row.append(label, ...receipts.map(buildCitationChip));
  return row;
}

function buildCitationChip(receipt) {
  const chip = document.createElement("button");
  chip.type = "button";
  chip.className = receipt.origin === "graph_bridge" ? "citation-chip citation-chip-bridge" : "citation-chip";
  const pathText = document.createElement("span");
  pathText.textContent = receipt.path || "";
  chip.appendChild(pathText);
  if (receipt.origin === "graph_bridge") {
    const tag = document.createElement("span");
    tag.className = "bridge-tag";
    tag.textContent = "Graph 브릿지";
    chip.appendChild(tag);
  }
  chip.title = "검증된 인용 · " + receipt.path;
  chip.addEventListener("click", () => openDocument(receipt.path, "", receipt.sha256));
  return chip;
}

function setReaderMode(raw) {
  $("doc-viewer").hidden = !raw;
  $("doc-rendered").hidden = raw;
  $("doc-raw-btn").setAttribute("aria-pressed", String(raw));
  $("doc-read-btn").setAttribute("aria-pressed", String(!raw));
}

let documentRequest = 0;
async function openDocument(relPath, heading = "", expectedHash = "") {
  const request = ++documentRequest;
  state.activeDocPath = relPath;
  switchInspectorTab("doc");
  renderFileList();
  $("doc-placeholder").hidden = true;
  $("doc-meta").classList.remove("warning-chip");
  $("doc-meta").textContent = relPath + " 불러오는 중…";
  $("doc-viewer").textContent = "";
  $("doc-rendered").replaceChildren();
  $("doc-sha").classList.add("hidden");
  const scroller = $("doc-rendered").parentElement;
  scroller.scrollTop = 0;
  if (matchMedia("(max-width: 900px)").matches) $("inspector").scrollIntoView();
  try {
    const doc = await apiGet(`/api/v2/files/read?path=${encodeURIComponent(relPath)}`);
    if (request !== documentRequest) return;
    const changed = expectedHash && expectedHash !== doc.sha256;
    $("doc-meta").classList.toggle("warning-chip", Boolean(changed));
    $("doc-meta").textContent = [doc.path, doc.totalChars + "자", doc.truncated && "일부 표시",
      changed && "인용 후 원문 변경"].filter(Boolean).join(" · ");
    $("doc-sha").textContent = (doc.sha256 || "").slice(0, 12);
    $("doc-sha").title = "SHA-256 " + (doc.sha256 || "");
    $("doc-sha").classList.toggle("hidden", !doc.sha256);
    $("doc-viewer").textContent = doc.content ?? "";
    $("doc-rendered").replaceChildren(renderMarkdownDom(doc.content, {
      knownPaths: knownPathSet(), sourcePath: doc.path, onOpenPath: openDocument
    }));
    if (heading) {
      const slug = text => text.trim().toLowerCase().replace(/\s+/g, "-");
      const target = [...$("doc-rendered").querySelectorAll(".md-heading")]
        .find(el => slug(el.textContent) === slug(heading));
      if (target) target.scrollIntoView({ block: "nearest" });
    }
  } catch (err) {
    if (request === documentRequest) $("doc-meta").textContent = "문서를 열 수 없습니다 · " + err.message;
  }
}

function renderReceiptsInspector(receipts) {
  const panel = $("receipts-panel");
  const list = $("receipt-list");
  clearElement(list);
  state.activeCitedPaths = (receipts || []).map((r) => r.path).filter(Boolean);
  renderGraphPanel();
  if (!receipts || !receipts.length) {
    panel.classList.add("hidden");
    return;
  }
  panel.classList.remove("hidden");
  for (const r of receipts) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "item-btn";
    const pathSpan = document.createElement("span");
    pathSpan.textContent = r.path || "";
    const shaSpan = document.createElement("span");
    shaSpan.className = "item-sub";
    shaSpan.textContent = (r.sha256 || "").slice(0, 8);
    btn.appendChild(pathSpan);
    btn.appendChild(shaSpan);
    btn.addEventListener("click", () => openDocument(r.path, "", r.sha256));
    li.appendChild(btn);
    list.appendChild(li);
  }
}

/* ---------- Conversations & Chat SSE ---------- */

function renderConversationList() {
  const list = $("conversation-list");
  clearElement(list);
  if (!state.conversations.length) {
    const li = document.createElement("li");
    li.className = "doc-meta";
    li.textContent = "저장된 대화가 없습니다.";
    list.appendChild(li);
    return;
  }
  for (const conv of state.conversations) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "item-btn" + (state.activeConversationId === conv.id ? " active" : "");
    btn.textContent = conv.title || conv.id;
    btn.addEventListener("click", () => loadConversation(conv.id));
    li.appendChild(btn);
    list.appendChild(li);
  }
}

function renderChatOpening() {
  const opening = $("chat-opening").content.cloneNode(true);
  opening.querySelector(".workspace-summary").textContent = state.filesLoaded
    ? (state.files.length ? `이 작업 공간의 문서 ${state.files.length}개에서 근거를 찾아 답합니다.` : "현재 작업 공간에 읽을 문서가 없습니다.")
    : "작업 공간의 문서를 불러오는 중입니다.";
  const prompts = opening.querySelector(".suggestions");
  const wiki = state.files.filter(f => f.group === "wiki" && !f.path.includes("/_meta/"));
  const raw = state.files.filter(f => f.group === "raw");
  const articles = wiki.filter(f => !/\/(index|readme)\.md$/i.test(f.path));
  const ordered = [...new Set([...articles, ...wiki, ...raw, ...state.files])];
  const first = ordered[0];
  const second = raw.find(f => f !== first) || ordered[1];
  for (const [file, suffix] of [[first, "의 핵심을 요약해 줘"], [second, "에서 중요한 근거를 찾아 줘"]]) {
    if (!file) continue;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "suggestion";
    const name = file.path.split("/").pop().replace(/\.md$/i, "");
    btn.textContent = "「" + name + "」" + suffix;
    btn.title = file.path;
    btn.addEventListener("click", () => {
      $("chat-input").value = file.path + suffix;
      $("chat-form").requestSubmit();
    });
    prompts.append(btn);
  }
  $("chat-messages").replaceChildren(opening);
}

function appendMessageElement(role, content, receipts = [], warnings = []) {
  const container = $("chat-messages");
  const empty = container.querySelector(".empty-state");
  if (empty) empty.remove();

  const box = document.createElement("div");
  box.className = `msg msg-${role}`;

  const roleEl = document.createElement("div");
  roleEl.className = "msg-role";
  roleEl.textContent = role === "user" ? "나" : "DocTology Studio";
  box.appendChild(roleEl);

  const bodyEl = document.createElement("div");
  bodyEl.className = "msg-body";
  if (role === "assistant") {
    bodyEl.appendChild(
      renderMarkdownDom(content, {
        knownPaths: knownPathSet(),
        citations: receipts || [],
        onOpenPath: openDocument,
      })
    );
  } else {
    bodyEl.textContent = content;
  }
  box.appendChild(bodyEl);

  if (receipts && receipts.length) {
    box.append(citationRow(receipts));
  }

  if (warnings && warnings.length) {
    for (const w of warnings) {
      const warnEl = document.createElement("div");
      warnEl.className = "warning-chip";
      warnEl.textContent = `주의: ${w}`;
      box.appendChild(warnEl);
    }
  }

  container.appendChild(box);
  container.scrollTop = container.scrollHeight;
  return { box, bodyEl };
}

async function loadConversation(convId) {
  try {
    const conv = await apiGet(`/api/v2/conversations/${encodeURIComponent(convId)}`);
    state.activeConversationId = conv.id;
    updatePromoteButtonVisibility();
    renderConversationList();
    const container = $("chat-messages");
    clearElement(container);
    switchTab("chat");
    $("stream-status").classList.add("hidden");
    let lastReceipts = [];
    for (const m of conv.messages || []) {
      appendMessageElement(m.role, m.content, m.receipts, m.warnings);
      if (m.role === "assistant") {
        lastReceipts = m.receipts || [];
      }
    }
    renderReceiptsInspector(lastReceipts);
  } catch (err) {
    console.error("Failed to load conversation:", err);
  }
}

const nodeLabels = {
  classify_query: "질문 분석", hybrid_retrieve: "근거 검색", read_and_expand: "문서 읽기",
  synthesize_answer: "답변 작성", verify_citations: "인용 검증"
};

function updateNodePill(nodeName, status) {
  const wrap = $("node-pills");
  let pill = wrap.querySelector(`[data-node="${nodeName}"]`);
  if (!pill) {
    pill = document.createElement("span");
    pill.className = "node-pill";
    pill.dataset.node = nodeName;
    pill.textContent = nodeLabels[nodeName] || nodeName;
    pill.title = nodeName;
    wrap.appendChild(pill);
  }
  pill.className = `node-pill ${status}`;
  pill.setAttribute("aria-label", pill.textContent + (status === "done" ? " 완료" : " 진행 중"));
}

async function sendChatMessage(query) {
  if (!query.trim() || state.activeAbort) return;

  appendMessageElement("user", query);
  const assistantUi = appendMessageElement("assistant", "검색 및 검증 중...");

  const statusBar = $("stream-status");
  clearElement($("node-pills"));
  statusBar.classList.remove("hidden");
  $("send-chat-btn").disabled = true;
  $("stop-chat-btn").classList.remove("hidden");

  const controller = new AbortController();
  state.activeAbort = controller;

  let accumulated = "";
  let verifiedReceipts = [];
  let invalidated = [];
  let retrievalUsage = null;
  let warnings = [];

  try {
    const resp = await fetch("/api/v2/chat/stream", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        "X-Studio-Token": state.token,
      },
      body: JSON.stringify({
        query,
        conversationId: state.activeConversationId || undefined,
        model: $("model-input").value.trim(),
        expectedRoot: state.workspaceRoot,
      }),
      signal: controller.signal,
    });

    if (!resp.ok || !resp.body) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.error || `HTTP ${resp.status}`);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });

      let sepIdx;
      while ((sepIdx = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, sepIdx);
        buffer = buffer.slice(sepIdx + 2);
        let eventType = "message";
        let dataStr = "";
        for (const line of frame.split("\n")) {
          if (line.startsWith("event:")) eventType = line.slice(6).trim();
          else if (line.startsWith("data:")) dataStr += line.slice(5).trim();
        }
        if (!dataStr) continue;
        const payload = JSON.parse(dataStr);

        if (eventType === "node_start" && payload.node) {
          updateNodePill(payload.node, "running");
        } else if (eventType === "node_end" && payload.node) {
          updateNodePill(payload.node, "done");
        } else if (eventType === "token" && payload.text) {
          accumulated += payload.text;
          assistantUi.bodyEl.textContent = accumulated;
        } else if (eventType === "citations") {
          invalidated = payload.invalidated || [];
        } else if (eventType === "error") {
          throw new Error(payload.error || "응답 생성 실패");
        } else if (eventType === "done") {
          state.activeConversationId = payload.conversationId || state.activeConversationId;
          verifiedReceipts = payload.verifiedCitations || [];
          retrievalUsage = payload.retrievalUsage || null;
          warnings = payload.warnings || [];
        }
      }
    }

    clearElement(assistantUi.bodyEl);
    if (!accumulated) {
      assistantUi.bodyEl.textContent = "(응답이 비어 있습니다.)";
    } else {
      assistantUi.bodyEl.appendChild(
        renderMarkdownDom(accumulated, {
          knownPaths: knownPathSet(),
          citations: verifiedReceipts,
          onOpenPath: openDocument,
        })
      );
    }
    if (verifiedReceipts.length) {
      assistantUi.box.append(citationRow(verifiedReceipts));
    }
    renderReceiptsInspector(verifiedReceipts);
    for (const entry of invalidated) {
      const note = document.createElement("div");
      note.className = "warning-chip";
      note.textContent = "인용 제외 · " + entry.path;
      assistantUi.box.append(note);
    }
    if (retrievalUsage) {
      appendUsageBar(assistantUi.box, retrievalUsage);
    }
    for (const w of warnings) {
      const warnEl = document.createElement("div");
      warnEl.className = "warning-chip";
      warnEl.textContent = `주의: ${w}`;
      assistantUi.box.appendChild(warnEl);
    }
    await refreshConversations();
    updatePromoteButtonVisibility();
  } catch (err) {
    if (err.name === "AbortError") {
      assistantUi.bodyEl.textContent = accumulated || "(스트리밍이 사용자에 의해 중지되었습니다.)";
    } else {
      assistantUi.bodyEl.textContent = `오류: ${err.message}`;
    }
  } finally {
    state.activeAbort = null;
    $("send-chat-btn").disabled = false;
    $("stop-chat-btn").classList.add("hidden");
  }
}

/* ---------- Ingest Runner & Interrupt Review ---------- */

function renderRunList() {
  const list = $("run-list");
  clearElement(list);
  if (!state.runs.length) {
    const li = document.createElement("li");
    li.className = "doc-meta";
    li.textContent = "인제스트 기록이 없습니다.";
    list.appendChild(li);
    return;
  }
  for (const run of state.runs) {
    const li = document.createElement("li");
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "item-btn" + (state.activeRun && state.activeRun.run_id === run.id ? " active" : "");
    const idSpan = document.createElement("span");
    idSpan.textContent = run.id;
    const statusSpan = document.createElement("span");
    statusSpan.className = "item-sub";
    statusSpan.textContent = run.status;
    btn.appendChild(idSpan);
    btn.appendChild(statusSpan);
    btn.addEventListener("click", () => {
      switchTab("ingest");
      renderIngestState(run.state);
    });
    li.appendChild(btn);
    list.appendChild(li);
  }
}

function renderIngestState(runState) {
  state.activeRun = runState;
  renderRunList();

  const resultCard = $("ingest-result-card");
  resultCard.classList.remove("hidden");
  $("ingest-run-title").textContent = `실행 ${runState.run_id}`;
  setStatusBadge($("ingest-status-badge"), runState.status);

  // Meta grid
  const meta = $("ingest-meta");
  clearElement(meta);
  const stats = [
    ["원본 수", String((runState.source_paths || []).length)],
    ["계획 단위", String((runState.planned_units || []).length)],
    ["충돌", String((runState.conflicts || []).length)],
    ["복구 시도", `${runState.repair_attempts || 0}/${runState.max_retries || 0}`],
  ];
  for (const [label, value] of stats) {
    const box = document.createElement("div");
    box.className = "meta-box";
    const l = document.createElement("div");
    l.className = "meta-label";
    l.textContent = label;
    const v = document.createElement("div");
    v.className = "meta-value";
    v.textContent = value;
    box.appendChild(l);
    box.appendChild(v);
    meta.appendChild(box);
  }

  // Written targets
  const targetsWrap = $("ingest-targets");
  clearElement(targetsWrap);
  for (const t of runState.written_targets || []) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "citation-chip";
    chip.textContent = t;
    chip.addEventListener("click", () => openDocument(t));
    targetsWrap.appendChild(chip);
  }

  // Coverage receipts table
  const receiptsWrap = $("ingest-receipts");
  clearElement(receiptsWrap);
  if (runState.coverage_receipts && runState.coverage_receipts.length) {
    const table = document.createElement("table");
    table.className = "receipt-table";
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    for (const h of ["원본", "전체 단위", "반영", "생략", "보류"]) {
      const th = document.createElement("th");
      th.textContent = h;
      hr.appendChild(th);
    }
    thead.appendChild(hr);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");
    for (const r of runState.coverage_receipts) {
      const tr = document.createElement("tr");
      for (const val of [r.rawPath, r.totalUnits, r.projectedUnits, r.omittedUnits, r.deferredUnits]) {
        const td = document.createElement("td");
        td.textContent = String(val);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    receiptsWrap.appendChild(table);
  }

  // Errors
  const errList = $("ingest-errors");
  clearElement(errList);
  if (runState.gate_errors && runState.gate_errors.length) {
    errList.classList.remove("hidden");
    for (const e of runState.gate_errors) {
      const li = document.createElement("li");
      li.textContent = e;
      errList.appendChild(li);
    }
  } else {
    errList.classList.add("hidden");
  }

  // Review / Interrupt Card
  const reviewCard = $("review-card");
  if (runState.status === "interrupted" && runState.interrupt) {
    reviewCard.classList.remove("hidden");
    $("review-reason-badge").textContent = runState.interrupt.reason || "review_required";
    const summary = runState.interrupt.summary || {};
    $("review-summary").textContent =
      `원본 ${summary.sourceCount || 0}개 · 단위 ${summary.unitCount || 0}개 · 대상 페이지 ${(summary.targetPaths || []).join(", ") || "없음"}`;

    const conflictWrap = $("review-conflicts");
    clearElement(conflictWrap);
    for (const c of runState.interrupt.conflicts || []) {
      const item = document.createElement("div");
      item.className = "conflict-item";
      item.textContent = `충돌 대상: ${c.targetPath} (원본: ${(c.sources || []).join(", ")})`;
      conflictWrap.appendChild(item);
    }
  } else {
    reviewCard.classList.add("hidden");
  }
}

async function startIngest() {
  const checked = Array.from($("raw-source-list").querySelectorAll("input:checked")).map((el) => el.value);
  if (!checked.length) {
    alert("인제스트할 원본 소스를 하나 이상 선택하세요.");
    return;
  }
  $("start-ingest-btn").disabled = true;
  try {
    const res = await apiPost("/api/v2/ingest/start", {
      sourcePaths: checked,
      requireReview: $("require-review-checkbox").checked,
      model: $("model-input").value.trim(),
    });
    if (res.body && res.body.run_id) {
      renderIngestState(res.body);
      await Promise.all([refreshRuns(), refreshFiles(), refreshRawBoard()]);
    } else {
      alert(res.body.error || `인제스트 요청 실패 (${res.status})`);
    }
  } finally {
    $("start-ingest-btn").disabled = false;
  }
}

async function resumeIngest(decision) {
  if (!state.activeRun) return;
  $("approve-ingest-btn").disabled = true;
  $("reject-ingest-btn").disabled = true;
  try {
    const res = await apiPost("/api/v2/ingest/resume", {
      runId: state.activeRun.run_id,
      decision,
      feedback: $("review-feedback").value.trim(),
      model: $("model-input").value.trim() || undefined,
    });
    if (res.body && res.body.run_id) {
      $("review-feedback").value = "";
      renderIngestState(res.body);
      await Promise.all([refreshRuns(), refreshFiles(), refreshRawBoard()]);
    } else {
      alert(res.body.error || `재개 요청 실패 (${res.status})`);
    }
  } finally {
    $("approve-ingest-btn").disabled = false;
    $("reject-ingest-btn").disabled = false;
  }
}

/* ---------- Navigation & Bootstrap ---------- */

function switchTab(name) {
  const isChat = name === "chat";
  $("tab-chat").classList.toggle("active", isChat);
  $("tab-chat").setAttribute("aria-selected", String(isChat));
  $("tab-ingest").classList.toggle("active", !isChat);
  $("tab-ingest").setAttribute("aria-selected", String(!isChat));
  $("view-chat").classList.toggle("active", isChat);
  $("view-ingest").classList.toggle("active", !isChat);
  const actions = isChat ? document.querySelector(".composer-actions") : $("ingest-actions");
  actions.prepend($("model-control"));
}

async function refreshFiles() {
  const data = await apiGet("/api/v2/files");
  state.files = data.files || [];
  state.filesLoaded = true;
  renderFileList();
  if ($("chat-messages").querySelector(".empty-state")) renderChatOpening();
}

async function refreshRawBoard() {
  const data = await apiGet("/api/v2/ingest/sources");
  state.rawBoard = data || { sources: [], summary: { total: 0, certified: 0, needsAttention: 0, progressPct: 0 } };
  renderRawSourceChecklist();
}

async function promoteActiveConversation() {
  if (!state.activeConversationId || state.mode !== "wiki") return;
  const btn = $("promote-chat-btn");
  btn.disabled = true;
  try {
    const res = await apiPost(
      `/api/v2/conversations/${encodeURIComponent(state.activeConversationId)}/promote`,
      {}
    );
    if (res.ok && res.body.path) {
      await Promise.all([refreshFiles(), refreshRawBoard()]);
      openDocument(res.body.path);
      alert(`원문으로 저장했습니다: ${res.body.path}`);
    } else {
      alert(res.body.error || `원문 저장 실패 (${res.status})`);
    }
  } finally {
    btn.disabled = false;
  }
}

async function copyDiagnostics() {
  const snapshot = {
    capturedAt: new Date().toISOString(),
    mode: state.mode,
    workspaceRoot: state.workspaceRoot,
    graphs: state.graphs.map((g) => g.id),
    retrievalStatus: state.retrievalStatus,
    rawBoardSummary: state.rawBoard.summary,
    latestLint: state.latestLint
      ? {
          runId: state.latestLint.run_id,
          healthScore: state.latestLint.healthScore,
          counts: state.latestLint.counts,
        }
      : null,
    activeRun: state.activeRun
      ? {
          runId: state.activeRun.run_id,
          status: state.activeRun.status,
          gateErrors: state.activeRun.gate_errors || [],
          conflicts: (state.activeRun.conflicts || []).length,
        }
      : null,
  };
  const text = JSON.stringify(snapshot, null, 2);
  const btn = $("copy-diag-btn");
  try {
    await navigator.clipboard.writeText(text);
    btn.textContent = "복사됨";
    setTimeout(() => {
      btn.textContent = "진단 복사";
    }, 1500);
  } catch {
    alert(text);
  }
}

async function refreshConversations() {
  const data = await apiGet("/api/v2/conversations");
  state.conversations = data.conversations || [];
  renderConversationList();
}

async function refreshRuns() {
  const data = await apiGet("/api/v2/ingest/runs");
  state.runs = data.runs || [];
  renderRunList();
}

async function refreshGraph() {
  const data = await apiGet("/api/v2/graph");
  state.knowledgeGraph = data || { nodes: [], edges: [] };
  renderGraphPanel();
}

async function refreshRetrievalStatus() {
  const data = await apiGet("/api/v2/retrieval/status");
  state.retrievalStatus = data;
  renderRetrievalStatusBadge(data);
}

async function bootstrap() {
  try {
    const [health, session, graphsData] = await Promise.all([
      apiGet("/api/v2/health"),
      apiGet("/api/v2/session"),
      apiGet("/api/v2/graphs"),
    ]);
    state.mode = health.mode || "wiki";
    state.workspaceRoot = health.workspaceRoot || "";
    state.token = session.token || "";
    state.graphs = graphsData.graphs || [];

    const modeBadge = $("mode-badge");
    modeBadge.textContent = state.mode === "wiki" ? "위키" : "읽기 전용";
    modeBadge.classList.toggle("readonly", state.mode !== "wiki");
    $("workspace-root").textContent = state.workspaceRoot.split(/[\\/]/).filter(Boolean).pop() || state.workspaceRoot;
    $("workspace-root").title = state.workspaceRoot;
    $("health-pill").textContent = "연결됨";
    $("health-pill").classList.add("ok");

    const hasIngest = state.graphs.some((g) => g.id === "wiki_ingest");
    $("tab-ingest").disabled = !hasIngest;
    $("runs-section").classList.toggle("hidden", !hasIngest);

    await Promise.all([
      refreshFiles(),
      refreshConversations(),
      refreshRetrievalStatus(),
      refreshGraph(),
      refreshLatestLint(),
      hasIngest ? refreshRuns() : Promise.resolve(),
      hasIngest ? refreshRawBoard() : Promise.resolve(),
    ]);
    updatePromoteButtonVisibility();
  } catch (err) {
    $("health-pill").textContent = `연결 실패: ${err.message}`;
    $("health-pill").classList.remove("ok");
    $("health-pill").classList.add("error");
  }
}

/* ---------- Event Listeners ---------- */

$("tab-chat").addEventListener("click", () => switchTab("chat"));
$("tab-ingest").addEventListener("click", () => {
  if (!$("tab-ingest").disabled) switchTab("ingest");
});
$("file-filter").addEventListener("input", renderFileList);
$("refresh-files-btn").addEventListener("click", refreshFiles);
$("refresh-runs-btn").addEventListener("click", refreshRuns);

$("new-chat-btn").addEventListener("click", () => {
  state.activeConversationId = null;
  updatePromoteButtonVisibility();
  renderConversationList();
  switchTab("chat");
  renderChatOpening();
  $("stream-status").classList.add("hidden");
  $("chat-input").focus();
  renderReceiptsInspector([]);
});

$("chat-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const input = $("chat-input");
  const query = input.value.trim();
  if (!query || state.activeAbort) return;
  input.value = "";
  sendChatMessage(query);
});

$("chat-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing && e.keyCode !== 229) {
    e.preventDefault();
    $("chat-form").requestSubmit();
  }
});

$("stop-chat-btn").addEventListener("click", () => {
  if (state.activeAbort) {
    state.activeAbort.abort();
  }
});

$("start-ingest-btn").addEventListener("click", startIngest);
$("approve-ingest-btn").addEventListener("click", () => resumeIngest("approve"));
$("reject-ingest-btn").addEventListener("click", () => resumeIngest("reject"));

$("inspector-tab-doc").addEventListener("click", () => switchInspectorTab("doc"));
$("inspector-tab-graph").addEventListener("click", () => switchInspectorTab("graph"));
$("inspector-tab-lint").addEventListener("click", () => switchInspectorTab("lint"));
$("run-lint-btn").addEventListener("click", runWikiLint);
$("graph-focus-toggle").addEventListener("click", () => {
  state.graphFocusOnly = !state.graphFocusOnly;
  renderGraphPanel();
});
$("refresh-graph-btn").addEventListener("click", refreshGraph);
$("refresh-board-btn").addEventListener("click", refreshRawBoard);
$("promote-chat-btn").addEventListener("click", promoteActiveConversation);
$("copy-diag-btn").addEventListener("click", copyDiagnostics);

for (const btn of document.querySelectorAll(".filter-btn")) {
  btn.addEventListener("click", () => {
    state.boardFilter = btn.dataset.filter || "all";
    for (const other of document.querySelectorAll(".filter-btn")) {
      other.classList.toggle("active", other === btn);
    }
    renderRawSourceChecklist();
  });
}

$("brand-replay").addEventListener("click", () => globalThis.DocTologyIntro?.replay?.());
$("doc-read-btn").addEventListener("click", () => setReaderMode(false));
$("doc-raw-btn").addEventListener("click", () => setReaderMode(true));
renderChatOpening();
bootstrap();
