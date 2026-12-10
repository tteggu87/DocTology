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
  activeReadPaths: [],
  graphFocusOnly: true,
  retrievalStatus: null,
  health: null,
  llmConfig: null,
  llmModels: [],
  reasoningEffort: "",
  latestLint: null,
  activeConversationId: null,
  activeRun: null,
  activeAbort: null,
  activeDocPath: null,
};

const $ = (id) => document.getElementById(id);

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function actionButton(text, onClick, className = "btn-sm") {
  const button = element("button", text, className);
  button.type = "button";
  button.addEventListener("click", onClick);
  return button;
}

function reportError(err) {
  showToast(err.message, "error");
}

let toastTimer;
function showToast(message, tone = "info") {
  const toast = $("toast");
  clearTimeout(toastTimer);
  toast.textContent = message;
  toast.dataset.tone = tone;
  toast.classList.remove("hidden");
  toastTimer = setTimeout(() => toast.classList.add("hidden"), tone === "error" ? 7000 : 3500);
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    showToast("복사했습니다.");
  } catch {
    const field = $("copy-fallback-text");
    field.value = text;
    $("copy-fallback-dialog").showModal();
    field.focus();
    field.select();
  }
}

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

const collapsedFolders = new Set();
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

  const folders = new Map();
  for (const file of filtered) {
    const segments = file.path.split("/");
    const depth = Math.min(segments.length - 1, segments[0] === "wiki" ? 2 : 1);
    const group = segments.slice(0, depth).join("/") || "작업 공간";
    if (!folders.has(group)) folders.set(group, []);
    folders.get(group).push({ file, name: segments.slice(depth).join("/") });
  }
  for (const [group, entries] of folders) {
    const row = element("li");
    const details = element("details", null, "folder-group");
    details.open = Boolean(filter) || !collapsedFolders.has(group);
    details.addEventListener("toggle", () => {
      if (filter || !details.isConnected || $("file-filter").value.trim()) return;
      if (details.open) collapsedFolders.delete(group);
      else collapsedFolders.add(group);
    });
    const summary = element("summary", group);
    summary.append(element("span", entries.length, "count"));
    const files = element("ul", null, "folder-files");
    for (const { file, name } of entries) {
      const li = document.createElement("li");
      const btn = actionButton(name, () => openDocument(file.path), "item-btn");
      btn.classList.toggle("active", state.activeDocPath === file.path);
      btn.title = file.path;
      li.appendChild(btn);
      files.append(li);
    }
    details.append(summary, files);
    row.append(details);
    listEl.append(row);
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
      showToast(res.body.error || `건강 점검 실패 (${res.status})`, "error");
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
    readPaths: state.activeReadPaths,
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
function renderRelations(relations) {
  const container = $("doc-relations");
  container.replaceChildren();
  for (const [key, label] of [["rawSources", "원문"], ["outgoing", "이 문서가 참조"], ["incoming", "이 문서를 참조"]]) {
    const items = relations?.[key];
    if (!items?.length) continue;
    const row = element("div", null, "relation-row");
    row.append(element("strong", label));
    for (const item of items) {
      const button = actionButton(item.title || item.path, () => openDocument(item.path), "relation-chip");
      button.title = item.path;
      row.append(button);
    }
    container.append(row);
  }
}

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
  renderRelations(null);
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
    renderRelations(doc.relations);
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

function renderReceiptsInspector(receipts, paths = []) {
  const panel = $("receipts-panel");
  const list = $("receipt-list");
  clearElement(list);
  state.activeCitedPaths = [...new Set((receipts || []).map(r => r.path).filter(Boolean))];
  state.activeReadPaths = [...new Set([...paths, ...state.activeCitedPaths])];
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
    li.className = "conversation-row";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "item-btn" + (state.activeConversationId === conv.id ? " active" : "");
    btn.textContent = conv.title || conv.id;
    btn.addEventListener("click", () => loadConversation(conv.id));
    const remove = actionButton("×", () => confirmDelete(conv), "conversation-delete");
    remove.setAttribute("aria-label", (conv.title || conv.id) + " 대화 삭제");
    li.append(btn, remove);
    list.appendChild(li);
  }
}

let deleteTarget;
const deleting = new Set();
function confirmDelete(conv) {
  if (deleting.has(conv.id)) return;
  deleteTarget = conv.id;
  $("delete-description").textContent = "대화 기록을 영구 삭제합니다. " + (conv.title || conv.id);
  $("delete-dialog").returnValue = "";
  $("delete-dialog").showModal();
}

