/**
 * DocTology Studio v2 Frontend
 * Zero-dependency ES module; uses DOM APIs/textContent only to prevent XSS.
 */

import { renderKnowledgeGraph } from "/graph.js";
import { createKnowledgeLoom } from "/loom.js";
import { createPipelineDeck, createTrackerPipelineDeck } from "/pipeline_deck.js";
import { createOutlookController } from "/outlook.js";
import { createTrackerController } from "/tracker.js";
import { createIntakeController } from "/intake.js";
import { createReaderController } from "/reader.js";
import { createChatController } from "/chat.js";
import { createIngestController } from "/ingest.js";
import { setupPanelResizers } from "/layout_resize.js";
import * as markdown from "/markdown.js";
const { renderMarkdownDom } = markdown;

let readerController = null;
let outlookController = null;
let intakeController = null;
let chatController = null;
let ingestController = null;

const state = {
  token: "",
  mode: "wiki",
  workspaceRoot: "",
  graphs: [],
  files: [],
  filePage: null,
  filesLoaded: false,
  conversations: [],
  runs: [],
  rawBoard: { sources: [], summary: { total: 0, certified: 0, needsAttention: 0, progressPct: 0 } },
  boardFilter: "all",
  selectedRaw: new Set(),
  ingestGraph: null,
  knowledgeGraph: { nodes: [], edges: [] },
  citedPaths: [],
  readPaths: [],
  activeScanPaths: new Set(),
  isStreaming: false,
  graphFocusOnly: true,
  retrievalStatus: null,
  health: null,
  llmConfig: null,
  llmModels: [],
  reasoningEffort: "",
  sourceScope: { general: true, email: true, wiki: true, raw: true },
  legacyServer: false,
  latestLint: null,
  lintFilter: "all",
  activeConversationId: null,
  activeRun: null,
  activeAbort: null,
  activeDocPath: null,
  emailStatus: null,
  emailFolders: [],
  emailSelectedFolders: new Set(),
  emailFolderQuery: "",
  emailFolderSort: "tree",
  emailFolderHideEmpty: false,
  emailMessageFilter: "",
  emailOutputRelDirs: {},
  emailQueryTiming: null,
  emailMessages: [],
  emailSelected: new Set(),
  emailOutputRelDir: "",
  emailBusy: false,
  emailInitialized: false,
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

function copyButton(label, getText, className) {
  let timer;
  const button = actionButton(label, async () => {
    if (await copyText(getText(), false)) {
      clearTimeout(timer);
      button.textContent = "✓ 복사됨";
      timer = setTimeout(() => { button.textContent = label; }, 1800);
    }
  }, className);
  return button;
}

function formatAnswerForCopy(content, verifiedReceipts) {
  const paths = new Set(verifiedReceipts.map(receipt => receipt.path).filter(Boolean));
  if (!paths.size) return content;
  const dom = renderMarkdownDom(content, { knownPaths: new Set([...knownPathSet(), ...paths]) });
  const missing = new Map(verifiedReceipts.filter(r => r.path).map(r => [JSON.stringify([r.path, r.anchor]), r]));
  for (const link of dom.querySelectorAll(".md-inline-link")) {
    missing.delete(JSON.stringify([link.title, link.dataset.anchor]));
    missing.delete(JSON.stringify([link.title, null])); // Legacy file-only receipts.
  }
  if (!missing.size) return content;
  const sources = [...missing.values()].map(({ path, anchor }, i) => {
    const target = path.split("/").map(encodeURIComponent).join("/") + (anchor ? "#" + encodeURIComponent(anchor) : "");
    const label = path + (anchor ? "#" + anchor : "");
    return `${i + 1}. [${label.replace(/[\\[\]]/g, "\\$&")}](<${target}>)`;
  });
  return `${content.trimEnd()}\n\n### 참고 출처\n\n${sources.join("\n")}`;
}

function enhanceCodeBlocks(container, source = "", documentMode = false) {
  const blocks = container.querySelectorAll("pre > code");
  if (!blocks.length) return;
  // The renderer currently emits bare code elements. Match its opening and closing fences.
  const lines = source.split(/\r\n?|\n/);
  const start = documentMode && lines[0] === "---" ? lines.indexOf("---", 1) + 1 : 0;
  const languages = [];
  let closing;
  for (let i = start; i < lines.length; i++) {
    const line = lines[i].trim();
    if (closing) {
      if (closing.test(line)) closing = null;
      continue;
    }
    const fence = /^(`{3,}|~{3,})\s*([^\s`~]*)/.exec(line);
    if (fence) {
      languages.push(fence[2]);
      closing = new RegExp("^" + fence[1][0] + "{" + fence[1].length + ",}$");
    }
  }
  blocks.forEach((code, i) => {
    const pre = code.parentElement;
    if (pre.parentElement?.classList.contains("code-block-wrap")) return;
    const language = /(?:^|\s)language-(\S+)/.exec(code.className)?.[1] || languages[i] || "code";
    const wrap = element("div", null, "code-block-wrap");
    const bar = element("div", null, "code-block-bar");
    bar.append(element("span", language), copyButton("복사", () => code.textContent, "btn-sm code-copy"));
    pre.replaceWith(wrap);
    wrap.append(bar, pre);
  });
}

function reportError(err) {
  showToast(err.message, "error");
}

let toastTimer;
function showToast(message, tone = "info") {
  const toast = $("toast");
  const host = document.querySelector("dialog[open]") || document.body;
  if (toast.parentElement !== host) host.append(toast);
  clearTimeout(toastTimer);
  toast.textContent = message;
  toast.dataset.tone = tone;
  toast.classList.remove("hidden");
  toastTimer = setTimeout(() => toast.classList.add("hidden"), tone === "error" ? 7000 : 3500);
}

async function copyText(text, notify = true) {
  try {
    await navigator.clipboard.writeText(text);
    if (notify) showToast("복사했습니다.");
    return true;
  } catch {
    const field = $("copy-fallback-text");
    field.value = text;
    $("copy-fallback-dialog").showModal();
    field.focus();
    field.select();
    return false;
  }
}

async function apiGet(path, timeoutMs = 0, headers = {}) {
  const controller = timeoutMs ? new AbortController() : null;
  const timer = controller && setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(path, { headers: { Accept: "application/json", ...headers }, signal: controller?.signal });
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}));
      throw new Error(body.error || `HTTP ${resp.status}`);
    }
    return await resp.json();
  } catch (err) {
    if (controller?.signal.aborted) throw new Error(`응답 시간 초과 (${path})`);
    throw err;
  } finally {
    if (controller) clearTimeout(timer);
  }
}

async function apiPost(path, payload, includeRoot = true) {
  const resp = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Studio-Token": state.token,
    },
    body: JSON.stringify(includeRoot ? { ...payload, expectedRoot: state.workspaceRoot } : payload),
  });
  const body = await resp.json().catch(() => ({}));
  return { status: resp.status, ok: resp.ok, body, contentType: resp.headers.get("Content-Type") };
}

function clearElement(el) {
  while (el.firstChild) {
    el.removeChild(el.firstChild);
  }
}

function ingestLabel(run) {
  if (run.status === "cancelled") return "중단됨 · 이어서 작업 가능";
  if (run.status === "interrupted") return "검토 대기";
  if (run.status !== "certified") return run.status;
  return run.quarantined_targets?.length ? "부분 반영 · 격리 확인" : "Studio 검증 완료";
}

function setStatusBadge(el, run) {
  const { status } = run;
  el.textContent = ingestLabel(run);
  el.className = "badge";
  if (status === "certified" && run.quarantined_targets?.length) {
    el.classList.add("badge-warn");
  } else if (status === "certified" || status === "completed") {
    el.classList.add("badge-success");
  } else if (status === "interrupted" || status === "cancelled") {
    el.classList.add("badge-warn");
  } else if (status === "failed" || status === "rejected") {
    el.classList.add("badge-danger");
  }
}

/* ---------- Workspace Files & Inspector ---------- */

const collapsedFolders = new Set();
function renderFileList() {
  const { files, total, matched, groupTotals, offset, nextOffset, filter } = state.filePage;
  const listEl = $("file-list");
  $("file-count").textContent = filter ? `${matched}/${total}` : String(total);
  $("file-pager").hidden = !offset && nextOffset == null;
  $("files-prev").disabled = !offset;
  $("files-next").disabled = nextOffset == null;
  $("file-range").textContent = files.length ? `${offset + 1}–${offset + files.length} / ${matched}` : "결과 없음";
  clearElement(listEl);
  listEl.scrollTop = 0;

  if (!files.length) {
    const li = document.createElement("li");
    li.className = "doc-meta";
    li.textContent = "표시할 문서가 없습니다.";
    listEl.appendChild(li);
    return;
  }

  const ROOT_LABELS = { wiki: "위키 (wiki)", raw: "원문 (raw)" };
  const tree = { dirs: new Map(), files: [] };
  for (const file of files) {
    const segments = file.path.split("/");
    let node = tree;
    let prefix = "";
    for (let i = 0; i < segments.length - 1; i++) {
      const seg = segments[i];
      prefix = prefix ? `${prefix}/${seg}` : seg;
      if (!node.dirs.has(seg)) {
        node.dirs.set(seg, { name: seg, path: prefix, dirs: new Map(), files: [] });
      }
      node = node.dirs.get(seg);
    }
    node.files.push(file);
  }

  function countNodeFiles(node) {
    let n = node.files.length;
    for (const sub of node.dirs.values()) n += countNodeFiles(sub);
    return n;
  }

  function renderFileEntry(file) {
    const li = document.createElement("li");
    const btn = actionButton("", () => openDocument(file.path), "item-btn file-leaf-btn");
    const name = file.path.split("/").pop() || file.path;
    btn.append(element("span", name, "file-name"));
    btn.classList.toggle("active", state.activeDocPath === file.path);
    btn.title = file.path;
    li.appendChild(btn);
    return li;
  }

  function renderDirNode(dirNode, depth) {
    const row = element("li");
    const details = element("details", null, depth === 0 ? "folder-group folder-root" : "folder-group folder-sub");
    details.open = Boolean(filter) || !collapsedFolders.has(dirNode.path);
    details.addEventListener("toggle", () => {
      if (filter || !details.isConnected) return;
      if (details.open) collapsedFolders.delete(dirNode.path);
      else collapsedFolders.add(dirNode.path);
    });
    const label = depth === 0 && ROOT_LABELS[dirNode.name] ? ROOT_LABELS[dirNode.name] : dirNode.name;
    const summary = element("summary", label);
    const shownCount = countNodeFiles(dirNode);
    const groupTotal = depth === 0 && !filter && Number.isInteger(groupTotals?.[dirNode.name])
      ? groupTotals[dirNode.name]
      : shownCount;
    const countLabel = groupTotal > shownCount ? `${shownCount}/${groupTotal}` : String(shownCount);
    summary.append(element("span", countLabel, "count"));
    const childList = element("ul", null, "folder-files");
    const subDirs = [...dirNode.dirs.values()].sort((a, b) => a.name.localeCompare(b.name, "ko"));
    for (const sub of subDirs) {
      childList.append(renderDirNode(sub, depth + 1));
    }
    for (const file of dirNode.files) {
      childList.append(renderFileEntry(file));
    }
    details.append(summary, childList);
    row.append(details);
    return row;
  }

  const rootOrder = name => (name === "wiki" ? 0 : name === "raw" ? 1 : 2);
  const topDirs = [...tree.dirs.values()].sort(
    (a, b) => rootOrder(a.name) - rootOrder(b.name) || a.name.localeCompare(b.name, "ko")
  );
  for (const dirNode of topDirs) {
    listEl.append(renderDirNode(dirNode, 0));
  }
  if (tree.files.length) {
    const rootGroup = { name: "작업 공간", path: "__root__", dirs: new Map(), files: tree.files };
    listEl.append(renderDirNode(rootGroup, 0));
  }
}

const BOARD_STATUS_LABELS = {
  new: ["신규", "badge-warn"],
  changed: ["변경됨", "badge-warn"],
  needs_review: ["검토 필요", "badge-danger"],
  certified: ["검증됨", "badge-success"],
};

const ingestLoom = createKnowledgeLoom($("ingest-loom-host"), { mode: "full", onSelectPath: openDocument });
const pipelineDeck = createPipelineDeck($("ingest-deck-host"), {
  onSelectPath: openDocument,
  onOpenReview: () => $("review-card")?.scrollIntoView({
    behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth", block: "nearest",
  }),
});
let previewSelection = true;
let promotingChat = false;
const visibleMiniLooms = new Set();
const chatLoomCards = new Map();

function boardOptions(sourcePaths = [...state.selectedRaw]) {
  const requireReview = $("require-review-checkbox").checked;
  return {
    sourcePaths,
    parallelism: Number($("ingest-parallelism-select")?.value || 3),
    autonomous: !requireReview && $("autonomous-ingest-checkbox").checked,
    incremental: $("incremental-ingest-checkbox").checked,
    requireReview,
  };
}

function setIngestStage(stage) {
  const layout = $("ingest-layout");
  if (!layout || layout.dataset.stage === stage) return;
  const raw = $("raw-source-card");
  const review = $("review-card");
  const focused = document.activeElement;
  // Move the existing cards so keyboard navigation follows the visible order.
  if (stage === "active") {
    layout.insertBefore(review, $("ingest-command-deck"));
    layout.append(raw);
  } else {
    layout.prepend(raw);
    layout.insertBefore(review, $("ingest-result-card"));
  }
  layout.dataset.stage = stage;
  if (focused && document.activeElement !== focused && layout.contains(focused)) {
    focused.focus({ preventScroll: true });
  }
}

function updateSelection(preview = true) {
  const count = state.selectedRaw.size;
  const busy = Boolean(state.ingestGraph) || promotingChat;
  $("require-review-checkbox").disabled = $("incremental-ingest-checkbox").disabled = busy;
  $("autonomous-ingest-checkbox").disabled = busy || $("require-review-checkbox").checked;
  $("ingest-parallelism-select").disabled = busy;
  $("selected-raw-count").textContent = count + "개 선택";
  $("start-ingest-btn").disabled = !count || busy;
  $("continue-ingest-btn").hidden = busy || preview || state.activeRun?.status !== "cancelled";
  updateLintButtons();
  for (const group of $("raw-source-list").children) {
    const folder = group.querySelector(".folder-checkbox");
    if (!folder) continue;
    const inputs = group.querySelectorAll(".source-row input:not(:disabled)");
    let selected = 0;
    for (const input of inputs) {
      input.checked = state.selectedRaw.has(input.value);
      if (input.checked) selected++;
    }
    folder.disabled = !inputs.length;
    folder.checked = inputs.length > 0 && selected === inputs.length;
    folder.indeterminate = selected > 0 && selected < inputs.length;
  }
  if (preview && !state.ingestGraph) {
    previewSelection = true;
    setIngestStage("idle");
    const options = boardOptions();
    ingestLoom.reset(options);
    pipelineDeck.setIdlePreview({ selectedSources: options.sourcePaths, parallelism: options.parallelism });
    $("loom-summary").textContent = count ? `원문 ${count}개 선택` : "원문 선택 대기";
  }
}

function selectSources(sources, checked) {
  for (const { path, extractionIssues } of sources) {
    if (checked && !extractionIssues?.length) state.selectedRaw.add(path);
    else state.selectedRaw.delete(path);
  }
  updateSelection();
}

function extractionNotice(issues) {
  const labels = {
    STALE_EXTRACTION: "추출기 또는 설정 변경", NEEDS_OCR: "문자 인식 필요", OCR_FAILED: "문자 인식 실패",
    OCR_LOW_CONF: "문자 인식 신뢰도 부족", TRUNCATED_TEXT: "본문 잘림", TRUNCATED_TABLE: "표 잘림",
    COMPANION_CHANGED: "추출본이 수정됨", ORIGINAL_CHANGED: "원본이 수정됨", MISSING_ORIGINAL: "원본 없음",
    INVALID_EXTRACTION_META: "변환 기록 확인 필요", PARTIAL_PARSE: "일부만 추출됨", EMPTY_EXTRACTION: "추출 내용 없음",
  };
  return issues.map(code => labels[code] || code).join(" · ") + " · 반영 보류. 원본과 추출 설정을 확인한 뒤 다시 가져오세요.";
}

async function showSourceImpact(path, host) {
  host.hidden = false;
  host.textContent = "이전 반영 기록과 비교 중…";
  try {
    const data = await apiGet("/api/v2/ingest/impact?path=" + encodeURIComponent(path));
    if (data.status !== "compared") {
      host.textContent = data.status === "no_baseline" ? "비교할 이전 반영 기록이 없습니다." : "원문을 비교할 수 없습니다.";
      return;
    }
    const labels = { added: "추가", changed: "변경", deleted: "삭제" };
    host.textContent = `직전 검증본 대비 · 추가 ${data.added} · 변경 ${data.changed} · 삭제 ${data.deleted}`;
    if (data.contentChanged && !data.sections.length) host.append(element("div", "내용의 순서나 파일 구성이 달라졌습니다."));
    for (const item of data.sections) host.append(element("div", `${labels[item.kind]} · ${item.heading}`));
    if (data.affectedTargets.length) host.append(element("strong", "이전 반영 문서"));
    for (const target of data.affectedTargets) host.append(actionButton(target, () => openDocument(target)));
    if (data.truncated) host.append(element("div", "일부 항목만 표시합니다."));
  } catch (err) {
    host.textContent = "비교 실패 · " + err.message;
  }
}

function renderRawSourceChecklist() {
  const container = $("raw-source-list");
  clearElement(container);
  const { sources, summary } = state.rawBoard;
  $("board-progress-label").textContent =
    `Studio 검증 완료 ${summary.certified}/${summary.total} (${summary.progressPct}%) · 확인 필요 ${summary.needsAttention}건`;
  $("board-progress-fill").value = summary.progressPct;

  const folders = new Map();
  for (const src of sources) {
    if (state.boardFilter === "certified" && src.status !== "certified") continue;
    if (state.boardFilter === "attention" && src.status === "certified") continue;
    const dir = src.path.slice(0, src.path.lastIndexOf("/"));
    if (!folders.has(dir)) folders.set(dir, []);
    folders.get(dir).push(src);
  }
  if (!folders.size) container.append(element("p", sources.length
    ? "현재 필터에 해당하는 원문이 없습니다." : "raw/ 폴더에 원문을 추가하세요.", "doc-meta"));

  for (const [dir, entries] of folders) {
    const group = element("section", null, "raw-folder-group");
    const heading = element("label", null, "raw-folder-heading");
    const folder = element("input", null, "folder-checkbox");
    folder.type = "checkbox";
    folder.setAttribute("aria-label", dir + " 표시된 원문 모두 선택");
    folder.addEventListener("change", () => selectSources(entries, folder.checked));
    heading.append(folder, element("strong", dir), element("span", entries.length + "개", "count"));
    group.append(heading);
    for (const src of entries) {
      const row = element("div", null, "source-row");
      const left = element("label", null, "source-row-left");
      left.title = src.path;
      const input = element("input");
      input.type = "checkbox";
      input.value = src.path;
      input.disabled = Boolean(src.extractionIssues?.length);
      input.addEventListener("change", () => selectSources([src], input.checked));
      left.append(input, element("span", src.path.slice(dir.length + 1)));
      if (src.sourceFormat) left.append(element("span", src.sourceFormat.toUpperCase(), "source-format-tag"));
      const right = element("div", null, "source-row-right");
      const [label, cls] = BOARD_STATUS_LABELS[src.status] || [src.status, ""];
      const view = actionButton("보기", () => openDocument(src.path));
      view.setAttribute("aria-label", src.path + " 보기");
      right.append(element("span", label, "badge " + cls), view);
      const impact = element("div", null, "source-impact");
      impact.hidden = true;
      impact.setAttribute("role", "status");
      const canCompare = !input.disabled && (src.status === "changed" || (src.status === "needs_review" && src.lastRunId));
      if (canCompare) {
        const compare = actionButton("변경 비교", () => {
          if (impact.hidden) void showSourceImpact(src.path, impact);
          else impact.hidden = true;
          compare.setAttribute("aria-expanded", String(!impact.hidden));
        });
        compare.setAttribute("aria-expanded", "false");
        right.append(compare);
      }
      if (src.originalPath) {
        const original = actionButton("원본", () => {
          if (/\.pdf$/i.test(src.originalPath)) openDocument(src.path, "", "", "", true);
          else openNative(src.originalPath).catch(reportError);
        });
        original.setAttribute("aria-label", src.originalPath + " 원본 열기");
        right.append(original);
      }
      row.append(left, right);
      group.append(row);
      if (src.extractionIssues?.length) group.append(element("p", extractionNotice(src.extractionIssues), "source-issue"));
      if (src.extractionWarnings?.includes("OCR_APPLIED")) {
        group.append(element("p", "문자 인식 결과입니다. 숫자와 단위를 원본과 대조하세요.", "source-issue"));
      }
      if (canCompare) group.append(impact);
    }
    container.append(group);
  }
  updateSelection(previewSelection);
}

function updatePromoteButtonVisibility() {
  const canPromote = state.mode === "wiki" && Boolean(state.activeConversationId)
    && Boolean($("chat-messages").querySelector(".msg-user, .msg-assistant"));
  const busy = promotingChat || Boolean(state.activeAbort || state.ingestGraph);
  for (const id of ["promote-chat-btn", "chat-build-wiki-btn"]) {
    $(id).classList.toggle("hidden", !canPromote);
    $(id).disabled = busy;
  }
  chatController?.syncPromotionControls(canPromote, busy);
}

function knownPathSet() {
  return new Set([...state.files, ...(state.filePage?.files || [])].map((f) => f.path));
}

function switchInspectorTab(tab) {
  const isGraph = tab === "graph";
  for (const name of ["graph", "lint"]) {
    const active = tab === name;
    $("inspector-tab-" + name).classList.toggle("active", active);
    $("inspector-tab-" + name).setAttribute("aria-pressed", String(active));
    $("inspector-" + name + "-view").classList.toggle("active", active);
  }
  if (isGraph) {
    renderGraphPanel();
  }
}

const LINT_SEV_LABELS = {
  error: ["오류", "badge-danger"],
  warning: ["경고", "badge-warn"],
  info: ["정보", ""],
};

function setLintStep(node, status, metrics) {
  const row = [...$("lint-stepper").children].find(item => item.dataset.node === node);
  if (!row) return;
  const labels = {pending: "대기", running: "진행 중", done: "완료", failed: "중단"};
  row.dataset.status = status;
  row.querySelector("span").textContent = metrics || labels[status];
}

function lintMetrics(node, data) {
  const parts = [];
  function add(key, label, unit = "") {
    if (Number.isFinite(data[key])) parts.push(label + data[key] + unit);
  }
  if (node === "scan_pages") add("pageCount", "문서 ", "개");
  if (node === "check_links_and_structure") {
    add("brokenLinks", "깨진 링크 ");
    add("orphans", "고아 ");
  }
  if (node === "check_raw_sources") add("issueCount", "이슈 ");
  if (node === "summarize_report") add("healthScore", "", "점");
  add("durationMs", "", "ms");
  return parts.join(" · ");
}

function completeLintReport(report) {
  if (!Number.isFinite(report?.healthScore)) throw new Error("점검 결과에 건강 점수가 없습니다.");
  const issues = report.issues || [];
  const metrics = {
    scan_pages: {pageCount: report.checkedPages},
    check_links_and_structure: {
      brokenLinks: issues.filter(i => i.code === "broken_link").length,
      orphans: issues.filter(i => i.code === "orphan_page").length,
    },
    check_raw_sources: {issueCount: issues.filter(i => ["stale_source", "unprocessed_source"].includes(i.code)).length},
    summarize_report: report,
  };
  for (const row of $("lint-stepper").children) {
    const node = row.dataset.node;
    if (row.dataset.status !== "done") setLintStep(node, "done", lintMetrics(node, metrics[node]));
  }
  state.latestLint = report;
  renderLintReport(report);
}

// An older server can serve an updated app.js from disk without knowing
// the new helper's URL. Keep the read-only report available in that case.
let lintTools = null;
let lintUnavailable = false;
async function loadLintTools() {
  try {
    lintTools = await import("/lint_actions.js");
  } catch {
    lintUnavailable = true;
  }
  if (state.latestLint) renderLintReport(state.latestLint);
}

let handingOff = false;
function updateLintButtons() {
  const busy = handingOff || Boolean(state.ingestGraph) || promotingChat;
  $("lint-select-btn").disabled = busy;
  for (const button of $("lint-issue-list").querySelectorAll(".lint-source-action")) button.disabled = busy;
}

async function takeLintAction(report, issues, review = false) {
  if (!lintTools || handingOff || state.ingestGraph || promotingChat || state.mode !== "wiki" ||
      report.mode !== "wiki" || report !== state.latestLint || $("tab-ingest").disabled) return;
  handingOff = true;
  updateLintButtons();
  const root = state.workspaceRoot;
  try {
    // Read without the board's usual auto-selection of newly discovered files.
    const data = await apiGet("/api/v2/ingest/sources");
    if (state.workspaceRoot !== root || state.latestLint !== report || state.ingestGraph || promotingChat) return;
    const sources = data.sources || [];
    const { paths, skipped } = lintTools.lintSelection(issues, sources, state.mode);
    const notice = skipped ? ` · 상태 변경 또는 확인 필요 ${skipped}개 제외` : "";
    if (!review && !paths.length) {
      $("lint-next-note").textContent = "선택 가능한 원문이 없습니다. 다시 점검하세요." + notice;
      $("lint-next").hidden = false;
      return;
    }
    state.rawBoard = { sources, summary: data.summary || {} };
    state.selectedRaw = new Set(review ? [] : paths);
    previewSelection = true;
    switchTab("ingest");
    document.querySelector('.filter-btn[data-filter="attention"]').click();
    const message = review ? issues[0].path + " · " + lintTools.lintAction(issues[0], report.mode).hint
      : `점검한 원문 ${paths.length}개 선택${notice}. 확인 후 ‘선택한 원문으로 위키 만들기’를 누르세요.`;
    $("lint-next-note").textContent = message;
    showToast(message);
    const focus = review ? $("upload-raw-btn") : $("raw-source-list").querySelector(".source-row input:checked");
    focus?.focus({ preventScroll: true });
    (focus || $("raw-next-step")).scrollIntoView({ block: "center" });
  } finally {
    handingOff = false;
    updateLintButtons();
  }
}

function renderLintReport(report) {
  const badge = $("lint-summary-badge");
  const meta = $("lint-meta");
  const list = $("lint-issue-list");
  clearElement(list);
  $("lint-next").hidden = true;
  $("lint-select-btn").hidden = true;
  $("lint-next-note").textContent = "";
  $("lint-score-card").hidden = !report;
  $("lint-filter-bar").hidden = !report;

  if (!report) {
    badge.className = "badge";
    badge.textContent = "미점검";
    meta.textContent = "'지금 점검'을 눌러 깨진 링크·고아 문서·색인 누락·변경 원문을 검사하세요.";
    return;
  }

  const score = report.healthScore;
  const counts = report.counts || { error: 0, warning: 0, info: 0, total: 0 };
  badge.className = "badge";
  if (counts.error > 0) badge.classList.add("badge-danger");
  else if (counts.warning > 0) badge.classList.add("badge-warn");
  else badge.classList.add("badge-success");
  badge.textContent = "점검 완료";
  $("lint-score-card").className = score >= 85 ? "score-good" : score >= 60 ? "score-warn" : "score-bad";
  $("lint-score-meter").value = score;
  $("lint-score-value").textContent = String(score);
  $("lint-counts").textContent = `오류 ${counts.error || 0} · 경고 ${counts.warning || 0} · 정보 ${counts.info || 0}`;

  meta.textContent = `문서 ${report.checkedPages || 0}개 점검`;

  const issues = (report.issues || []).filter(i => state.lintFilter === "all" || i.severity === state.lintFilter);
  if (!issues.length) {
    const li = document.createElement("li");
    li.className = "doc-meta";
    li.textContent = state.lintFilter === "all" ? "발견된 문제가 없습니다." : "이 심각도에 해당하는 문제가 없습니다.";
    list.appendChild(li);
    return;
  }

  const mode = state.mode === "wiki" && !$("tab-ingest").disabled ? report.mode : "project";
  const candidates = issues.filter(issue => lintTools?.lintAction(issue, mode).kind === "ingest");
  if (lintUnavailable && mode === "wiki") meta.textContent += " · 원문 선택 연동을 사용할 수 없습니다. Studio를 다시 실행하세요.";
  if (candidates.length) {
    $("lint-next").hidden = false;
    const button = $("lint-select-btn");
    button.hidden = false;
    button.textContent = `위키 파일 추가에서 원문 ${candidates.length}개 선택`;
    button.onclick = () => takeLintAction(report, issues).catch(reportError);
    $("lint-next-note").textContent = "현재 필터의 원문으로 선택을 바꿉니다. 위키 작업은 직접 시작하세요.";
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

    const action = lintTools?.lintAction(issue, mode);
    if (action?.kind === "review" || issue.code === "missing_index") pathBtn.disabled = true;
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
    if (action) li.append(element("p", action.hint, "lint-hint"));
    if (action?.kind === "document") {
      li.append(actionButton(action.label, () => openDocument(action.path)));
    } else if (["ingest", "review"].includes(action?.kind)) {
      const button = actionButton(action.label, () =>
        takeLintAction(report, [issue], action.kind === "review").catch(reportError));
      button.classList.add("lint-source-action");
      li.append(button);
    }
    list.appendChild(li);
  }
  updateLintButtons();
}