async function deleteConversation(id) {
  deleting.add(id);
  try {
    const res = await apiPost(`/api/v2/conversations/${encodeURIComponent(id)}/delete`, {});
    if (!res.ok || !res.body.deleted) throw new Error(res.body.error || "대화 삭제 실패");
    if (id === state.activeConversationId) newConversation();
    state.conversations = state.conversations.filter(conv => conv.id !== id);
    renderConversationList();
    showToast("대화를 삭제했습니다.");
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    deleting.delete(id);
  }
}

function updateChatJump() {
  const chat = $("chat-messages");
  const max = chat.scrollHeight - chat.clientHeight;
  $("chat-jump-controls").classList.toggle("hidden", !chat.clientHeight || max <= 1);
  $("chat-jump-top").disabled = chat.scrollTop <= 1;
  $("chat-jump-bottom").disabled = chat.scrollTop >= max - 1;
}

function jumpChat(bottom) {
  const chat = $("chat-messages");
  chat.scrollTo({ top: bottom ? chat.scrollHeight : 0,
    behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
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

function appendMessageElement(role, content, receipts = [], warnings = [], readPaths = []) {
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
  const evidence = { content, receipts, readPaths };
  function selectAnswer() {
    const previous = container.querySelector(".msg-focused");
    previous?.classList.remove("msg-focused");
    previous?.removeAttribute("aria-current");
    box.classList.add("msg-focused");
    box.setAttribute("aria-current", "true");
    const linked = [...bodyEl.querySelectorAll(".md-inline-link")].map(link => link.title);
    renderReceiptsInspector(evidence.receipts, [...evidence.readPaths, ...linked]);
  }
  if (role === "assistant") {
    box.tabIndex = 0;
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "답변 근거 선택");
    box.addEventListener("click", selectAnswer);
    box.addEventListener("keydown", event => {
      if (event.target === box && event.key === "Enter") {
        event.preventDefault();
        selectAnswer();
      }
    });
    roleEl.append(actionButton("복사", () => copyText(evidence.content), "btn-sm answer-copy"));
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
  return { box, bodyEl, evidence, selectAnswer };
}

let chatRequest = 0;
async function loadConversation(convId) {
  const request = ++chatRequest;
  state.activeAbort?.abort();
  try {
    const conv = await apiGet(`/api/v2/conversations/${encodeURIComponent(convId)}`);
    if (request !== chatRequest || !state.conversations.some(item => item.id === convId)) return;
    state.activeConversationId = conv.id;
    updatePromoteButtonVisibility();
    renderConversationList();
    const container = $("chat-messages");
    clearElement(container);
    switchTab("chat");
    $("stream-status").classList.add("hidden");
    let lastAnswer;
    for (const m of conv.messages || []) {
      const message = appendMessageElement(m.role, m.content, m.receipts, m.warnings, m.readPaths);
      if (m.role === "assistant") lastAnswer = message;
    }
    if (lastAnswer) lastAnswer.selectAnswer();
    else renderReceiptsInspector([]);
  } catch (err) {
    if (request === chatRequest) showToast("대화를 열 수 없습니다 · " + err.message, "error");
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

async function* readEvents(response) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let ended = false;
  try {
    while (!ended) {
      const { value, done } = await reader.read();
      ended = done;
      buffer += decoder.decode(value, { stream: !done });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = done ? "" : frames.pop();
      for (const frame of frames) {
        let eventType = "message";
        const data = [];
        for (const line of frame.split(/\r?\n/)) {
          if (line.startsWith("event:")) eventType = line.slice(6).trim();
          if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
        }
        if (data.length) yield { eventType, payload: JSON.parse(data.join("\n")) };
      }
    }
  } finally {
    if (!ended) await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function sendChatMessage(query) {
  if (!query.trim() || state.activeAbort) return;

  const request = ++chatRequest;
  appendMessageElement("user", query);
  const assistantUi = appendMessageElement("assistant", "검색 및 검증 중...");

  assistantUi.evidence.content = "";
  assistantUi.selectAnswer();
  const statusBar = $("stream-status");
  clearElement($("node-pills"));
  statusBar.classList.remove("hidden");
  $("send-chat-btn").disabled = true;
  $("stop-chat-btn").classList.remove("hidden");

  const controller = new AbortController();
  state.activeAbort = controller;

  let completed = false;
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
        reasoningEffort: state.reasoningEffort,
        expectedRoot: state.workspaceRoot,
      }),
      signal: controller.signal,
    });

    if (!resp.ok || !resp.body) {
      const errBody = await resp.json().catch(() => ({}));
      throw new Error(errBody.error || `HTTP ${resp.status}`);
    }

    for await (const { eventType, payload } of readEvents(resp)) {
      if (request !== chatRequest) return;
      if (eventType === "node_start" && payload.node) {
        updateNodePill(payload.node, "running");
      } else if (eventType === "node_end" && payload.node) {
        updateNodePill(payload.node, "done");
      } else if (eventType === "token" && payload.text) {
        accumulated += payload.text;
        assistantUi.evidence.content = accumulated;
        assistantUi.bodyEl.textContent = accumulated;
      } else if (eventType === "tool_call" && payload.tool === "read_document" && payload.path) {
        assistantUi.evidence.readPaths.push(payload.path);
      } else if (eventType === "citations") {
        invalidated = payload.invalidated || [];
      } else if (eventType === "error") {
        throw new Error(payload.error || "응답 생성 실패");
      } else if (eventType === "done") {
        completed = true;
        state.activeConversationId = payload.conversationId || state.activeConversationId;
        verifiedReceipts = payload.verifiedCitations || [];
        retrievalUsage = payload.retrievalUsage || null;
        warnings = payload.warnings || [];
      }
    }
    if (!completed) throw new Error("답변 연결이 완료 전에 종료되었습니다.");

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
    assistantUi.evidence.receipts = verifiedReceipts;
    if (assistantUi.box.classList.contains("msg-focused")) assistantUi.selectAnswer();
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
    await refreshConversations().catch(reportError);
    updatePromoteButtonVisibility();
  } catch (err) {
    if (request !== chatRequest) return;
    if (err.name === "AbortError") {
      assistantUi.bodyEl.textContent = accumulated || "(스트리밍이 사용자에 의해 중지되었습니다.)";
    } else {
      assistantUi.bodyEl.textContent = accumulated || err.message;
      showToast(err.message, "error");
    }
  } finally {
    if (!assistantUi.evidence.content) assistantUi.evidence.content = assistantUi.bodyEl.textContent;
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
  if (state.activeRun?.run_id !== runState.run_id) $("review-feedback").value = "";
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
  if (runState.status === "interrupted") {
    reviewCard.classList.remove("hidden");
    $("review-reason-badge").textContent = runState.interrupt?.reason || "review_required";
    const summary = runState.interrupt?.summary || {};
    $("review-summary").textContent =
      `원본 ${summary.sourceCount || 0}개 · 단위 ${summary.unitCount || 0}개 · 대상 페이지 ${(summary.targetPaths || []).join(", ") || "없음"}`;

    const conflictWrap = $("review-conflicts");
    clearElement(conflictWrap);
    for (const c of runState.interrupt?.conflicts || []) {
      const item = document.createElement("div");
      item.className = "conflict-item";
      item.textContent = `충돌 대상: ${c.targetPath} (원본: ${(c.sources || []).join(", ")})`;
      conflictWrap.appendChild(item);
    }
    loadDrafts(runState);
  } else {
    reviewCard.classList.add("hidden");
  }
}

async function loadDrafts(run) {
  const host = $("review-drafts");
  host.textContent = "초안을 불러오는 중…";
  try {
    const data = await apiGet(`/api/v2/ingest/runs/${encodeURIComponent(run.run_id)}/drafts`);
    if (state.activeRun !== run) return;
    host.replaceChildren();
    for (const draft of data.drafts || []) {
      const details = element("details", null, "draft-review");
      const title = element("summary", draft.targetPath);
      title.append(element("span", draft.exists ? "수정" : "신규", "count"));
      const diff = element("pre", null, "draft-diff");
      const full = element("pre", draft.draftContent, "draft-full");
      full.hidden = true;
      for (const line of draft.diffLines || []) {
        const cls = /^(?:@@|--- |\+\+\+ )/.test(line) ? "diff-hunk"
          : line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-del" : "";
        diff.append(element("span", line + "\n", cls));
      }
      if (!diff.childNodes.length) diff.textContent = "변경된 줄이 없습니다.";
      const toggle = actionButton("초안 전체 보기", () => {
        full.hidden = !full.hidden;
        diff.hidden = !full.hidden;
        toggle.textContent = full.hidden ? "초안 전체 보기" : "변경 내역 보기";
        toggle.setAttribute("aria-pressed", String(!full.hidden));
      });
      toggle.setAttribute("aria-pressed", "false");
      details.append(title, toggle, diff, full);
      host.append(details);
    }
    if (!host.childNodes.length) host.textContent = "표시할 초안이 없습니다.";
  } catch (err) {
    if (state.activeRun !== run) return;
    host.replaceChildren(element("p", "초안을 열 수 없습니다 · " + err.message),
      actionButton("초안 다시 확인", () => loadDrafts(run)));
  }
}

const ingestStages = {
  preflight_and_plan: "원문 확인", plan_units: "단위 계획", draft_units: "초안 작성",
  reconcile_conflicts: "충돌 확인", review_gate: "검토 준비", single_writer_apply: "위키 반영",
  run_loop_gates: "검증", repair_node: "수정", seal_and_certify: "인증"
};

async function ingestWithProgress(payload, strip) {
  const resp = await fetch("/api/v2/ingest/start/stream", {
    method: "POST",
    headers: { Accept: "text/event-stream", "Content-Type": "application/json", "X-Studio-Token": state.token },
    body: JSON.stringify({ ...payload, expectedRoot: state.workspaceRoot })
  });
  if ([404, 405, 406, 415, 501].includes(resp.status)) {
    strip.textContent = "인제스트 실행 중…";
    const result = await apiPost("/api/v2/ingest/start", payload);
    if (result.body.run_id) return result.body;
    throw new Error(result.body.error || `실행 실패 (${result.status})`);
  }
  if (!resp.ok || !resp.headers.get("Content-Type")?.includes("text/event-stream")) {
    const data = await resp.json().catch(() => ({}));
    if (data.run_id) return data;
    throw new Error(data.error || `진행 응답을 읽을 수 없습니다 (${resp.status})`);
  }
  let drafted = 0;
  let failure = "";
  for await (const { eventType, payload: event } of readEvents(resp)) {
    if (eventType === "node_start" || eventType === "node_end") {
      strip.textContent = (ingestStages[event.node] || event.node) + (eventType === "node_end" ? " 완료" : " 진행 중…");
    } else if (eventType === "unit_drafted") {
      strip.textContent = `초안 ${++drafted}개 작성 · ${event.targetPath || event.unitId || ""}`;
    } else if (eventType === "interrupted" || eventType === "interrupt") {
      strip.textContent = "초안 검토 대기 중";
    } else if (eventType === "error") {
      failure = event.error || event.errors?.join(" · ") || "인제스트 실패";
      strip.textContent = failure;
    } else if (eventType === "done") {
      const record = event.run || event;
      const run = record.state || record;
      if (run.run_id) return run;
    }
  }
  throw new Error(failure || "진행 연결이 종료되었습니다. 실행 기록을 확인하세요.");
}

async function startIngest() {
  const checked = Array.from($("raw-source-list").querySelectorAll("input:checked")).map((el) => el.value);
  if (!checked.length) {
    showToast("인제스트할 원본 소스를 하나 이상 선택하세요.");
    return;
  }
  $("start-ingest-btn").disabled = true;
  const strip = $("ingest-stream-status");
  strip.textContent = "인제스트 시작 중…";
  strip.classList.remove("hidden");
  try {
    const run = await ingestWithProgress({
      sourcePaths: checked,
      requireReview: $("require-review-checkbox").checked,
      model: $("model-input").value.trim(),
      reasoningEffort: state.reasoningEffort,
    }, strip);
    renderIngestState(run);
    await Promise.all([refreshRuns(), refreshFiles(), refreshRawBoard()]);
  } catch (err) {
    showToast(err.message, "error");
    await refreshRuns().catch(() => {});
  } finally {
    strip.classList.add("hidden");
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
      reasoningEffort: state.reasoningEffort,
    });
    if (res.body && res.body.run_id) {
      $("review-feedback").value = "";
      renderIngestState(res.body);
      await Promise.all([refreshRuns(), refreshFiles(), refreshRawBoard()]);
    } else {
      showToast(res.body.error || `재개 요청 실패 (${res.status})`, "error");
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

async function uploadRawFile() {
  const input = $("raw-file-upload");
  const file = input.files[0];
  input.value = "";
  if (!file || state.mode !== "wiki") return;
  const button = $("upload-raw-btn");
  button.disabled = true;
  try {
    if (!/\.(md|markdown)$/i.test(file.name)) throw new Error("Markdown 파일을 선택하세요.");
    if (file.size > 2000000) throw new Error("2 MB 이하의 Markdown 파일을 선택하세요.");
    const res = await apiPost("/api/v2/files/upload", { name: file.name, content: await file.text() });
    if (!res.ok || !res.body.path) throw new Error(res.body.error || "업로드 실패");
    showToast("자료 업로드 완료 · " + res.body.path);
    await Promise.all([refreshFiles(), refreshRawBoard()]);
  } catch (err) {
    showToast(err.message, "error");
  } finally {
    button.disabled = false;
  }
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
      showToast("원문 저장 완료 · " + res.body.path);
    } else {
      showToast(res.body.error || `원문 저장 실패 (${res.status})`, "error");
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
    llm: state.health?.llm,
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
  await copyText(JSON.stringify(snapshot, null, 2));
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

function renderDiagnostics() {
  const host = $("status-details");
  host.replaceChildren();
  const retrieval = state.retrievalStatus;
  const onnx = retrieval?.onnx;
  const llm = state.health?.llm;
  const yesNo = value => value == null ? "확인되지 않음" : value ? "예" : "아니요";
  function section(title, rows) {
    const list = element("dl");
    for (const [name, value] of rows) {
      list.append(element("dt", name), element("dd", value ?? "확인되지 않음"));
    }
    host.append(element("h3", title), list);
  }
  section("SQLite", [
    ["인덱스 상태", retrieval?.sqlite?.state], ["문서 수", retrieval?.inventoryDocs],
    ["전문 검색 가능", yesNo(retrieval?.sqlite?.fts)],
    ...(retrieval?.sqlite?.indexes || []).map(i => [i.name, `${i.state} · ${i.rows}행`])
  ]);
  section("ONNX 및 벡터", [
    ["검색 상태", onnx?.state], ["패키지 준비", yesNo(onnx?.packages?.allReady)],
    ["모델 파일 확인", yesNo(onnx?.modelPresent)], ["저장 벡터", onnx?.vectorsRows ?? onnx?.vectors],
    ...(onnx?.reason ? [["상세", onnx.reason]] : [])
  ]);
  section("언어 모델", [
    ["공급자", llm?.provider], ["기본 모델", llm?.defaultModel],
    ["엔드포인트", llm?.baseUrl], ["설정 완료", yesNo(llm?.configured)]
  ]);
}

async function refreshDiagnostics() {
  const btn = $("refresh-status-btn");
  btn.disabled = true;
  btn.textContent = "확인 중…";
  try {
    const [health, retrieval] = await Promise.allSettled([apiGet("/api/v2/health"), apiGet("/api/v2/retrieval/status")]);
    state.health = health.value;
    state.retrievalStatus = retrieval.value;
    if (retrieval.value) renderRetrievalStatusBadge(retrieval.value);
    else $("retrieval-badge").textContent = "검색 상태 확인 실패";
    renderDiagnostics();
    for (const result of [health, retrieval]) {
      if (result.status === "rejected") $("status-details").append(element("p", result.reason.message, "warning-chip"));
    }
  } finally {
    btn.disabled = false;
    btn.textContent = "상태 다시 확인";
  }
}

/* ---------- LLM settings and model discovery ---------- */

let settingsDraft = null;
let catalogRevision = 0;
let composerEdited = false;
let catalogStatus = "모델 목록을 확인하는 중…";

function setModelOptions(select, models, id) {
  select.replaceChildren(new Option("직접 입력", ""), ...models.map(model => new Option(model.id, model.id)));
  select.value = models.some(model => model.id === id) ? id : "";
}

function setEffortOptions(select, model, preferred) {
  const unsupported = model?.supportsReasoningEffort === false;
  const levels = unsupported ? [] : (model?.reasoningEfforts || []);
  select.replaceChildren(new Option(unsupported ? "미지원" : "기본", ""),
    ...levels.map(level => new Option(level, level)));
  // Keep the saved preference available while its model's catalog is offline.
  if (!model && preferred) select.add(new Option(preferred, preferred));
  select.disabled = !levels.length;
  select.value = Array.from(select.options).some(option => option.value === preferred) ? preferred : "";
  return select.value;
}

function renderComposerModel(preferred, editing = false) {
  const input = $("model-input");
  const id = input.value.trim();
  const select = $("model-select");
  const model = state.llmModels.find(item => item.id === id);
  select.value = model ? id : "";
  input.hidden = Boolean(model) && !editing;
  state.reasoningEffort = setEffortOptions($("reasoning-effort-select"), model, preferred);
}

function updateComposerCatalog(preferred) {
  setModelOptions($("model-select"), state.llmModels, $("model-input").value.trim());
  renderComposerModel(preferred, document.activeElement === $("model-input"));
}

function modelCount(models) {
  if (!models.length) return "인식된 모델이 없습니다. 모델 ID를 직접 입력하세요.";
  const reasoningCount = models.filter(model => model.supportsReasoningEffort !== false && model.reasoningEfforts?.length).length;
  return `${models.length}개 모델 인식됨 · 추론 레벨 지원 ${reasoningCount}개`;
}

async function refreshModelCatalog() {
  const revision = ++catalogRevision;
  try {
    const data = await apiGet("/api/v2/llm/models");
    if (revision !== catalogRevision) return;
    state.llmModels = data.models || [];
    catalogStatus = modelCount(state.llmModels);
    updateComposerCatalog(state.reasoningEffort);
  } catch (err) {
    if (revision !== catalogRevision) return;
    catalogStatus = "모델 목록을 불러오지 못했습니다 · " + err.message;
  }
  if (settingsDraft?.usesSavedCatalog) {
    settingsDraft.models = state.llmModels;
    renderDraftCatalog(catalogStatus);
  }
}

async function loadLlmSettings() {
  try {
    state.llmConfig = await apiGet("/api/v2/llm/config");
    if (!composerEdited) {
      $("model-input").value = state.llmConfig.defaultModel || "";
      updateComposerCatalog(state.llmConfig.defaultReasoningEffort || "");
    }
  } catch {
    // Manual model entry remains available when the config service is offline.
  } finally {
    $("llm-settings-btn").disabled = false;
    $("status-llm-settings-btn").disabled = false;
  }
  void refreshModelCatalog();
}

function renderDraftModel(preferred) {
  const id = $("llm-custom-model").value.trim();
  const model = settingsDraft.models.find(item => item.id === id);
  setEffortOptions($("llm-default-effort"), model, preferred);
  const facts = [];
  if (model?.ownedBy) facts.push("제공자 " + model.ownedBy);
  if (model?.contextLength) facts.push("컨텍스트 " + model.contextLength.toLocaleString("ko-KR") + " 토큰");
  if (model?.supportsReasoningEffort === false) facts.push("추론 레벨 미지원");
  else if (model?.reasoningEfforts?.length) facts.push("추론 레벨 " + model.reasoningEfforts.join(", "));
  $("llm-model-capabilities").textContent = facts.join(" · ");
}

function renderDraftCatalog(status, preferred = $("llm-default-effort").value) {
  const select = $("llm-default-model");
  setModelOptions(select, settingsDraft.models, $("llm-custom-model").value.trim());
  $("llm-custom-model").hidden = Boolean(select.value);
  $("llm-models-status").textContent = status;
  delete $("llm-models-status").dataset.tone;
  renderDraftModel(preferred);
}

function endpointOrigin(url) {
  try {
    return new URL(url).origin;
  } catch {
    return "";
  }
}

function renderKeyStatus() {
  const config = state.llmConfig;
  const clearing = $("llm-clear-key").checked;
  const target = endpointOrigin($("llm-base-url").value);
  const canReuse = config?.hasApiKey && target && target !== endpointOrigin(config.baseUrl)
    && !clearing && !$("llm-api-key").value;
  $("llm-reuse-label").hidden = !canReuse;
  if (!canReuse) $("llm-reuse-key").checked = false;
  $("llm-api-key").disabled = clearing;
  $("llm-key-status").textContent = clearing ? "저장 시 키가 삭제됩니다."
    : $("llm-api-key").value ? "저장 시 새 키를 적용합니다."
    : canReuse && !$("llm-reuse-key").checked ? "새 엔드포인트 연결을 키 없이 확인합니다."
    : config?.hasApiKey ? `저장된 키 유지됨 (${config.apiKeyPreview || "••••"})`
    : "키 없음 (로컬 프록시는 비워둬도 됨)";
}

function syncPreset() {
  const preset = $("llm-preset-select");
  const url = $("llm-base-url").value.trim().replace(/\/+$/, "");
  preset.value = Array.from(preset.options).some(option => option.value === url) ? url : "";
}

async function openLlmSettings() {
  if (!state.llmConfig) {
    try {
      state.llmConfig = await apiGet("/api/v2/llm/config");
    } catch (err) {
      if ($("status-dialog").open) $("status-dialog").close();
      showToast("저장된 API 설정을 읽을 수 없습니다 · " + err.message, "error");
      return;
    }
  }
  if ($("llm-settings-dialog").open) return;
  if ($("status-dialog").open) $("status-dialog").close();
  const config = state.llmConfig;
  $("llm-settings-form").reset();
  settingsDraft = { models: state.llmModels, usesSavedCatalog: true, revision: 0 };
  $("llm-base-url").value = config?.baseUrl || "";
  syncPreset();
  $("llm-clear-key").disabled = !config?.hasApiKey;
  renderKeyStatus();
  $("llm-custom-model").value = config?.defaultModel || "";
  renderDraftCatalog(catalogStatus, config?.defaultReasoningEffort || "");
  $("llm-save-status").textContent = "";
  $("llm-fetch-models-btn").disabled = false;
  $("llm-settings-dialog").showModal();
}

function invalidateDraftCatalog() {
  settingsDraft.revision++;
  settingsDraft.usesSavedCatalog = false;
  settingsDraft.models = [];
  $("llm-fetch-models-btn").disabled = false;
  renderDraftCatalog("연결 정보를 바꿨습니다. 모델을 다시 불러오세요.", "");
}

function draftConnection() {
  const clearApiKey = $("llm-clear-key").checked || (!$("llm-reuse-label").hidden && !$("llm-reuse-key").checked);
  return { baseUrl: $("llm-base-url").value.trim(), apiKey: clearApiKey ? "" : $("llm-api-key").value.trim(), clearApiKey };
}

async function probeModels() {
  if (!$("llm-base-url").reportValidity()) return;
  const draft = settingsDraft;
  const revision = ++draft.revision;
  draft.usesSavedCatalog = false;
  $("llm-fetch-models-btn").disabled = true;
  $("llm-models-status").textContent = "모델 목록을 확인하는 중…";
  delete $("llm-models-status").dataset.tone;
  try {
    const result = await apiPost("/api/v2/llm/models", draftConnection());
    if (settingsDraft !== draft || draft.revision !== revision) return;
    if (!result.ok || !result.body.ok) throw new Error(result.body.error || `HTTP ${result.status}`);
    draft.models = result.body.models || [];
    renderDraftCatalog(modelCount(draft.models));
  } catch (err) {
    if (settingsDraft !== draft || draft.revision !== revision) return;
    draft.models = [];
    renderDraftCatalog("연결 확인 실패 · " + err.message);
    $("llm-models-status").dataset.tone = "error";
  } finally {
    if (settingsDraft === draft && draft.revision === revision) $("llm-fetch-models-btn").disabled = false;
  }
}

async function saveLlmSettings(event) {
  event.preventDefault();
  if ($("llm-save-btn").disabled) return;
  if (!$("llm-reuse-label").hidden && !$("llm-reuse-key").checked) {
    $("llm-save-status").textContent = "새 키를 입력하거나 저장된 키를 삭제할지 새 엔드포인트에 사용할지 선택하세요.";
    $("llm-api-key").focus();
    return;
  }
  const draft = settingsDraft;
  const payload = { ...draftConnection(), defaultModel: $("llm-custom-model").value.trim(),
    defaultReasoningEffort: $("llm-default-effort").value, persist: true };
  $("llm-settings-fields").disabled = true;
  $("llm-settings-cancel").disabled = true;
  $("llm-save-btn").disabled = true;
  $("llm-save-status").textContent = "저장 중…";
  try {
    const result = await apiPost("/api/v2/llm/config", payload);
    if (!result.ok) throw new Error(result.body.error || `HTTP ${result.status}`);
    ++catalogRevision;
    state.llmConfig = result.body;
    state.llmModels = draft.models;
    catalogStatus = modelCount(draft.models);
    $("model-input").value = result.body.defaultModel || "";
    updateComposerCatalog(result.body.defaultReasoningEffort || "");
    $("llm-settings-dialog").close();
    showToast("LLM API 설정을 저장했습니다.");
    if (!draft.models.length) void refreshModelCatalog();
    void refreshDiagnostics();
  } catch (err) {
    $("llm-save-status").textContent = "저장 실패 · " + err.message;
  } finally {
    $("llm-settings-fields").disabled = false;
    $("llm-settings-cancel").disabled = false;
    $("llm-save-btn").disabled = false;
  }
}

async function bootstrap() {
  $("llm-settings-btn").disabled = true;
  $("status-llm-settings-btn").disabled = true;
  void loadLlmSettings();
  try {
    const [health, session, graphsData] = await Promise.all([
      apiGet("/api/v2/health"),
      apiGet("/api/v2/session"),
      apiGet("/api/v2/graphs"),
    ]);
    state.health = health;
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
    $("upload-raw-btn").disabled = state.mode !== "wiki";
    $("upload-raw-btn").hidden = state.mode !== "wiki";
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
$("refresh-files-btn").addEventListener("click", () => refreshFiles().catch(reportError));
$("refresh-runs-btn").addEventListener("click", () => refreshRuns().catch(reportError));

function newConversation() {
  ++chatRequest;
  state.activeAbort?.abort();
  state.activeConversationId = null;
  updatePromoteButtonVisibility();
  renderConversationList();
  switchTab("chat");
  renderChatOpening();
  $("stream-status").classList.add("hidden");
  $("chat-input").focus();
  renderReceiptsInspector([]);
}
$("new-chat-btn").addEventListener("click", newConversation);
$("delete-dialog").addEventListener("close", () => {
  if ($("delete-dialog").returnValue === "delete") deleteConversation(deleteTarget);
});
$("upload-raw-btn").addEventListener("click", () => $("raw-file-upload").click());
$("raw-file-upload").addEventListener("change", uploadRawFile);
$("retrieval-badge").addEventListener("click", () => {
  renderDiagnostics();
  $("status-dialog").showModal();
  refreshDiagnostics();
});
$("refresh-status-btn").addEventListener("click", refreshDiagnostics);
$("llm-settings-btn").addEventListener("click", openLlmSettings);
$("status-llm-settings-btn").addEventListener("click", openLlmSettings);
$("llm-settings-form").addEventListener("submit", saveLlmSettings);
$("llm-settings-cancel").addEventListener("click", () => $("llm-settings-dialog").close());
$("llm-settings-dialog").addEventListener("close", () => {
  if ($("llm-settings-dialog").open) return;
  settingsDraft = null;
  $("llm-api-key").value = "";
});
$("llm-preset-select").addEventListener("change", event => {
  if (event.target.value) {
    $("llm-base-url").value = event.target.value;
    $("llm-base-url").dispatchEvent(new Event("input"));
  } else {
    $("llm-base-url").focus();
    $("llm-base-url").select();
  }
});
$("llm-base-url").addEventListener("input", () => {
  syncPreset();
  $("llm-reuse-key").checked = false;
  renderKeyStatus();
  invalidateDraftCatalog();
});
$("llm-reuse-key").addEventListener("change", () => {
  renderKeyStatus();
  invalidateDraftCatalog();
});
$("llm-clear-key").addEventListener("change", () => {
  if ($("llm-clear-key").checked) $("llm-api-key").value = "";
  renderKeyStatus();
  invalidateDraftCatalog();
});
$("llm-api-key").addEventListener("input", () => {
  renderKeyStatus();
  invalidateDraftCatalog();
});
$("llm-fetch-models-btn").addEventListener("click", probeModels);
$("llm-default-model").addEventListener("change", event => {
  const input = $("llm-custom-model");
  input.value = event.target.value;
  input.hidden = Boolean(input.value);
  renderDraftModel("");
  if (!input.hidden) input.focus();
});
$("llm-custom-model").addEventListener("input", () => renderDraftModel(""));
$("model-select").addEventListener("change", event => {
  composerEdited = true;
  $("model-input").value = event.target.value;
  renderComposerModel("");
  if (!$("model-input").hidden) $("model-input").focus();
});
$("model-input").addEventListener("input", () => {
  composerEdited = true;
  renderComposerModel("", true);
});
$("reasoning-effort-select").addEventListener("change", event => {
  state.reasoningEffort = event.target.value;
});

document.addEventListener("keydown", event => {
  const opened = document.querySelector("dialog[open]");
  if (event.key === "Escape" && opened) {
    event.preventDefault();
    if (opened.id !== "llm-settings-dialog" || !$("llm-save-btn").disabled) opened.close("cancel");
  } else if (!opened && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    $("file-filter").focus();
    $("file-filter").select();
  }
});
let jumpFrame = 0;
function scheduleJumpUpdate() {
  if (!jumpFrame) jumpFrame = requestAnimationFrame(() => {
    jumpFrame = 0;
    updateChatJump();
  });
}
$("chat-messages").addEventListener("scroll", scheduleJumpUpdate, { passive: true });
new ResizeObserver(scheduleJumpUpdate).observe($("chat-messages"));
new MutationObserver(scheduleJumpUpdate).observe($("chat-messages"), { childList: true, characterData: true, subtree: true });
$("chat-jump-top").addEventListener("click", () => jumpChat(false));
$("chat-jump-bottom").addEventListener("click", () => jumpChat(true));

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
$("approve-ingest-btn").addEventListener("click", () => resumeIngest("approve").catch(reportError));
$("reject-ingest-btn").addEventListener("click", () => resumeIngest("reject").catch(reportError));

$("inspector-tab-doc").addEventListener("click", () => switchInspectorTab("doc"));
$("inspector-tab-graph").addEventListener("click", () => switchInspectorTab("graph"));
$("inspector-tab-lint").addEventListener("click", () => switchInspectorTab("lint"));
$("run-lint-btn").addEventListener("click", () => runWikiLint().catch(reportError));
$("graph-focus-toggle").addEventListener("click", () => {
  state.graphFocusOnly = !state.graphFocusOnly;
  renderGraphPanel();
});
$("refresh-graph-btn").addEventListener("click", () => refreshGraph().catch(reportError));
$("refresh-board-btn").addEventListener("click", () => refreshRawBoard().catch(reportError));
$("promote-chat-btn").addEventListener("click", () => promoteActiveConversation().catch(reportError));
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