let lintRequest = 0;
async function refreshLatestLint() {
  const request = lintRequest;
  const data = await apiGet("/api/v2/lint/latest");
  if (request !== lintRequest) return;
  if (data.report) completeLintReport(data.report);
  else renderLintReport(null);
}

async function runWikiLint() {
  const btn = $("run-lint-btn");
  if (btn.disabled) return;
  btn.disabled = true;
  ++lintRequest;
  state.latestLint = null;
  btn.textContent = "점검 중...";
  renderLintReport(null);
  $("lint-summary-badge").textContent = "점검 중";
  $("lint-meta").textContent = "위키 문서와 원문을 확인하고 있습니다.";
  for (const row of $("lint-stepper").children) setLintStep(row.dataset.node, "pending");
  setLintStep("scan_pages", "running");
  try {
    const response = await fetch("/api/v2/lint/run/stream", {
      method: "POST",
      headers: {Accept: "text/event-stream", "Content-Type": "application/json", "X-Studio-Token": state.token},
      body: JSON.stringify({expectedRoot: state.workspaceRoot}),
    });
    if (response.status === 404 || response.status === 405) {
      await response.text();
      let result = await apiPost("/api/v2/lint/run", {});
      // Older HTTP/1.1 servers leave the unknown route's body on the connection.
      // Their HTTP parser rejects the next method before dispatch and closes the socket.
      if (result.status === 501 && result.contentType?.startsWith("text/html")) {
        result = await apiPost("/api/v2/lint/run", {});
      }
      if (!result.ok) throw new Error(result.body.error || `HTTP ${result.status}`);
      completeLintReport(result.body);
      return;
    }
    if (!response.ok) {
      const body = await response.json().catch(() => ({}));
      throw new Error(body.error || `HTTP ${response.status}`);
    }
    for await (const {eventType, payload} of readEvents(response)) {
      if (eventType === "node_start") setLintStep(payload.node, "running");
      if (eventType === "node_end") setLintStep(payload.node, "done", lintMetrics(payload.node, payload));
      if (eventType === "error") throw new Error(payload.error || "점검 실패");
      if (eventType === "done") {
        completeLintReport(payload);
        return;
      }
    }
    throw new Error("결과를 받기 전에 점검 연결이 종료되었습니다.");
  } catch (error) {
    for (const row of $("lint-stepper").children) {
      if (row.dataset.status === "running") setLintStep(row.dataset.node, "failed");
    }
    $("lint-summary-badge").textContent = "점검 중단";
    $("lint-meta").textContent = error.message;
    throw error;
  } finally {
    btn.disabled = false;
    btn.textContent = "지금 점검";
  }
}

function renderGraphPanel() {
  const live = state.ingestGraph;
  const streaming = state.isStreaming || Boolean(live);
  let { nodes, edges } = state.knowledgeGraph;
  if (live) {
    const ids = new Set(nodes.map(node => node.id));
    const pairs = new Set(edges.map(edge => JSON.stringify([edge.source, edge.target])));
    nodes = nodes.concat([...live.nodes.values()].filter(node => !ids.has(node.id)));
    edges = edges.concat([...live.edges].filter(([pair]) => !pairs.has(pair)).map(([, edge]) => edge));
  }
  const focusCount = state.citedPaths.length;
  $("graph-meta").textContent =
    `노드 ${nodes.length} · 연결 ${edges.length}${focusCount ? ` · 인용 ${focusCount}개` : ""}`;
  $("graph-focus-toggle").disabled = !focusCount || streaming;
  $("graph-focus-toggle").setAttribute("aria-pressed", String(Boolean(focusCount) && state.graphFocusOnly && !streaming));
  if ($("inspector-graph-view").classList.contains("graph-collapsed")) return;
  renderKnowledgeGraph($("graph-canvas"), {
    nodes,
    edges,
    citedPaths: state.citedPaths,
    readPaths: [...state.readPaths, ...(live?.readPaths || [])],
    activeScanPaths: [...state.activeScanPaths, ...(live?.activeScanPaths || [])],
    isStreaming: streaming,
    focusOnly: state.graphFocusOnly && !streaming,
    activePath: state.activeDocPath,
    onSelectNode: (path) => openDocument(path),
  });
}

function onnxModelName(onnx) {
  const file = (onnx?.model || onnx?.modelPath || "").split(/[\\/]/).pop();
  return [onnx?.activeProfile, file].filter(Boolean).join(" · ");
}

function retrievalCount(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString("ko-KR") : null;
}

function documentCount(value) {
  const count = retrievalCount(value);
  return count == null ? "미확인" : `${count}개`;
}

function indexedRatio(counts) {
  const indexed = retrievalCount(counts?.indexed);
  const eligible = retrievalCount(counts?.eligible);
  if (indexed == null || eligible == null || counts.indexed > counts.eligible) return null;
  return counts.eligible ? `${indexed}/${eligible}` : "대상 없음";
}

function rerankLabel(status) {
  const enabled = status?.searchProfile?.rerank ?? state.health?.rerank;
  return enabled === true ? "켜짐" : enabled === false ? "꺼짐" : "확인되지 않음";
}

function coverageLabel(coverage) {
  return ({
    current: "최신", partial: "일부 미색인", stale: "갱신 필요", off: "꺼짐", unavailable: "사용 불가",
  })[coverage?.state] || "미확인";
}

function renderRetrievalStatusBadge(status) {
  const badge = $("retrieval-badge");
  if (!status) {
    badge.className = "badge badge-warn";
    badge.textContent = "검색 상태 확인 실패";
    badge.title = "검색 및 모델 상태 다시 확인";
    return;
  }
  const { onnx, sqlite, searchProfile, vectorCoverage: coverage } = status;
  const model = onnxModelName(onnx);
  const disabled = onnx?.state === "disabled";
  const configured = !disabled && (onnx?.modelConfigured || model);
  const lexical = sqlite?.fts ? "FTS 준비" : sqlite?.state === "current" ? "SQLite 준비" : "본문 스캔";
  const ready = sqlite?.fts ? "ONNX+FTS 준비" : "ONNX 준비";
  const summary = disabled ? "임베딩 꺼짐" : onnx?.available ? ready : configured ? "ONNX 점검 필요" : lexical;
  const fallback = searchProfile?.source === "fallback";
  const ratio = indexedRatio(coverage);
  const needsRefresh = !disabled && (["partial", "stale", "unavailable"].includes(coverage?.state) ||
    onnx?.passages?.state === "stale");
  const warning = fallback || (configured && !onnx?.available) || needsRefresh;
  const showCoverage = ratio && onnx?.available && (coverage.state === "partial" ||
    (coverage.state === "current" && !needsRefresh));
  const compact = showCoverage ? `벡터 ${ratio}` : needsRefresh ? "벡터 점검 필요" : summary;
  badge.className = warning ? "badge badge-warn" : "badge";
  badge.textContent = [fallback ? "기본값 복귀" : searchProfile?.label, compact].filter(Boolean).join(" · ");
  badge.title = [
    "검색 및 모델 상태 보기", lexical, model,
    `리랭커 ${rerankLabel(status)}`,
    coverage && `벡터 색인 ${coverageLabel(coverage)}`,
    ratio && `색인 문서 ${ratio}`,
    status.inventoryDocs != null && `탐색 문서 ${documentCount(status.inventoryDocs)}`,
  ].filter(Boolean).join(" · ");
}

function formatSourceScopeLabel(scope) {
  if (!scope || typeof scope !== "object") return "";
  const domains = [];
  if (scope.general !== false) domains.push("일반 자료");
  if (scope.email !== false) domains.push("이메일");
  const layers = [];
  if (scope.wiki !== false) layers.push("위키");
  if (scope.raw !== false) layers.push("원문");
  if (domains.length === 2 && layers.length === 2) return "";
  return `근거 범위 · ${domains.join("+")} / ${layers.join("+")}`;
}

function appendUsageBar(container, usage) {
  if (!usage) return;
  const lanes = usage.lanes || {};
  const bar = element("div", null, "usage-bar");
  const add = (label, tone) => bar.append(element("span", label, tone));
  const scopeLabel = formatSourceScopeLabel(usage.sourceScope);
  if (scopeLabel) add(scopeLabel);
  if (usage.searchProfile) add(usage.searchProfileLabel || usage.searchProfile);
  // A merged result may have a lexical primary source and an ONNX contribution.
  // Older records with no positive evidence cannot tell us ONNX was unused.
  const semantic = Object.values(usage.candidateSources || {}).some(
    sources => Array.isArray(sources) && sources.includes("onnx_semantic")
  );
  if (usage.onnxUsed === false) add("ONNX 후보 미사용");
  else if (usage.onnxUsed === true || lanes.onnx > 0 || semantic) add("ONNX 후보 사용", "usage-lane-onnx");
  if (usage.scanLimited && Number.isInteger(usage.scanCount) && Number.isInteger(usage.scanTotal)) {
    const scope = element("details");
    scope.append(element("summary", `본문 직접 검색 ${usage.scanCount.toLocaleString("ko-KR")}/${usage.scanTotal.toLocaleString("ko-KR")}개`),
      element("p", "검색 후보를 우선해 본문을 직접 검색한 문서 수입니다. 벡터 색인 범위와 답변에 사용한 발췌 수는 별도로 집계합니다."));
    bar.append(scope);
  }
  if (usage.passageHits > 0) add(`긴 문서 구간 후보 ${usage.passageHits}건`);
  const mode = { vector_backbone: "벡터 중심", lexical_blend: "혼합 검색", lexical_only: "키워드 검색" };
  if (mode[usage.fusionMode]) add(mode[usage.fusionMode]);
  if (Number.isInteger(usage.readCalls)) add(`본문 읽기 ${usage.readCalls}회`);
  const counts = [
    ["onnx", "ONNX"], ["fts", "SQLite·FTS"], ["scan", "스캔"],
    ["ppr_bridge", "그래프(PPR)"], ["wikilink", "위키링크"]
  ].filter(([key]) => Number.isInteger(lanes[key]) && lanes[key] > 0);
  const total = counts.reduce((sum, [key]) => sum + lanes[key], 0);
  if (total) {
    const details = element("details");
    const shares = counts.map(([key, name]) => `${name} ${lanes[key]}건 (${Math.round(lanes[key] * 100 / total)}%)`);
    details.append(element("summary", `후보 경로 ${total}건`), element("p", shares.join(" · ")),
      element("p", "후보마다 대표 경로 하나를 집계합니다. 이 비율은 인용 여부나 답변 정확도를 나타내지 않습니다."));
    bar.append(details);
  }
  const missing = Array.isArray(usage.missingEntities) ? usage.missingEntities.filter(Boolean) : [];
  if (missing.length) add(`미발견 · ${missing.join(", ")}`, "usage-lane-missing");
  if (bar.children.length) container.append(bar);
}

function citationRow(receipts) {
  return readerController?.citationRow(receipts);
}

function openCitation(receipt) {
  return openDocument(receipt.path, receipt.heading, receipt.sha256, receipt.excerpt, false, receipt);
}

async function openNative(path) {
  return readerController?.openNative(path);
}

function setReaderMode(mode) {
  return readerController?.setReaderMode(mode);
}

async function openDocument(relPath, heading = "", expectedHash = "", highlightExcerpt = "", preferOriginal = false, receipt = null) {
  return readerController?.openDocument(relPath, heading, expectedHash, highlightExcerpt, preferOriginal, receipt);
}

function renderReceiptsInspector(receipts = [], paths = [], hasAnswer = false) {
  return readerController?.renderReceiptsInspector(receipts, paths, hasAnswer);
}

/* Open cited Markdown links with the same receipt as the numbered reference card. */
function answerMarkdown(content, receipts) {
  const dom = renderMarkdownDom(content, {
    knownPaths: new Set([...knownPathSet(), ...receipts.map(r => r.path)]), citations: receipts,
    onOpenPath: openDocument, onOpenCitation: openCitation,
  });
  enhanceCodeBlocks(dom, content);
  return dom;
}

/* ---------- Conversations & Chat SSE (delegated to /chat.js) ---------- */

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

function nearChatBottom(chat) {
  return chat.scrollHeight - chat.scrollTop - chat.clientHeight < 90;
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

function renderConversationList() { return chatController?.renderConversationList(); }
function deleteConversation(id) { return chatController?.deleteConversation(id); }
function updateChatJump() { return chatController?.updateChatJump(); }
function jumpChat(bottom) { return chatController?.jumpChat(bottom); }
function syncTruss() { return chatController?.syncTruss(); }
function renderChatOpening() { return chatController?.renderChatOpening(); }
function loadConversation(convId) { return chatController?.loadConversation(convId); }
function sendChatMessage(query) { return chatController?.sendChatMessage(query); }
function newConversation() { return chatController?.newConversation(); }

/* ---------- Ingest Runner & Interrupt Review (delegated to /ingest.js) ---------- */

function renderRunList() { return ingestController?.renderRunList(); }
function renderIngestState(runState) { return ingestController?.renderIngestState(runState); }
function showRunOnLoom(run) { return ingestController?.showRunOnLoom(run); }
function destroyMiniLooms() { return ingestController?.destroyMiniLooms(); }
function restoreMiniCards(conversationId) { return ingestController?.restoreMiniCards(conversationId); }
function createMiniCard(path, conversationId, position, anchorMessageId) {
  return ingestController?.createMiniCard(path, conversationId, position, anchorMessageId);
}
function stopIngest() { return ingestController?.stopIngest(); }
async function runIngest(options, card = null) { return ingestController?.runIngest(options, card); }

function startIngest() {
  if (state.selectedRaw.size && !promotingChat) return runIngest(boardOptions());
}

async function resumeIngest(decision) {
  return ingestController?.resumeIngest(decision);
}

/* ---------- Navigation & Bootstrap ---------- */

function switchTab(name) {
  const tabs = ["chat", "ingest", "email", "tracker"];
  const target = tabs.includes(name) && (name !== "tracker" || !$("tab-tracker").hidden) ? name : "chat";
  for (const tab of tabs) {
    const active = tab === target;
    $("tab-" + tab)?.classList.toggle("active", active);
    $("tab-" + tab)?.setAttribute("aria-selected", String(active));
    $("view-" + tab)?.classList.toggle("active", active);
  }
  if (target === "chat" || target === "ingest") {
    const actions = target === "chat" ? document.querySelector(".composer-actions") : $("ingest-actions");
    actions?.prepend($("model-control"));
  }
  if (target === "email" && !state.emailInitialized) {
    void loadOutlookFolders();
  }
  if (target === "tracker") void trackerController.refresh();
  syncTruss();
}

/* ---------- Outlook Email Tab (delegated to /outlook.js) ---------- */

function loadOutlookFolders() {
  return outlookController?.loadOutlookFolders();
}

let fileListRequest = 0;
let fileFilterTimer;
async function refreshFiles(offset = 0) {
  clearTimeout(fileFilterTimer);
  const request = ++fileListRequest;
  const filter = $("file-filter").value.trim();
  const params = new URLSearchParams();
  if (filter) params.set("q", filter);
  if (offset) params.set("offset", String(offset));
  const data = await apiGet("/api/v2/files" + (params.size ? "?" + params : ""));
  if (request !== fileListRequest) return;
  if (offset && !data.files.length) return refreshFiles();
  const changedTotal = state.filePage?.total !== data.total;
  state.filePage = { ...data, filter };
  // Keep opening suggestions independent of the current explorer filter and page.
  if (!offset && !filter) state.files = data.files;
  state.filesLoaded = true;
  renderFileList();
  if ((changedTotal || (!offset && !filter)) && $("chat-messages").querySelector(".empty-state")) renderChatOpening();
}

async function refreshRawBoard() {
  const data = await apiGet("/api/v2/ingest/sources");
  const oldPaths = new Set(state.rawBoard.sources.map(src => src.path));
  const sources = data.sources || [];
  const current = new Set(sources.map(src => src.path));
  for (const path of state.selectedRaw) if (!current.has(path)) state.selectedRaw.delete(path);
  for (const src of sources) {
    if (src.extractionIssues?.length) state.selectedRaw.delete(src.path);
    else if (!oldPaths.has(src.path) && ["new", "changed"].includes(src.status)) state.selectedRaw.add(src.path);
  }
  state.rawBoard = { sources, summary: data.summary || {} };
  renderRawSourceChecklist();
}

const textRawFile = /\.(md|markdown|txt|json|ya?ml|csv|html?)$/i;
const binaryRawFile = /\.(pdf|docx|pptx|doc|rtf|hwp|hwpx|hml|hwpml|xls|xlsx|png|jpe?g|webp|gif|bmp)$/i;
const supportedRawFile = name => textRawFile.test(name) || binaryRawFile.test(name);
const batchBudget = 10_000_000;

function buildFromChatSource(path, card) {
  return runIngest(boardOptions([path]), card);
}

async function promoteActiveConversation(buildWiki = false, options) {
  return intakeController?.promoteActiveConversation(buildWiki, options);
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

async function refreshCoverageAfterWrite() {
  // Do not let a failed status request turn a successful upload into a reported failure.
  try {
    await refreshRetrievalStatus();
  } catch {
    state.retrievalStatus = null;
    renderRetrievalStatusBadge(null);
  }
}

function renderVectorCoverage(host, retrieval, section) {
  const data = retrieval?.vectorCoverage;
  if (!data) {
    if (retrieval) host.append(element("p", "이 서버는 문서별 벡터 색인 범위를 제공하지 않습니다.", "status-note"));
    return;
  }
  const ratio = indexedRatio(data);
  const stale = data.state === "stale" || data.state === "unavailable";
  const panel = element("section", null, "vector-coverage" + (stale || data.state === "partial" ? " needs-check" : ""));
  const heading = element("div", null, "coverage-heading");
  heading.append(element("h3", "벡터 색인 범위"), element("strong", coverageLabel(data)));
  panel.append(heading);
  const summary = element("div", null, "coverage-summary");
  summary.append(element("strong", ratio || "미확인"), element("span", "색인 문서 / 대상 문서"));
  panel.append(summary);
  if (ratio && data.eligible > 0 && ["current", "partial"].includes(data.state)) {
    const meter = element("progress");
    meter.max = data.eligible;
    meter.value = data.indexed;
    meter.ariaLabel = "대상 문서 중 벡터가 있는 문서";
    panel.append(meter);
  }
  const split = element("div", null, "coverage-breakdown");
  for (const [label, group] of [["위키", data.wiki], ["원문", data.raw]]) {
    split.append(element("span", `${label} ${indexedRatio(group) || "미확인"}`));
  }
  panel.append(split);
  if (retrieval.onnx?.state === "disabled") {
    panel.append(element("p", "임베딩이 꺼져 있어 키워드와 문서 링크로 검색합니다.", "status-note"));
  } else if (stale || data.missing > 0) {
    const note = stale ? "최신 상태를 확인할 수 없습니다." : `대상 문서 중 ${documentCount(data.missing)}에 벡터가 없습니다.`;
    panel.append(element("p", note + (state.mode === "wiki" ? " ONNX 설정에서 벡터를 재임베딩하세요." : ""), "status-note"));
  }
  host.append(panel);
  const exclusions = [["메타 문서", "metadata"], ["작업 지침", "instructions"], ["빈 문서 등", "other"]]
    .filter(([, key]) => data.exclusions?.[key] > 0)
    .map(([name, key]) => `${name} ${documentCount(data.exclusions[key])}`);
  section("문서 구성", [
    ["탐색 문서", documentCount(retrieval.inventoryDocs)],
    ["색인 제외", [documentCount(data.excluded), ...exclusions].join(" · ")],
  ]);
}

function renderDiagnostics() {
  const host = $("status-details");
  host.replaceChildren();
  const retrieval = state.retrievalStatus;
  const profile = retrieval?.searchProfile;
  const onnx = retrieval?.onnx;
  const coverage = retrieval?.vectorCoverage;
  const llm = state.health?.llm;
  const yesNo = value => value == null ? "확인되지 않음" : value ? "예" : "아니요";
  const statusLabel = value => ({
    current: "최신", ready: "준비 완료", stale: "갱신 필요", missing: "없음",
    unavailable: "사용 불가", unconfigured: "미설정", disabled: "꺼짐", error: "오류",
    unchecked: "미확인", unsupported: "지원하지 않는 형식",
  })[value] || value;
  function section(title, rows) {
    const list = element("dl");
    for (const [name, value] of rows) {
      list.append(element("dt", name), element("dd", value ?? "확인되지 않음"));
    }
    host.append(element("h3", title), list);
  }
  if (retrieval) {
    const source = { default: "기본값", session: "이번 실행만", validated: "검증 후 적용", fallback: "기본값으로 복귀" };
    const engines = [onnx?.available && "ONNX 의미 검색", retrieval.sqlite?.fts && "SQLite FTS",
      retrieval.lanes?.scan && "본문 스캔"].filter(Boolean);
    section("현재 검색 설정", [
      ["검색 엔진", engines.join(" · ") || null],
      ["프로필", [profile?.label, profile?.id, source[profile?.source]].filter(Boolean).join(" · ") || null],
      ["리랭커", rerankLabel(retrieval)],
      ...(profile?.reason ? [["사유", profile.reason]] : [])
    ]);
    renderVectorCoverage(host, retrieval, section);
  }
  if (profile) {
    const result = profile.validation;
    if (profile.source === "validated" && Number.isInteger(result?.queries) && result.queries > 0) {
      const pct = new Intl.NumberFormat("ko-KR", { style: "percent", maximumFractionDigits: 2 });
      const recall = Number.isInteger(result.limit) && result.limit > 0 ? `상위 ${result.limit}개 재현율` : "문서 재현율";
      const rows = [
        [recall, result.baselineRecall, result.recall],
        ["첫 결과 적중률", result.baselineTop1, result.top1],
      ].filter(([, before, after]) => [before, after].every(n => Number.isFinite(n) && n >= 0 && n <= 1))
        .map(([name, before, after]) => [name, `${pct.format(before)} → ${pct.format(after)}`]);
      if (rows.length) {
        const { falseVerifications, negativeChecks } = result;
        if (Number.isInteger(falseVerifications) && falseVerifications >= 0 &&
            Number.isInteger(negativeChecks) && negativeChecks > 0 && falseVerifications <= negativeChecks) {
          rows.push(["오인용 통과", `검사 ${negativeChecks}건 중 ${falseVerifications}건`]);
        }
        section(`검증 질문 ${result.queries}개 · 이전 → 적용`, rows);
      }
    } else if (profile.source === "fallback") {
      host.append(element("p", "재평가 도구 · scripts/tune_studio_search.py", "status-note"));
    }
  }
  const reason = onnx?.state === "disabled" ? "이 위키에서 임베딩을 껐습니다." : {
    onnx_not_configured: "위키 모드의 ONNX 설정에서 모델을 선택할 수 있습니다.",
    onnx_vector_identity_mismatch: "모델 설정과 저장 벡터가 다릅니다. 벡터를 다시 생성하세요.",
    skill_binding_missing: "검색 모듈을 찾을 수 없습니다.",
  }[onnx?.reason] || onnx?.reason;
  section("ONNX 의미 검색", [
    ["준비 상태", onnx?.available ? "사용 가능" : statusLabel(onnx?.state) || (onnx ? "사용 불가" : null)],
    ["설정한 모델", onnxModelName(onnx) || (onnx?.modelConfigured === false ? "미설정" : null)],
    ["저장 벡터", retrievalCount(coverage ? coverage.totalVectors : onnx?.vectorsRows ?? onnx?.vectors)],
    ...(coverage ? [
      ["기본 위키", retrievalCount(coverage.primaryVectors)],
      ["원문·추가 위키", retrievalCount(coverage.additionalVectors)],
      ["긴 문서 추가 구간", retrievalCount(coverage.passageVectors)]
    ] : []),
    ...(onnx?.passages ? [["긴 문서 검색", passageStatusLabel(onnx.passages, coverage?.passageVectors)]] : []),
    ["패키지 준비", yesNo(onnx?.packages?.allReady)], ["모델 파일 확인", yesNo(onnx?.modelPresent)],
    ...(reason ? [["상세", reason]] : [])
  ]);
  host.append(element("p", "한 문서가 여러 벡터로 나뉠 수 있습니다. 실제 ONNX 후보 사용 여부는 각 답변 아래에 표시됩니다.", "status-note"));
  section("SQLite", [
    ["인덱스 상태", statusLabel(retrieval?.sqlite?.state)],
    ...(!coverage ? [["탐색 문서", retrievalCount(retrieval?.inventoryDocs)]] : []),
    ["전문 검색 가능", yesNo(retrieval?.sqlite?.fts)],
    ...(retrieval?.sqlite?.indexes || []).map(i => [i.name, `${statusLabel(i.state)} · ${i.rows}행`])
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
    if (state.health) void loadEngineStatus();
    state.retrievalStatus = retrieval.value;
    renderRetrievalStatusBadge(retrieval.value);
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

const reasoningHints = {
  qwen: "낮음·중간·높음은 Studio의 추론 토큰 예산입니다. 예산을 지원하지 않는 서버에서는 ‘켜기’를 선택하세요.",
  deepseek: "DeepSeek 추론 모드와 강도를 함께 보냅니다.",
  thinking: "추론 모드 켜기와 끄기를 지원합니다.",
  vllm: "채팅 템플릿에 enable_thinking을 전달합니다.",
  effort: "서버에 reasoning_effort를 전달합니다.",
  off: "추론 옵션을 보내지 않습니다.",
};
const effortLabels = { none: "끄기", off: "끄기", on: "켜기", minimal: "최소", low: "낮음", medium: "중간",
  high: "높음", xhigh: "매우 높음", max: "최대" };
const budgetLabels = { low: "1,024", medium: "4,096", high: "8,192" };
const manualEfforts = ["low", "medium", "high", "max"];
const manualEffortHint = "범용 수동은 선택한 값을 reasoning_effort로 보냅니다. 서버가 지원하는 레벨만 선택하세요.";

function setEffortOptions(select, profile, preferred, allowManual = false) {
  const levels = profile?.reasoningEfforts || [];
  const mode = profile?.reasoningFormat;
  const prefix = mode && mode !== "auto" ? mode + ":" : "";
  const options = levels.map(level => {
    const title = Object.hasOwn(effortLabels, level) ? effortLabels[level] : level;
    const budget = mode === "qwen" && budgetLabels[level];
    const label = mode === "effort" && title !== level ? title + " · " + level : title;
    return new Option(budget ? title + " · " + budget + " 토큰" : label, prefix + level);
  });
  select.replaceChildren(new Option(levels.length || !profile || allowManual ? "기본" : mode === "off" ? "사용 안 함" : "미확인", ""), ...options);
  const match = options.find(option => option.value === preferred || option.value === prefix + preferred);
  let value = match?.value;
  if (allowManual) {
    // Manual choices are overrides, never evidence of server support. Preserve
    // the prefix if catalog discovery completes after a selection was made.
    const group = document.createElement("optgroup");
    group.label = "범용 수동 · reasoning_effort";
    for (const level of manualEfforts) {
      const key = "effort:" + level;
      if (preferred === key) value = key;
      if (levels.includes(level) && (mode === "effort" || (!mode && preferred !== key))) continue;
      group.append(new Option("수동 · " + level, key));
    }
    if (group.children.length) select.append(group);
  }
  if (!value && !profile && preferred) {
    select.add(new Option(preferred, preferred));
    value = preferred;
  }
  select.disabled = !levels.length && !allowManual && Boolean(profile || !preferred);
  select.value = value || "";
  select.title = reasoningHints[mode] || (levels.length ? reasoningHints.effort :
    "사내 별칭을 쓰는 경우 API 설정에서 기본 모델의 추론 요청 방식을 선택하세요.");
  if (allowManual) select.title = (levels.length ? select.title + " " : "") + manualEffortHint;
  return select.value;
}

// Manually typed IDs and explicit overrides use the same policy as /models.
// Only the local Studio server receives this lookup. Ignore stale keystrokes.
const profileRequests = new WeakMap();
async function renderReasoning(select, model, id, format, preferred, apply) {
  const token = {};
  profileRequests.set(select, token);
  let profile = model;
  if (!state.legacyServer && id && (!model || format !== "auto")) {
    setEffortOptions(select, null, preferred);
    select.disabled = true;
    apply(preferred || "");
    try {
      const result = await apiPost("/api/v2/llm/reasoning", { model: id, reasoningFormat: format });
      if (profileRequests.get(select) !== token) return;
      profile = result.ok ? result.body : null;
      // ID-only guesses must not erase a saved gateway-specific setting while /models loads.
      if (!model && format === "auto" && preferred && (!profile?.reasoningEfforts?.length ||
          (preferred.includes(":") && !preferred.startsWith(profile.reasoningFormat + ":")))) profile = null;
    } catch {
      if (profileRequests.get(select) !== token) return;
      profile = null;
    }
  }
  const allowManual = !state.legacyServer && Boolean(id) && format === "auto" && select === $("reasoning-effort-select");
  apply(setEffortOptions(select, profile, preferred, allowManual), profile);
}

function renderComposerModel(preferred, editing = false) {
  const input = $("model-input");
  const id = input.value.trim();
  const select = $("model-select");
  const model = state.llmModels.find(item => item.id === id);
  select.value = model ? id : "";
  input.hidden = Boolean(model) && !editing;
  const format = id === state.llmConfig?.defaultModel ? state.llmConfig.reasoningFormat || "auto" : "auto";
  const effort = $("reasoning-effort-select");
  void renderReasoning(effort, model, id, format, preferred, (value, profile) => {
    state.reasoningEffort = value;
    $("reasoning-setup-btn").hidden = state.legacyServer || !id || profile === undefined ||
      Boolean(profile?.reasoningEfforts?.length) || format !== "auto";
  });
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
    state.llmConfig = await apiGet("/api/v2/llm/config", 8000);
    outlookController?.renderOcrStatus();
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
  const select = $("llm-default-effort");
  if (!settingsDraft.formatEdited) {
    const saved = state.llmConfig;
    const same = id === saved?.defaultModel && $("llm-base-url").value.trim() === saved.baseUrl;
    $("llm-reasoning-format").value = same ? saved.reasoningFormat || "auto" : "auto";
  }
  const format = $("llm-reasoning-format").value;
  void renderReasoning(select, model, id, format, preferred, (_, profile) => {
    const facts = [];
    if (model?.ownedBy) facts.push("제공자 " + model.ownedBy);
    if (model?.contextLength) facts.push("컨텍스트 " + model.contextLength.toLocaleString("ko-KR") + " 토큰");
    if (id) facts.push(format === "effort" ? manualEffortHint : select.title);
    if (profile?.defaultReasoningEffort) facts.push("서버 기본값 " + profile.defaultReasoningEffort);
    $("llm-model-capabilities").textContent = facts.join(" · ");
  });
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
  $("llm-key-status").textContent = clearing ? "적용하면 현재 키를 지웁니다."
    : $("llm-api-key").value ? "새 키를 적용합니다."
    : canReuse && !$("llm-reuse-key").checked ? "새 엔드포인트 연결을 키 없이 확인합니다."
    : config?.hasApiKey ? `현재 키 유지 (${config.apiKeyPreview || "••••"})`
    : "키 없음 (로컬 프록시는 비워둬도 됨)";
}

function ocrConnection() {
  return {
    ocrMode: $("llm-ocr-mode").value,
    ocrBaseUrl: $("llm-ocr-base-url").value.trim(),
    ocrApiKey: $("llm-ocr-api-key").value.trim(),
    clearOcrApiKey: $("llm-ocr-clear-key").checked,
    ocrReuseMainKey: $("llm-ocr-reuse-key").checked,
    ocrModel: $("llm-ocr-model-input").value.trim(),
  };
}

function renderOcrSettings() {
  const config = state.llmConfig;
  const fields = $("llm-ocr-llm-fields");
  const draft = ocrConnection();
  fields.hidden = fields.disabled = draft.ocrMode !== "llm";
  if (fields.hidden) return;
  const main = $("llm-base-url").value.trim().replace(/\/+$/, "");
  const url = (draft.ocrBaseUrl || main).replace(/\/+$/, "");
  const retained = config.ocrHasApiKey && !draft.clearOcrApiKey && url === config.ocrEffectiveBaseUrl;
  const separate = url !== main && !retained && !draft.ocrApiKey;
  $("llm-ocr-reuse-label").hidden = !separate;
  if (!separate) $("llm-ocr-reuse-key").checked = false;
  $("llm-ocr-api-key").disabled = draft.clearOcrApiKey;
  const mainKey = !draftConnection().clearApiKey && (config.hasApiKey || $("llm-api-key").value.trim());
  const keyStatus = draft.ocrApiKey ? "새 전용 키를 사용합니다."
    : retained ? `전용 키 유지 (${config.ocrApiKeyPreview})`
    : mainKey && (!separate || draft.ocrReuseMainKey) ? "기본 API 키를 사용합니다."
    : "API 키 없이 연결합니다.";
  $("llm-ocr-key-status").textContent = (config.ocrHasApiKey && !retained && !draft.ocrApiKey
    ? "저장된 전용 키를 지웁니다. " : "") + keyStatus;
}

function resetOcrCatalog() {
  settingsDraft.ocrRevision++;
  $("llm-ocr-fetch-models-btn").disabled = false;
  $("llm-ocr-models-status").textContent = "";
  setModelOptions($("llm-ocr-model-select"), [], "");
  $("llm-ocr-model-input").hidden = false;
  renderOcrSettings();
}

async function probeOcrModels() {
  if (!$("llm-base-url").reportValidity() || !$("llm-ocr-base-url").reportValidity()) return;
  const draft = settingsDraft;
  const revision = ++draft.ocrRevision;
  const button = $("llm-ocr-fetch-models-btn");
  const status = $("llm-ocr-models-status");
  button.disabled = true;
  status.textContent = "OCR 모델 목록을 확인하는 중…";
  delete status.dataset.tone;
  try {
    const result = await apiPost("/api/v2/llm/models", { ...draftConnection(), ...ocrConnection(), target: "ocr" });
    if (settingsDraft !== draft || revision !== draft.ocrRevision) return;
    if (!result.ok || !result.body.ok) throw new Error(result.body.error || `HTTP ${result.status}`);
    const models = result.body.models || [];
    const input = $("llm-ocr-model-input");
    const select = $("llm-ocr-model-select");
    setModelOptions(select, models, input.value.trim());
    input.hidden = Boolean(select.value);
    status.textContent = models.length ? `${models.length}개 모델 · 이미지 지원 여부를 확인하세요.` : modelCount(models);
  } catch (err) {
    if (settingsDraft !== draft || revision !== draft.ocrRevision) return;
    status.textContent = "OCR 연결 확인 실패 · " + err.message;
    status.dataset.tone = "error";
  } finally {
    if (settingsDraft === draft && revision === draft.ocrRevision) button.disabled = false;
  }
}

function syncPreset() {
  const preset = $("llm-preset-select");
  const url = $("llm-base-url").value.trim().replace(/\/+$/, "");
  preset.value = Array.from(preset.options).some(option => option.value === url) ? url : "";
}

async function openLlmSettings() {
  if (!state.llmConfig) {
    try {
      state.llmConfig = await apiGet("/api/v2/llm/config", 8000);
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
  $("llm-storage-note").textContent = state.mode === "wiki"
    ? "API 키를 포함한 설정을 이 위키의 state/studio_llm_config.json에 저장합니다."
    : "읽기 전용 프로젝트입니다. 이 설정은 서버를 종료할 때까지 적용됩니다.";
  $("llm-save-btn").textContent = state.mode === "wiki" ? "저장 및 적용" : "이번 세션에 적용";
  settingsDraft = { models: state.llmModels, usesSavedCatalog: true, revision: 0, ocrRevision: 0 };
  $("llm-base-url").value = config?.baseUrl || "";
  syncPreset();
  $("llm-clear-key").disabled = !config?.hasApiKey;
  renderKeyStatus();
  $("llm-ocr-mode").value = config.ocrMode || "off";
  $("llm-ocr-base-url").value = config.ocrBaseUrl || "";
  $("llm-ocr-model-input").value = config.ocrModel || "";
  $("llm-ocr-clear-key").disabled = !config.ocrHasApiKey;
  $("llm-ocr-reuse-key").checked = Boolean(config.ocrReuseMainKey);
  resetOcrCatalog();
  $("llm-reasoning-format").value = config?.reasoningFormat || "auto";
  $("llm-custom-model").value = config?.defaultModel || "";
  renderDraftCatalog(catalogStatus, config?.defaultReasoningEffort || "");
  $("llm-save-status").textContent = "";
  $("llm-fetch-models-btn").disabled = false;
  $("llm-settings-dialog").showModal();
}

function invalidateDraftCatalog() {
  resetOcrCatalog();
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
  const ocrMode = $("llm-ocr-mode").value;
  const ocr = ocrMode === "llm" ? ocrConnection() : { ocrMode, clearOcrApiKey: $("llm-ocr-clear-key").checked };
  const payload = { ...draftConnection(), ...ocr, defaultModel: $("llm-custom-model").value.trim(),
    reasoningFormat: $("llm-reasoning-format").value,
    defaultReasoningEffort: $("llm-default-effort").value, persist: state.mode === "wiki" };
  $("llm-settings-fields").disabled = true;
  $("llm-settings-cancel").disabled = true;
  $("llm-close-btn").disabled = true;
  $("llm-save-btn").disabled = true;
  $("llm-save-status").textContent = "적용 중…";
  try {
    const result = await apiPost("/api/v2/llm/config", payload);
    if (!result.ok) throw new Error(result.body.error || `HTTP ${result.status}`);
    ++catalogRevision;
    state.llmConfig = result.body;
    outlookController?.renderOcrStatus();
    if (state.mode === "wiki") void refreshRawBoard().catch(err => showToast(err.message, "error"));
    state.llmModels = draft.models;
    catalogStatus = modelCount(draft.models);
    $("model-input").value = result.body.defaultModel || "";
    updateComposerCatalog(result.body.defaultReasoningEffort || "");
    $("llm-settings-dialog").close();
    showToast(payload.persist ? "LLM API 설정을 저장했습니다." : "이번 세션에 API 설정을 적용했습니다.");
    if (!draft.models.length) void refreshModelCatalog();
    void refreshDiagnostics();
  } catch (err) {
    $("llm-save-status").textContent = "적용 실패 · " + err.message;
  } finally {
    $("llm-settings-fields").disabled = false;
    $("llm-settings-cancel").disabled = false;
    $("llm-close-btn").disabled = false;
    $("llm-save-btn").disabled = false;
  }
}

const onnxFieldIds = {
  modelPath: "onnx-model-path", tokenizerPath: "onnx-tokenizer-path", pooling: "onnx-pooling-select",
  maxSequenceLength: "onnx-max-seq-input", batchSize: "onnx-batch-size-input", outputIndex: "onnx-output-index-input",
  queryPrefix: "onnx-query-prefix-input", documentPrefix: "onnx-doc-prefix-input", padTokenId: "onnx-pad-token-input",
};
let onnxConfig = null;
let onnxBusy = false;
let savedOnnxFields = "";
let savedOnnxName = "";
// An explicit choice applies to the next rebuild, independently of model settings.
let pendingPassages;

function passageStatusLabel(passages, totalWindows) {
  if (passages?.state === "off") return "꺼짐";
  if (passages?.state === "stale") return "갱신 필요";
  if (passages?.state === "indexed") {
    const windows = retrievalCount(totalWindows ?? passages.windows);
    return windows == null ? "사용 중" : `사용 중 · 추가 구간 ${windows}개`;
  }
  return "상태 미확인";
}

function writeOnnxFields(values) {
  for (const [key, value] of Object.entries(values)) {
    $(onnxFieldIds[key]).value = value ?? "";
  }
}

function readOnnxFields() {
  const fields = {};
  for (const [key, id] of Object.entries(onnxFieldIds)) {
    const input = $(id);
    fields[key] = input.type === "number" ? (input.value === "" ? null : input.valueAsNumber) : input.value;
  }
  fields.modelPath = fields.modelPath.trim();
  fields.tokenizerPath = fields.tokenizerPath.trim();
  return fields;
}

function onnxProfileName() {
  return $("onnx-profile-name").value.trim().normalize("NFC");
}

function onnxDraftChanged() {
  return JSON.stringify(readOnnxFields()) !== savedOnnxFields ||
    onnxProfileName() !== savedOnnxName;
}

function updateOnnxControls() {
  const disabled = onnxBusy || !onnxConfig;
  const dirty = onnxDraftChanged();
  const off = onnxConfig?.disabled === true;
  const selected = $("onnx-profile-select").value;
  $("onnx-fields").disabled = disabled;
  $("onnx-save-btn").disabled = disabled;
  $("onnx-save-only-btn").disabled = disabled || !onnxProfileName() || onnxProfileName() === onnxConfig?.activeProfile;
  $("onnx-save-btn").textContent = off ? "저장 및 켜기" : "저장 및 적용";
  $("onnx-clear-btn").disabled = disabled || (!onnxConfig?.configured && !onnxConfig?.modelPath);
  $("onnx-toggle-btn").textContent = off ? "임베딩 켜기" : "임베딩 끄기";
  $("onnx-activate-btn").disabled = disabled || !selected || (!off && selected === onnxConfig?.activeProfile);
  $("onnx-delete-btn").disabled = disabled || !selected;
  $("onnx-reindex-btn").disabled = disabled || !onnxConfig?.configured || off || dirty;
  $("onnx-reindex-btn").title = dirty ? "변경한 설정을 먼저 저장하세요." : "";
  $("onnx-draft-status").textContent = !onnxConfig ? "" :
    dirty ? "편집 중인 설정은 아직 적용되지 않았습니다. 모델을 변경한 후에는 벡터를 재임베딩하세요." :
    !off && !onnxConfig.configured && onnxConfig.profiles?.length ?
      "저장한 프로필을 선택하고 ‘적용’을 누르면 재임베딩할 수 있습니다." :
    !off && onnxConfig.configured && onnxConfig.sqliteConfigured === false ?
      "처음 재임베딩할 때 이 위키의 검색 색인을 자동으로 준비합니다." :
    !off && onnxConfig.status?.state === "stale" ? "현재 모델에 맞춰 벡터를 재임베딩하세요." : "";
  for (const card of $("onnx-model-list").children) {
    const selected = card.dataset.modelPath === $("onnx-model-path").value &&
      card.dataset.tokenizerPath === $("onnx-tokenizer-path").value;
    card.classList.toggle("is-selected", selected);
    card.setAttribute("aria-pressed", String(selected));
  }
}

function renderOnnxConfig(config) {
  onnxConfig = config;
  const status = config.status || {};
  const overrides = Object.keys(config.envOverrides || {});
  const hasProfiles = Array.isArray(config.profiles);
  $("onnx-profiles").hidden = !hasProfiles;
  $("onnx-profile-editor").hidden = !hasProfiles;
  $("onnx-profile-library").hidden = !config.profiles?.length;
  const select = $("onnx-profile-select");
  if (hasProfiles) {
    select.replaceChildren(new Option("프로필 선택", ""), ...config.profiles.map(profile =>
      new Option(profile.name, profile.name)));
    select.value = config.activeProfile || "";
    $("onnx-profile-help").textContent = config.disabled
      ? "키워드와 문서 링크로 검색합니다. 프로필을 적용하면 임베딩이 켜집니다."
      : "이 기기의 외부 모델을 연결하세요. 임베딩을 끄면 키워드와 문서 링크로 검색합니다.";
  }
  savedOnnxName = overrides.length ? "" : config.activeProfile || "";
  $("onnx-profile-name").value = savedOnnxName;
  const passageState = status.passages?.state;
  $("onnx-passages-input").checked = pendingPassages ?? ["indexed", "stale"].includes(passageState);
  $("onnx-passages-status").textContent = passageStatusLabel(status.passages);
  $("onnx-passages-status").dataset.state = passageState || "unknown";
  const name = onnxModelName({...status, activeProfile: config.activeProfile, modelPath: config.modelPath});
  let label = "미설정";
  if (config.disabled) label = "임베딩 꺼짐";
  else if (status.state === "empty") label = "검색 색인 준비됨 · 문서 추가 대기";
  else if (status.available) label = [
    "준비 완료",
    status.vectors != null && `기본 위키 벡터 ${documentCount(status.vectors)}`,
    status.extra?.state === "indexed" && `원문·추가 위키 벡터 ${documentCount(status.extra.documents)}`,
    status.extra?.state === "stale" && "원문·추가 위키 갱신 필요",
  ].filter(Boolean).join(" · ");
  else if (config.configured && status.modelPresent === false) label = "모델 파일 확인 필요";
  else if (config.configured && status.packages?.allReady === false) label = "패키지 설치 필요";
  else if (config.configured) label = "모델 설정됨 (재임베딩 필요)";
  else if (status.state === "unavailable") label = "ONNX 사용 불가";
  const summary = $("onnx-status-summary");
  const current = element("div", null, "onnx-current");
  current.append(element("strong", label));
  if (name) current.append(element("span", name));
  const packages = element("div", null, "onnx-package-list");
  for (const name of ["onnx", "onnxruntime", "tokenizers", "numpy"]) {
    const ready = status.packages?.[name];
    const badge = element("span", `${ready ? "✓" : "!"} ${name}`, `onnx-pkg-badge ${ready ? "is-ok" : "is-missing"}`);
    badge.setAttribute("aria-label", `${name} ${ready ? "설치됨" : "미설치"}`);
    packages.append(badge);
  }
  summary.replaceChildren(current, packages);
  if (overrides.length && !config.disabled) summary.append(element("p", `저장값보다 우선하는 환경 변수 · ${overrides.join(", ")}`));
  for (const [key, id] of Object.entries(onnxFieldIds)) {
    const field = $(id);
    field.value = config[key] ?? (key === "pooling" ? "attention_mask_mean" : field.defaultValue);
  }
  savedOnnxFields = JSON.stringify(readOnnxFields());
}

function formatOnnxSize(bytes) {
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(1)} GB`;
  if (bytes >= 1024 ** 2) return `${Math.round(bytes / 1024 ** 2)} MB`;
  if (bytes >= 1024) return `${Math.round(bytes / 1024)} KB`;
  return `${bytes} B`;
}

function selectOnnxModel(model) {
  writeOnnxFields({
    modelPath: model.modelPath, tokenizerPath: model.tokenizerPath,
    pooling: model.suggestedPooling, maxSequenceLength: model.suggestedMaxSequenceLength,
    queryPrefix: model.suggestedQueryPrefix, documentPrefix: model.suggestedDocumentPrefix,
    padTokenId: model.suggestedPadTokenId,
  });
  $("onnx-profile-name").value = "";
  $("onnx-action-status").textContent = "선택한 모델을 적용하려면 저장하세요.";
  updateOnnxControls();
}

function onnxModelCard(model) {
  const card = actionButton(null, () => selectOnnxModel(model), "onnx-model-card");
  card.dataset.modelPath = model.modelPath;
  card.dataset.tokenizerPath = model.tokenizerPath;
  card.title = model.modelPath;
  const meta = element("span", null, "onnx-model-meta");
  meta.append(element("span", formatOnnxSize(model.sizeBytes)));
  if (model.quantized) meta.append(element("span", "양자화", "onnx-model-tag"));
  meta.append(element("span", model.suggestedPooling === "cls" ? "cls" : "mean", "onnx-model-tag"));
  if (model.suggestedQueryPrefix || model.suggestedDocumentPrefix) meta.append(element("span", "접두어", "onnx-model-tag"));
  card.append(element("strong", model.name), meta);
  return card;
}

async function runOnnxAction(action, statusId = "onnx-action-status") {
  if (onnxBusy) return;
  onnxBusy = true;
  updateOnnxControls();
  try {
    await action();
  } catch (err) {
    $(statusId).textContent = err.message;
    showToast(err.message, "error");
  } finally {
    onnxBusy = false;
    updateOnnxControls();
  }
}

async function openOnnxSettings() {
  if (state.mode !== "wiki") return;
  $("onnx-settings-dialog").showModal();
  if (onnxBusy) return;
  onnxConfig = null;
  pendingPassages = undefined;
  $("onnx-settings-form").reset();
  $("onnx-profiles").hidden = true;
  $("onnx-profile-editor").hidden = true;
  $("onnx-passages-status").textContent = "";
  $("onnx-advanced-details").open = false;
  $("onnx-model-list").replaceChildren();
  $("onnx-status-summary").textContent = "설정을 불러오는 중…";
  $("onnx-action-status").textContent = "";
  $("onnx-scan-status").textContent = "";
  await runOnnxAction(async () => {
    const config = await apiGet("/api/v2/onnx/config");
    renderOnnxConfig(config);
    $("onnx-folder-input").value = config.folderPath || "";
  }, "onnx-status-summary");
}

async function scanOnnxFolder() {
  const folderPath = $("onnx-folder-input").value.trim();
  const status = $("onnx-scan-status");
  $("onnx-model-list").replaceChildren();
  if (!folderPath) {
    status.textContent = "모델을 찾을 폴더 경로를 입력하세요.";
    return;
  }
  status.textContent = "하위 폴더에서 모델을 찾는 중…";
  const res = await apiPost("/api/v2/onnx/scan-folder", { folderPath });
  if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
  const models = res.body.models;
  $("onnx-model-list").replaceChildren(...models.map(onnxModelCard));
  status.textContent = models.length ? `모델 ${models.length}개 발견 · 원하는 모델을 선택하세요.` :
    "해당 폴더에서 .onnx + tokenizer.json 쌍을 찾지 못했습니다.";
  if (res.body.truncated) status.textContent += " 스캔 한도에 도달했습니다. 하위 폴더를 지정하세요.";
}

async function pickOnnxFolder() {
  const status = $("onnx-scan-status");
  status.textContent = "폴더 선택 창을 여는 중…";
  const res = await apiPost("/api/v2/folders/pick", {}, false);
  if (res.status === 501 || res.body.unavailable) {
    status.textContent = "폴더 선택 창을 사용할 수 없습니다. 경로를 직접 입력하세요.";
    return;
  }
  if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
  if (res.body.cancelled) {
    status.textContent = "폴더 선택을 취소했습니다.";
    return;
  }
  $("onnx-folder-input").value = res.body.path;
  await scanOnnxFolder();
}

function confirmOnnx(title, detail, button) {
  const dialog = $("onnx-confirm-dialog");
  $("onnx-confirm-title").textContent = title;
  $("onnx-confirm-detail").textContent = detail;
  $("onnx-confirm-btn").textContent = button;
  dialog.returnValue = "";
  return new Promise(resolve => {
    dialog.addEventListener("close", () => resolve(dialog.returnValue === "confirm"), { once: true });
    dialog.showModal();
  });
}

async function changeOnnxConfig(payload, message) {
  const res = await apiPost("/api/v2/onnx/config", payload);
  if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
  if (payload.clear || payload.disabled) pendingPassages = undefined;
  renderOnnxConfig(res.body);
  if (payload.saveOnly) $("onnx-profile-select").value = payload.profileName;
  if (payload.activateProfile || payload.clear) {
    $("onnx-folder-input").value = res.body.folderPath || "";
    $("onnx-model-list").replaceChildren();
    $("onnx-scan-status").textContent = "";
  }
  if (!res.body.disabled && Object.keys(res.body.envOverrides || {}).length) {
    message += " 환경 변수 설정이 우선 적용됩니다.";
  }
  if (!payload.saveOnly && !res.body.disabled && res.body.configured && !res.body.status?.available) {
    message += " 모델 설정을 확인하고 벡터를 재임베딩하세요.";
  }
  $("onnx-action-status").textContent = message;
  showToast(message);
  await refreshOnnxStatus(false);
}

async function saveOnnxConfig(clear, saveOnly = false) {
  if (clear) {
    if (!await confirmOnnx("모델 연결을 해제할까요?", "현재 위키의 연결 설정만 지웁니다. 프로필과 모델 파일은 유지됩니다.", "연결 해제")) return;
    return changeOnnxConfig({ clear: true }, "모델 연결 설정을 해제했습니다.");
  }
  const payload = readOnnxFields();
  const name = onnxProfileName();
  if (saveOnly && (!name || !Array.isArray(onnxConfig?.profiles) || name === onnxConfig.activeProfile)) {
    throw new Error("현재 연결과 다른 프로필 이름을 입력하세요.");
  }
  if (name && Array.isArray(onnxConfig?.profiles)) {
    if (Array.from(name).length > 64 || /\p{Cc}/u.test(name)) {
      throw new Error("프로필 이름은 제어 문자 없이 64자 이내로 입력하세요.");
    }
    if (onnxConfig.profiles.some(profile => profile.name === name) &&
        !await confirmOnnx("프로필을 덮어쓸까요?", `‘${name}’에 현재 파일 경로와 고급 설정을 저장합니다.`,
          saveOnly ? "프로필만 저장" : "저장 및 적용")) return;
    payload.profileName = name;
  }
  if (saveOnly) return changeOnnxConfig({ ...payload, saveOnly }, `‘${name}’ 프로필만 저장했습니다. 현재 연결은 유지됩니다.`);
  return changeOnnxConfig(payload, "이 위키의 ONNX 모델 설정을 저장했습니다.");
}

async function selectOnnxProfile(action) {
  const name = $("onnx-profile-select").value;
  const dirty = onnxDraftChanged();
  if (action === "delete") {
    const detail = "이 위키의 목록에서만 삭제합니다. 현재 연결과 모델 파일은 유지됩니다.";
    if (!name || !await confirmOnnx(`‘${name}’ 프로필을 삭제할까요?`, detail +
      (dirty ? " 저장하지 않은 변경 사항은 사라집니다." : ""), "삭제")) return;
    return changeOnnxConfig({ deleteProfile: name }, "프로필을 삭제했습니다.");
  }
  if (dirty && !await confirmOnnx("저장하지 않은 설정이 있습니다.", "변경 사항을 버리고 진행할까요?", "계속")) return;
  if (action === "toggle") {
    const disabled = !onnxConfig.disabled;
    return changeOnnxConfig({ disabled }, disabled
      ? "이 위키에서 임베딩을 껐습니다. 키워드와 문서 링크로 검색합니다."
      : "임베딩을 켰습니다.");
  }
  if (name) return changeOnnxConfig({ activateProfile: name }, `‘${name}’ 프로필을 적용했습니다.`);
}

async function refreshOnnxStatus(reloadConfig) {
  try {
    if (reloadConfig) renderOnnxConfig(await apiGet("/api/v2/onnx/config"));
    await refreshRetrievalStatus();
  } catch (err) {
    $("onnx-action-status").textContent += ` 상태를 새로 고치지 못했습니다. ${err.message}`;
  }
}

function formatDurationSec(ms) {
  const sec = Math.max(0, Math.round((Number(ms) || 0) / 1000));
  if (sec < 60) return `${sec}초`;
  const mins = Math.floor(sec / 60);
  const rem = sec % 60;
  return rem ? `${mins}분 ${rem}초` : `${mins}분`;
}

function formatOnnxReindexProgress(progress) {
  if (!progress || !progress.running) return null;
  const label = progress.label || "저장된 모델로 벡터를 생성하고 있습니다.";
  const hasTotal = Number.isInteger(progress.total) && progress.total > 0;
  const completed = Math.max(0, Number(progress.completed) || 0);
  const status = hasTotal ? `${label} (${completed} / ${progress.total})` : label;
  const parts = [];
  if (progress.stageIndex > 0 && progress.stageTotal > 0) {
    parts.push(`${progress.stageIndex}/${progress.stageTotal} 단계`);
  }
  if (hasTotal) {
    const pct = progress.percent != null ? progress.percent : Math.min(100, Math.round((completed * 100) / progress.total));
    parts.push(`${pct}%`);
  }
  if (progress.elapsedMs >= 1000) {
    parts.push(`경과 ${formatDurationSec(progress.elapsedMs)}`);
  }
  if (hasTotal && completed > 0 && completed < progress.total && progress.elapsedMs >= 1500) {
    const remainingMs = (progress.elapsedMs / completed) * (progress.total - completed);
    if (remainingMs >= 1000 && remainingMs < 3600_000) {
      parts.push(`남은 약 ${formatDurationSec(remainingMs)}`);
    }
  }
  return {
    status,
    meta: parts.join(" · "),
    determinate: hasTotal,
    value: hasTotal ? Math.min(completed, progress.total) : 0,
    max: hasTotal ? progress.total : 100,
  };
}

function renderOnnxReindexProgress(progress) {
  const wrap = $("onnx-reindex-progress-wrap");
  const bar = $("onnx-reindex-progress");
  const meta = $("onnx-reindex-progress-meta");
  const view = formatOnnxReindexProgress(progress);
  if (!view) {
    if (wrap) wrap.hidden = true;
    if (meta) meta.textContent = "";
    return;
  }
  if (wrap) wrap.hidden = false;
  if (bar) {
    bar.max = view.max;
    if (view.determinate) bar.value = view.value;
    else bar.removeAttribute?.("value");
  }
  if (meta) meta.textContent = view.meta;
  $("onnx-action-status").textContent = view.status;
}

async function reindexOnnx() {
  const button = $("onnx-reindex-btn");
  button.textContent = "벡터 생성 중…";
  let active = true;
  let pollTimer = 0;
  renderOnnxReindexProgress({ running: true, label: "저장된 모델로 벡터를 생성하고 있습니다.", completed: 0, total: null, elapsedMs: 0 });
  async function pollProgress() {
    if (!active) return;
    try {
      const status = await apiGet("/api/v2/onnx/reindex/status", 4000);
      if (active && status?.running) renderOnnxReindexProgress(status);
    } catch { /* Keep current progress display until completion. */ }
    if (active) pollTimer = setTimeout(pollProgress, 400);
  }
  pollTimer = setTimeout(pollProgress, 250);
  try {
    const res = await apiPost("/api/v2/onnx/reindex", pendingPassages == null ? {} : { passages: pendingPassages });
    const result = res.body;
    const ready = res.ok && result.status === "ready";
    if (ready) pendingPassages = undefined;
    const counts = [
      result.schemaCreated ? "검색 색인 준비 및 벡터 생성 완료" : "벡터 생성 완료",
      result.vectors != null && `기본 위키 ${documentCount(result.vectors)}`,
      result.extra?.documents != null && `원문·추가 위키 ${documentCount(result.extra.documents)}`,
      result.passages?.windows != null && `추가 구간 ${documentCount(result.passages.windows)}`,
    ];
    const message = ready ? counts.filter(Boolean).join(" · ") :
      result.error || result.reason || (result.status === "skipped" ? "벡터 생성을 건너뛰었습니다." : `벡터 생성 실패 (HTTP ${res.status})`);
    $("onnx-action-status").textContent = message;
    showToast(message, ready || result.status === "skipped" ? "info" : "error");
    await refreshOnnxStatus(true);
  } finally {
    active = false;
    clearTimeout(pollTimer);
    renderOnnxReindexProgress(null);
    button.textContent = "벡터 재임베딩";
  }
}

async function readStartup() {
  const session = await apiGet("/api/v2/session", 8000);
  let info = session.startup;
  if (!info) {
    // Support a server that was already running when the checkout changed.
    const [health, registry] = await Promise.all([
      apiGet("/api/v2/health", 8000), apiGet("/api/v2/graphs", 8000),
    ]);
    info = { mode: health.mode, workspaceRoot: health.workspaceRoot, graphs: registry.graphs };
    state.health = health;
  }
  if (!session.token || !info.workspaceRoot || !["wiki", "project"].includes(info.mode) ||
      !Array.isArray(info.graphs)) throw new Error("작업실 세션 정보가 올바르지 않습니다.");
  state.mode = info.mode;
  state.workspaceRoot = info.workspaceRoot;
  state.graphs = info.graphs;
  state.token = session.token;
  state.legacyServer = !session.startup;
}

async function loadEngineStatus() {
  const health = state.health || await apiGet("/api/v2/health", 8000);
  state.health = health;
  outlookController?.renderOcrStatus();
  const engines = health.extraction;
  if (!engines) return;
  const engine = /^kordoc-\d/.test(engines.kordoc) ? "kordoc 연결됨" : "kordoc 필요";
  const ocr = engines.ocr?.startsWith("vision-llm-") ? "멀티모달 LLM OCR"
    : engines.ocr === "off" ? "OCR 꺼짐" : engines.ocr === "unavailable" ? "OCR 설치 확인 필요" : "로컬 OCR 켜짐";
  $("optional-formats").textContent = `HWP · HWPX · HML · HWPML · XLS · XLSX (${engine}) · PNG · JPG · WebP · GIF · BMP (${ocr})`;
}

async function bootstrap() {
  document.dispatchEvent(new Event("studio:boot"));
  $("llm-settings-btn").disabled = true;
  $("status-llm-settings-btn").disabled = true;
  try {
    await readStartup();
  } catch (err) {
    $("health-pill").textContent = "연결 실패";
    $("health-pill").classList.add("error");
    $("workspace-root").textContent = "작업실 연결 실패";
    $("startup-message").textContent = `서버 연결을 확인할 수 없습니다. ${err.message}`;
    $("startup-notice").hidden = false;
    return;
  }

  const modeBadge = $("mode-badge");
  modeBadge.textContent = state.mode === "wiki" ? "위키" : "읽기 전용";
  modeBadge.classList.toggle("readonly", state.mode !== "wiki");
  $("workspace-root").textContent = state.workspaceRoot.split(/[\\/]/).filter(Boolean).pop() || state.workspaceRoot;
  $("workspace-root").title = state.workspaceRoot;
  $("health-pill").textContent = "연결됨";
  $("health-pill").classList.add("ok");
  const hasIngest = state.mode === "wiki" && state.graphs.some(g => g.id === "wiki_ingest");
  $("tab-ingest").disabled = !hasIngest;
  $("tab-email").disabled = !hasIngest;
  trackerController.setAvailable(state.mode === "wiki" && !state.legacyServer);
  $("raw-dropzone").hidden = !hasIngest;
  $("runs-section").classList.toggle("hidden", !hasIngest);
  $("onnx-settings-btn").hidden = state.mode !== "wiki";
  $("status-onnx-settings-btn").hidden = $("onnx-settings-btn").hidden;
  $("refresh-fts-btn").hidden = state.mode !== "wiki";
  $("chat-scope-bar").hidden = state.mode !== "wiki";
  syncSourceScopeChips();
  intakeController.setIntakeBusy(false);
  if (state.legacyServer) {
    $("llm-reasoning-format").disabled = true;
    showToast("이전 버전의 서버에 연결됐습니다. 새 기능을 사용하려면 Studio를 다시 실행하세요.");
  }

  // Load each panel independently. An optional failure must not relabel
  // a valid session as disconnected or prevent the other controls working.
  void loadLlmSettings();
  void loadLintTools();
  void loadEngineStatus().catch(() => {
    $("optional-formats").textContent = "선택 문서 형식과 OCR 상태를 확인하지 못했습니다.";
  });
  const panels = [
    ["문서", refreshFiles], ["대화", refreshConversations], ["검색", refreshRetrievalStatus],
    ["지식 맵", refreshGraph], ["건강 점검", refreshLatestLint],
  ];
  if (hasIngest) panels.push(["위키 추가 기록", refreshRuns], ["원문", refreshRawBoard]);
  if (!$("tab-tracker").hidden) panels.push(["주간 트래커", trackerController.refresh]);
  for (const [label, refresh] of panels) {
    void refresh().catch(err => showToast(`${label} 불러오기 실패 · ${err.message}`, "error"));
  }
  updatePromoteButtonVisibility();
}

const LAYOUT_STORAGE_PREFIX = "doctology.v2.layout.";
const CHAT_SCOPE_STORAGE_KEY = "doctology.v2.chatScope";

function loadSavedSourceScope() {
  try {
    const raw = JSON.parse(localStorage.getItem(CHAT_SCOPE_STORAGE_KEY) || "null");
    if (!raw || typeof raw !== "object") return;
    const next = {
      general: raw.general !== false,
      email: raw.email !== false,
      wiki: raw.wiki !== false,
      raw: raw.raw !== false,
    };
    if ((next.general || next.email) && (next.wiki || next.raw)) {
      state.sourceScope = next;
    }
  } catch { /* Default all-on scope remains available. */ }
}

function syncSourceScopeChips() {
  for (const [id, key] of [
    ["scope-general-btn", "general"],
    ["scope-email-btn", "email"],
    ["scope-wiki-btn", "wiki"],
    ["scope-raw-btn", "raw"],
  ]) {
    const btn = $(id);
    if (!btn) continue;
    const on = Boolean(state.sourceScope[key]);
    btn.classList.toggle("active", on);
    btn.setAttribute("aria-pressed", String(on));
  }
}

function toggleSourceScope(key) {
  const next = { ...state.sourceScope, [key]: !state.sourceScope[key] };
  if (!(next.general || next.email) || !(next.wiki || next.raw)) {
    showToast("출처(일반 자료/이메일)와 층위(위키/원문)는 각각 최소 1개 이상 선택해야 합니다.");
    return;
  }
  state.sourceScope = next;
  syncSourceScopeChips();
  try { localStorage.setItem(CHAT_SCOPE_STORAGE_KEY, JSON.stringify(next)); } catch { /* Session scope remains active. */ }
}

const PANEL_RESIZE_BOUNDS = {
  left: { min: 180, max: 420, varName: "--left-custom-width", suffix: "left-width" },
  right: { min: 260, max: 640, varName: "--right-custom-width", suffix: "right-width" },
};
const PANEL_CENTER_MIN = 360;
const PANEL_RESIZER_PX = 6;

function clampPanelWidth(side, width, totalWidth, otherWidth = 0, resizerCount = 2) {
  const spec = PANEL_RESIZE_BOUNDS[side];
  const parsed = Number(width);
  if (!spec || !Number.isFinite(parsed)) return null;
  let upper = spec.max;
  if (Number.isFinite(totalWidth) && totalWidth > 0) {
    const available = totalWidth - Math.max(0, otherWidth) - resizerCount * PANEL_RESIZER_PX - PANEL_CENTER_MIN;
    upper = Math.min(upper, Math.max(spec.min, Math.floor(available)));
  }
  return Math.round(Math.min(upper, Math.max(spec.min, parsed)));
}

/* ---------- Event Listeners ---------- */

readerController = createReaderController({
  $,
  state,
  markdown,
  element,
  actionButton,
  apiGet,
  apiPost,
  showToast,
  knownPathSet,
  enhanceCodeBlocks,
  renderGraphPanel,
  reducedMotion,
  openDocumentProxy: (...args) => openDocument(...args),
});

const trackerDeck = $("tracker-deck-host")
  ? createTrackerPipelineDeck($("tracker-deck-host"), { onSelectPath: openDocument })
  : null;
const trackerController = createTrackerController({
  $,
  state,
  element,
  actionButton,
  apiGet,
  apiPost,
  readEvents,
  showToast,
  openDocument,
  copyText,
  trackerDeck,
  onChat: query => {
    switchTab("chat");
    const input = $("chat-input");
    input.value = query;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    input.focus();
  },
});

outlookController = createOutlookController({
  $,
  state,
  element,
  actionButton,
  clearElement,
  apiGet,
  apiPost,
  readEvents,
  showToast,
  openDocument,
  refreshFiles: async () => {
    await refreshFiles();
    void trackerController.refresh();
  },
  refreshRawBoard,
  switchTab,
  onSelectExportedForIngest: exportedSet => {
    state.selectedRaw = new Set(exportedSet);
    previewSelection = true;
    document.querySelector('.filter-btn[data-filter="attention"]')?.click();
    updateSelection(true);
  },
});

intakeController = createIntakeController({
  $,
  state,
  apiPost,
  actionButton,
  showToast,
  reportError,
  supportedRawFile,
  binaryRawFile,
  batchBudget,
  refreshFiles,
  refreshRawBoard,
  refreshCoverageAfterWrite,
  renderRawSourceChecklist,
  onPreviewSelection: () => { previewSelection = true; },
  getPromotingChat: () => promotingChat,
  setPromotingChat: value => { promotingChat = value; },
  updatePromoteButtonVisibility,
  updateSelection,
  switchTab,
  createMiniCard,
  buildFromChatSource,
});

chatController = createChatController({
  $,
  state,
  element,
  actionButton,
  copyButton,
  clearElement,
  apiGet,
  apiPost,
  readEvents,
  showToast,
  reportError,
  openDocument,
  citationRow,
  answerMarkdown,
  formatAnswerForCopy,
  appendUsageBar,
  renderGraphPanel,
  renderReceiptsInspector,
  updatePromoteButtonVisibility,
  promoteActiveConversation,
  refreshConversations,
  switchTab,
  destroyMiniLooms,
  restoreMiniCards,
  chatLoomCards,
  nearChatBottom,
  reducedMotion,
});

ingestController = createIngestController({
  $,
  state,
  element,
  actionButton,
  clearElement,
  apiGet,
  apiPost,
  readEvents,
  showToast,
  reportError,
  openDocument,
  switchTab,
  setIngestStage,
  ingestLabel,
  setStatusBadge,
  boardOptions,
  updateSelection,
  updatePromoteButtonVisibility,
  renderGraphPanel,
  refreshGraph,
  refreshFiles,
  refreshRawBoard,
  refreshRuns,
  refreshRetrievalStatus,
  runWikiLint,
  createKnowledgeLoom,
  ingestLoom,
  pipelineDeck,
  visibleMiniLooms,
  chatLoomCards,
  setPreviewSelection: value => { previewSelection = value; },
  getPromotingChat: () => promotingChat,
  runIngestProxy: (...args) => runIngest(...args),
});

const panelToggleSetters = {};
let panelResizers = null;
for (const [id, className, inverted] of [
  ["toggle-left-panel-btn", "left-collapsed", true],
  ["toggle-right-panel-btn", "right-collapsed", true],
  ["toggle-panel-width-btn", "wide-panels", false],
]) {
  const button = $(id);
  const shell = $("studio-shell");
  const prefName = LAYOUT_STORAGE_PREFIX + className;
  function setPanel(active) {
    shell.classList.toggle(className, active);
    button.setAttribute("aria-pressed", String(inverted ? !active : active));
  }
  panelToggleSetters[className] = (active, persist = true) => {
    setPanel(active);
    if (persist) {
      try { localStorage.setItem(prefName, String(active)); } catch { /* Session layout remains available. */ }
    }
  };
  try { setPanel(localStorage.getItem(prefName) === "true"); } catch { setPanel(false); }
  button.addEventListener("click", () => {
    const active = !shell.classList.contains(className);
    if (className === "wide-panels") panelResizers?.resetCustomPanelWidths({ persist: true });
    panelToggleSetters[className](active, true);
    if (className === "right-collapsed" || className === "wide-panels") {
      requestAnimationFrame(() => panelResizers?.refreshGraphAfterResize());
    }
  });
}

const GRAPH_COLLAPSE_PREF = LAYOUT_STORAGE_PREFIX + "graph-collapsed";
function setGraphCollapsed(collapsed, { persist = false } = {}) {
  const view = $("inspector-graph-view");
  const frame = $("graph-frame");
  const btn = $("graph-collapse-btn");
  const next = Boolean(collapsed);
  view.classList.toggle("graph-collapsed", next);
  frame.hidden = next;
  btn.setAttribute("aria-expanded", String(!next));
  const label = next ? "전체 지식 그래프 펼치기" : "전체 지식 그래프 접기";
  btn.setAttribute("aria-label", label);
  btn.title = label;
  if (persist) {
    try { localStorage.setItem(GRAPH_COLLAPSE_PREF, String(next)); } catch { /* Session layout remains available. */ }
  }
  if (!next && view.classList.contains("active")) {
    requestAnimationFrame(() => renderGraphPanel());
  }
}
try { setGraphCollapsed(localStorage.getItem(GRAPH_COLLAPSE_PREF) === "true"); } catch { setGraphCollapsed(false); }
function toggleGraphCollapsed() {
  setGraphCollapsed(!$("inspector-graph-view").classList.contains("graph-collapsed"), { persist: true });
}
$("graph-collapse-btn").addEventListener("click", toggleGraphCollapsed);
$("graph-title-copy").addEventListener("click", toggleGraphCollapsed);

panelResizers = setupPanelResizers({
  $,
  state,
  layoutStoragePrefix: LAYOUT_STORAGE_PREFIX,
  panelResizeBounds: PANEL_RESIZE_BOUNDS,
  clampPanelWidth,
  panelToggleSetters,
  renderGraphPanel,
});

for (const button of $("lint-filter-bar").children) {
  button.addEventListener("click", () => {
    state.lintFilter = button.dataset.filter;
    for (const item of $("lint-filter-bar").children) item.setAttribute("aria-pressed", String(item === button));
    renderLintReport(state.latestLint);
  });
}

$("tab-chat").addEventListener("click", () => switchTab("chat"));
$("tab-ingest").addEventListener("click", () => {
  if (!$("tab-ingest").disabled) switchTab("ingest");
});
$("tab-email").addEventListener("click", () => {
  if (!$("tab-email").disabled) switchTab("email");
});
outlookController.bindEvents();
$("tab-tracker").addEventListener("click", () => switchTab("tracker"));
trackerController.bindEvents();
$("file-filter").addEventListener("input", () => {
  ++fileListRequest;
  clearTimeout(fileFilterTimer);
  $("files-prev").disabled = $("files-next").disabled = true;
  fileFilterTimer = setTimeout(() => refreshFiles().catch(reportError), 180);
});
$("files-prev").addEventListener("click", () => {
  const { offset, limit } = state.filePage;
  refreshFiles(Math.max(0, offset - limit)).catch(reportError);
});
$("files-next").addEventListener("click", () => refreshFiles(state.filePage.nextOffset).catch(reportError));
$("refresh-files-btn").addEventListener("click", () => refreshFiles().catch(reportError));
$("refresh-runs-btn").addEventListener("click", () => refreshRuns().catch(reportError));

$("new-chat-btn").addEventListener("click", newConversation);
$("delete-dialog").addEventListener("close", () => {
  if ($("delete-dialog").returnValue === "delete") deleteConversation();
});
$("upload-raw-btn").addEventListener("click", () => $("raw-file-upload").click());
$("upload-folder-btn").addEventListener("click", () => $("raw-folder-upload").click());
for (const id of ["raw-file-upload", "raw-folder-upload"]) {
  $(id).addEventListener("change", ({ target }) => {
    const files = intakeController.pickedFiles(target.files);
    target.value = "";
    if (files.length) void intakeController.uploadCollectedFiles(() => files);
  });
}

const dropzone = $("raw-dropzone");
let dragDepth = 0;
for (const type of ["dragenter", "dragover", "dragleave", "drop"]) {
  dropzone.addEventListener(type, event => {
    const transfer = event.dataTransfer;
    if (!transfer) return;
    event.preventDefault();
    if (type === "drop") {
      dragDepth = 0;
      dropzone.classList.remove("is-dragover");
      if (transfer.files.length || transfer.items?.length) {
        void intakeController.uploadCollectedFiles(failures => intakeController.droppedFiles(transfer, failures));
      }
    } else if (type === "dragleave") {
      dragDepth = Math.max(0, dragDepth - 1);
      if (!dragDepth) dropzone.classList.remove("is-dragover");
    } else if (transfer.types.includes("Files")) {
      const busy = intakeController.isBusy();
      transfer.dropEffect = busy ? "none" : "copy";
      if (type === "dragenter") dragDepth++;
      dropzone.classList.toggle("is-dragover", !busy);
    }
  });
}

$("import-folder-btn").addEventListener("click", () => {
  $("import-folder-form").reset();
  $("import-folder-status").textContent = "";
  $("import-folder-dialog").showModal();
});
for (const id of ["import-folder-close", "import-folder-cancel"]) {
  $(id).addEventListener("click", () => $("import-folder-dialog").close());
}
$("pick-import-folder-btn").addEventListener("click", () => void intakeController.pickImportFolder());
$("import-folder-form").addEventListener("submit", event => void intakeController.importLocalFolder(event));
$("import-folder-dialog").addEventListener("cancel", event => {
  if ($("import-folder-submit").disabled) event.preventDefault();
});
$("retrieval-badge").addEventListener("click", () => {
  renderDiagnostics();
  $("status-dialog").showModal();
  refreshDiagnostics();
});
$("refresh-status-btn").addEventListener("click", refreshDiagnostics);
$("refresh-fts-btn").addEventListener("click", async () => {
  const btn = $("refresh-fts-btn");
  if (btn.disabled) return;
  btn.disabled = true;
  const orig = btn.textContent;
  btn.textContent = "색인 갱신 중…";
  try {
    const res = await apiPost("/api/v2/retrieval/refresh-fts", { expectedRoot: state.workspaceRoot });
    if (!res.ok || res.body.status === "error") {
      throw new Error(res.body?.error || res.body?.rawIndexRefresh?.error || `HTTP ${res.status}`);
    }
    showToast("원문·위키 키워드(FTS) 색인을 갱신했습니다.");
    await refreshDiagnostics();
  } catch (err) {
    showToast("키워드 색인 갱신 실패 · " + err.message, "error");
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
});
$("status-onnx-settings-btn").addEventListener("click", () => {
  $("status-dialog").close();
  openOnnxSettings();
});
$("onnx-settings-btn").addEventListener("click", openOnnxSettings);
$("onnx-close-btn").addEventListener("click", () => $("onnx-settings-dialog").close());
$("onnx-scan-folder-btn").addEventListener("click", () => runOnnxAction(scanOnnxFolder, "onnx-scan-status"));
$("onnx-pick-folder-btn").addEventListener("click", () => runOnnxAction(pickOnnxFolder, "onnx-scan-status"));
$("onnx-folder-input").addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.isComposing) {
    event.preventDefault();
    $("onnx-scan-folder-btn").click();
  }
});
$("onnx-folder-input").addEventListener("input", () => {
  $("onnx-model-list").replaceChildren();
  $("onnx-scan-status").textContent = "";
});
$("onnx-fields").addEventListener("input", () => {
  updateOnnxControls();
  $("onnx-action-status").textContent = !Array.isArray(onnxConfig?.profiles) && onnxConfig?.configured && onnxDraftChanged() ?
    "재임베딩하려면 변경한 설정을 먼저 저장하세요." : "";
});
$("onnx-passages-input").addEventListener("change", event => {
  pendingPassages = event.target.checked;
});
$("onnx-settings-form").addEventListener("submit", event => {
  event.preventDefault();
  runOnnxAction(() => saveOnnxConfig(false));
});
$("onnx-advanced-details").addEventListener("invalid", () => {
  $("onnx-advanced-details").open = true;
}, true);
$("onnx-clear-btn").addEventListener("click", () => runOnnxAction(() => saveOnnxConfig(true)));
$("onnx-save-only-btn").addEventListener("click", () => {
  if ($("onnx-settings-form").reportValidity()) runOnnxAction(() => saveOnnxConfig(false, true));
});
$("onnx-profile-select").addEventListener("change", updateOnnxControls);
for (const action of ["activate", "delete", "toggle"]) {
  $("onnx-" + action + "-btn").addEventListener("click", () => runOnnxAction(() => selectOnnxProfile(action)));
}
$("onnx-reindex-btn").addEventListener("click", () => runOnnxAction(reindexOnnx));
$("reasoning-setup-btn").addEventListener("click", async () => {
  const id = $("model-input").value.trim();
  await openLlmSettings();
  if (!settingsDraft || !$("llm-settings-dialog").open) return;
  if (id && id !== $("llm-custom-model").value) {
    $("llm-custom-model").value = id;
    renderDraftCatalog(catalogStatus, "");
  }
  if (state.reasoningEffort.startsWith("effort:")) {
    settingsDraft.formatEdited = true;
    $("llm-reasoning-format").value = "effort";
    renderDraftModel(state.reasoningEffort);
  }
  $("llm-reasoning-format").focus();
});
$("llm-settings-btn").addEventListener("click", openLlmSettings);
$("status-llm-settings-btn").addEventListener("click", openLlmSettings);
$("llm-settings-form").addEventListener("submit", saveLlmSettings);
$("llm-settings-cancel").addEventListener("click", () => $("llm-settings-dialog").close());
$("llm-close-btn").addEventListener("click", () => {
  if (!$("llm-save-btn").disabled) $("llm-settings-dialog").close();
});
$("llm-settings-dialog").addEventListener("cancel", event => {
  if ($("llm-save-btn").disabled) event.preventDefault();
});
$("llm-settings-dialog").addEventListener("close", () => {
  if ($("llm-settings-dialog").open) return;
  settingsDraft = null;
  $("llm-api-key").value = "";
  $("llm-ocr-api-key").value = "";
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
  $("llm-ocr-reuse-key").checked = false;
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
$("llm-ocr-mode").addEventListener("change", resetOcrCatalog);
$("llm-ocr-base-url").addEventListener("input", () => {
  $("llm-ocr-reuse-key").checked = false;
  resetOcrCatalog();
});
$("llm-ocr-api-key").addEventListener("input", resetOcrCatalog);
$("llm-ocr-clear-key").addEventListener("change", () => {
  if ($("llm-ocr-clear-key").checked) $("llm-ocr-api-key").value = "";
  resetOcrCatalog();
});
$("llm-ocr-reuse-key").addEventListener("change", resetOcrCatalog);
$("llm-ocr-fetch-models-btn").addEventListener("click", probeOcrModels);
$("llm-ocr-model-select").addEventListener("change", event => {
  const input = $("llm-ocr-model-input");
  input.value = event.target.value;
  input.hidden = Boolean(input.value);
  if (!input.hidden) input.focus();
});
$("llm-default-model").addEventListener("change", event => {
  const input = $("llm-custom-model");
  input.value = event.target.value;
  input.hidden = Boolean(input.value);
  renderDraftModel("");
  if (!input.hidden) input.focus();
});
$("llm-reasoning-format").addEventListener("change", () => {
  settingsDraft.formatEdited = true;
  renderDraftModel("");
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
const searchModeSelect = $("chat-search-mode-select");
const searchModeStorageKey = "doctology.v2.chat.search-mode";
try {
  const saved = localStorage.getItem(searchModeStorageKey);
  if (["auto", "fast", "deep"].includes(saved)) searchModeSelect.value = saved;
} catch { /* Keep the default when storage is unavailable. */ }
searchModeSelect.addEventListener("change", () => {
  try { localStorage.setItem(searchModeStorageKey, searchModeSelect.value); } catch { /* Selection remains usable. */ }
});

document.addEventListener("keydown", event => {
  const opened = document.activeElement?.closest("dialog[open]") || document.querySelector("dialog[open]");
  if (event.key === "Escape" && opened) {
    event.preventDefault();
    if (opened.id === "import-folder-dialog" && $("import-folder-submit").disabled) return;
    if (opened.id !== "llm-settings-dialog" || !$("llm-save-btn").disabled) opened.close("cancel");
  } else if (!opened && (event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "k") {
    event.preventDefault();
    if (matchMedia("(min-width: 901px)").matches && $("studio-shell").classList.contains("left-collapsed")) {
      $("toggle-left-panel-btn").click();
    }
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
  input.rows = 2;
  sendChatMessage(query);
});
loadSavedSourceScope();
syncSourceScopeChips();
for (const [id, key] of [
  ["scope-general-btn", "general"],
  ["scope-email-btn", "email"],
  ["scope-wiki-btn", "wiki"],
  ["scope-raw-btn", "raw"],
]) {
  $(id).addEventListener("click", () => toggleSourceScope(key));
}

$("chat-input").addEventListener("input", event => {
  const field = event.currentTarget;
  field.rows = 2;
  const lineHeight = parseFloat(getComputedStyle(field).lineHeight);
  field.rows = Math.min(6, Math.max(2, Math.ceil(field.scrollHeight / lineHeight)));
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

$("select-all-raw-btn").addEventListener("click", () => selectSources(state.rawBoard.sources, true));
$("select-pending-raw-btn").addEventListener("click", () => {
  state.selectedRaw.clear();
  selectSources(state.rawBoard.sources.filter(src => src.status !== "certified"), true);
});
$("clear-raw-selection-btn").addEventListener("click", () => {
  state.selectedRaw.clear();
  updateSelection();
});
for (const [mode, stage] of [["deck", "ingest-command-deck"], ["loom", "ingest-loom-stage"]]) {
  $(mode + "-mode-btn").addEventListener("click", () => {
    for (const id of ["ingest-command-deck", "ingest-loom-stage"]) $(id).hidden = id !== stage;
    for (const id of ["deck", "loom"]) $(id + "-mode-btn").setAttribute("aria-pressed", String(id === mode));
  });
}
for (const id of ["autonomous-ingest-checkbox", "incremental-ingest-checkbox", "require-review-checkbox", "ingest-parallelism-select"]) {
  $(id).addEventListener("change", () => updateSelection());
}
$("stop-ingest-btn").addEventListener("click", stopIngest);
$("continue-ingest-btn").addEventListener("click", () => resumeIngest().catch(reportError));
$("start-ingest-btn").addEventListener("click", startIngest);
$("approve-ingest-btn").addEventListener("click", () => resumeIngest("approve").catch(reportError));
$("reject-ingest-btn").addEventListener("click", () => resumeIngest("reject").catch(reportError));

$("inspector-tab-doc").addEventListener("click", () => $("document-dialog").showModal());
$("inspector-tab-graph").addEventListener("click", () => switchInspectorTab("graph"));
$("inspector-tab-lint").addEventListener("click", () => switchInspectorTab("lint"));
$("run-lint-btn").addEventListener("click", () => runWikiLint().catch(reportError));
$("graph-focus-toggle").addEventListener("click", () => {
  state.graphFocusOnly = !state.graphFocusOnly;
  renderGraphPanel();
});
$("refresh-graph-btn").addEventListener("click", () => refreshGraph().catch(reportError));
$("refresh-board-btn").addEventListener("click", () => refreshRawBoard().catch(reportError));
$("chat-build-wiki-btn").addEventListener("click", event => {
  chatController.requestConversationPromotion(true, event.currentTarget).catch(reportError);
});
$("promote-chat-btn").addEventListener("click", event => {
  chatController.requestConversationPromotion(false, event.currentTarget).catch(reportError);
});
$("chat-promote-select-all").addEventListener("click", () => chatController.setTurnSelection("all"));
$("chat-promote-recent").addEventListener("click", () => chatController.setTurnSelection("recent"));
$("chat-promote-title").addEventListener("input", () => chatController.markSelectionTitleEdited());
$("chat-promote-build").addEventListener("click", () => chatController.submitTurnSelection(true).catch(reportError));
$("chat-promote-save").addEventListener("click", () => chatController.submitTurnSelection(false).catch(reportError));
$("chat-promote-cancel").addEventListener("click", () => chatController.cancelTurnSelection(true));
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
$("doc-read-btn").addEventListener("click", () => setReaderMode("read"));
$("doc-raw-btn").addEventListener("click", () => setReaderMode("raw"));
$("doc-original-btn").addEventListener("click", () => setReaderMode("original"));
$("doc-excerpt-pdf").addEventListener("click", () => setReaderMode("original"));
$("doc-open-native-btn").addEventListener("click", () => {
  const file = readerController?.getOriginalFile();
  if (file?.path) openNative(file.path).catch(reportError);
});
$("document-dialog").addEventListener("close", () => {
  if ($("document-dialog").open) return;
  $("doc-pdf-frame").src = "about:blank";
  setReaderMode("read");
});
let initialIntro = true;
new MutationObserver(() => {
  const intro = $("studio-intro");
  if (initialIntro && (intro.inert || intro.hidden)) {
    initialIntro = false;
    if (document.activeElement === $("brand-replay") && $("view-chat").classList.contains("active")) {
      $("chat-input").focus({ preventScroll: true });
    }
  }
  syncTruss();
}).observe($("studio-intro"), { attributes: true, attributeFilter: ["hidden", "inert"] });
document.addEventListener("visibilitychange", syncTruss);
window.addEventListener("pagehide", () => chatController?.disposeTruss());
window.addEventListener("pageshow", syncTruss);
reducedMotion.addEventListener("change", syncTruss);
renderChatOpening();
bootstrap();
