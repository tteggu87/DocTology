/**
 * DocTology Studio v2 Frontend
 * Zero-dependency ES module; uses DOM APIs/textContent only to prevent XSS.
 */

import { renderKnowledgeGraph } from "/graph.js";
import { createKnowledgeLoom } from "/loom.js";
import { createPipelineDeck } from "/pipeline_deck.js";
import * as markdown from "/markdown.js";
const { renderMarkdownDom } = markdown;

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
  legacyServer: false,
  latestLint: null,
  lintFilter: "all",
  activeConversationId: null,
  activeRun: null,
  activeAbort: null,
  activeDocPath: null,
  emailStatus: null,
  emailFolders: [],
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

async function apiGet(path, timeoutMs = 0) {
  const controller = timeoutMs ? new AbortController() : null;
  const timer = controller && setTimeout(() => controller.abort(), timeoutMs);
  try {
    const resp = await fetch(path, { headers: { Accept: "application/json" }, signal: controller?.signal });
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
  const { files, total, matched, offset, nextOffset, filter } = state.filePage;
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

  const folders = new Map();
  for (const file of files) {
    const segments = file.path.split("/");
    const depth = Math.min(segments.length - 1, segments[0] === "wiki" ? 2 : 1);
    const group = segments.slice(0, depth).join("/") || "작업 공간";
    if (!folders.has(group)) folders.set(group, []);
    folders.get(group).push(file);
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
    for (const file of entries) {
      const li = document.createElement("li");
      const btn = actionButton("", () => openDocument(file.path), "item-btn");
      const parts = file.path.split("/");
      btn.append(element("span", parts.pop(), "file-name"), element("span", parts.join("/") || ".", "item-sub"));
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
    parallelism: Number($("ingest-parallelism-select")?.value || 6),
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
  for (const id of ["promote-chat-btn", "chat-build-wiki-btn"]) {
    $(id).classList.toggle("hidden", !canPromote);
    $(id).disabled = promotingChat || Boolean(state.activeAbort || state.ingestGraph);
  }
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

function appendUsageBar(container, usage) {
  if (!usage) return;
  const lanes = usage.lanes || {};
  const bar = element("div", null, "usage-bar");
  const add = (label, tone) => bar.append(element("span", label, tone));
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
  const row = document.createElement("div");
  row.className = "citation-row";
  const label = document.createElement("span");
  label.className = "citation-label";
  label.textContent = "검증된 인용";
  row.append(label, ...receipts.map(buildCitationChip));
  return row;
}

function openCitation(receipt) {
  return openDocument(receipt.path, receipt.heading, receipt.sha256, receipt.excerpt, false, receipt);
}

function citationLabel(receipt) {
  const page = receipt.pageNumber && receipt.heading !== "Page " + receipt.pageNumber ? `${receipt.pageNumber}쪽` : "";
  return [receipt.path, page, receipt.heading, receipt.line && `${receipt.line}행`].filter(Boolean).join(" · ");
}

function buildCitationChip(receipt) {
  const chip = document.createElement("button");
  chip.type = "button";
  chip.className = receipt.origin === "graph_bridge" ? "citation-chip citation-chip-bridge" : "citation-chip";
  const pathText = document.createElement("span");
  pathText.textContent = citationLabel(receipt);
  chip.appendChild(pathText);
  if (receipt.origin === "graph_bridge") {
    const tag = document.createElement("span");
    tag.className = "bridge-tag";
    tag.textContent = "Graph 브릿지";
    chip.appendChild(tag);
  }
  chip.title = ["발췌 위치 확인", citationLabel(receipt), receipt.claim, receipt.excerpt].filter(Boolean).join("\n");
  chip.addEventListener("click", () => openCitation(receipt));
  return chip;
}

let originalFile = null;
let pdfLocation = "";
let citationTarget = null;

function rawFileUrl(value, path) {
  if (!value || !path) return "";
  try {
    const url = new URL(value, location.origin);
    if (url.origin === location.origin && url.pathname === "/api/v2/files/raw" &&
        url.searchParams.get("path") === path) return url.pathname + url.search;
  } catch { /* Incomplete metadata leaves the action unavailable. */ }
  return "";
}

async function openNative(path) {
  const res = await apiPost("/api/v2/files/open-native", { path });
  if (!res.ok || !res.body.opened) throw new Error(res.body.error || "기본 앱을 열 수 없습니다.");
  showToast("기본 앱에서 열었습니다.");
}

function configureOriginal(file, page) {
  originalFile = file;
  const view = file?.inlinePreview === true && rawFileUrl(file.viewUrl, file.path);
  pdfLocation = view ? view + (page ? "#page=" + page : "") : "";
  $("doc-original-actions").hidden = !file?.path;
  $("doc-original-btn").hidden = $("doc-excerpt-pdf").hidden = !pdfLocation;
  const download = $("doc-download-link");
  const url = rawFileUrl(file?.downloadUrl, file?.path);
  download.hidden = !url;
  if (url) download.href = url;
  else download.removeAttribute("href");
}

function setReaderMode(mode) {
  const pdf = mode === "original" && Boolean(pdfLocation);
  const raw = mode === "raw";
  const reading = !pdf && !raw;
  $("doc-viewer").hidden = !raw;
  $("doc-rendered").hidden = !reading;
  $("doc-rendered").parentElement.hidden = pdf;
  $("doc-original-view").classList.toggle("hidden", !pdf);
  $("doc-raw-btn").setAttribute("aria-pressed", String(raw));
  $("doc-read-btn").setAttribute("aria-pressed", String(reading));
  $("doc-original-btn").setAttribute("aria-pressed", String(pdf));
  $("doc-excerpt-banner").hidden = !reading || !citationTarget?.classList.contains("md-quote-highlight");
  if (pdf && $("doc-pdf-frame").getAttribute("src") !== pdfLocation) $("doc-pdf-frame").src = pdfLocation;
  if (reading && citationTarget && $("document-dialog").open) {
    citationTarget.scrollIntoView({ block: "center", behavior: reducedMotion.matches ? "instant" : "smooth" });
  }
}

function locateCitation(heading, excerpt, path, sourceLine) {
  const reader = $("doc-rendered");
  const slug = markdown.headingSlug(heading || "");
  const anchor = slug ? [...reader.querySelectorAll("[data-heading-slug]")].find(el => el.dataset.headingSlug === slug) : null;
  if (anchor) {
    anchor.classList.add("md-heading-target");
    setTimeout(() => anchor.classList.remove("md-heading-target"), 1600);
  }
  if (!excerpt) return anchor;
  if (Number.isInteger(sourceLine)) {
    const exact = [...reader.querySelectorAll("[data-source-line]")].find(block =>
      Number(block.dataset.sourceLine) <= sourceLine &&
      sourceLine <= Number(block.dataset.endLine || block.dataset.sourceLine));
    if (exact) exact.classList.add("md-quote-highlight");
    return exact || anchor;
  }
  const normalize = text => text.normalize("NFKC").replace(/\s+/g, " ").trim().toLowerCase();
  const content = excerpt.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, "");
  const line = content.split(/\r?\n/).map(s => s.trim()).find(s =>
    s && !/^(?:#{1,6}(?:\s|$)|`{3,}|~{3,}|[-_*]{3,}$)/.test(s));
  if (!line) return anchor;
  const phrase = normalize(renderMarkdownDom(line, { sourcePath: path }).textContent).slice(0, 80).trim();
  if (!phrase) return anchor;
  const blocks = [...reader.querySelectorAll("p, li, td, blockquote, pre")];
  const matches = blocks.filter(el => !el.closest(".md-properties") &&
    normalize(el.textContent).includes(phrase));
  const match = (anchor && matches.find(el => anchor.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)) || matches[0];
  if (match) match.classList.add("md-quote-highlight");
  return match || anchor;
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

async function loadDocumentRelations(relPath, request) {
  try {
    const data = await apiGet(`/api/v2/files/relations?path=${encodeURIComponent(relPath)}`);
    if (request !== documentRequest) return;
    renderRelations(data?.relations);
  } catch {
    // Keep the already-rendered document intact if relation lookup fails.
  }
}

async function openDocument(relPath, heading = "", expectedHash = "", highlightExcerpt = "", preferOriginal = false, receipt = null) {
  const request = ++documentRequest;
  state.activeDocPath = relPath;
  const dialog = $("document-dialog");
  if (!dialog.open) dialog.showModal();
  $("inspector-tab-doc").disabled = false;
  $("doc-title").textContent = relPath.split("/").pop();
  $("doc-placeholder").hidden = false;
  for (const file of $("file-list").querySelectorAll(".item-btn")) {
    file.classList.toggle("active", file.title === relPath);
  }
  for (const node of $("graph-canvas").querySelectorAll("[data-node-id]")) {
    node.classList.toggle("selected", node.dataset.nodeId === relPath);
  }
  citationTarget = null;
  configureOriginal(null);
  setReaderMode("read");
  $("doc-pdf-frame").removeAttribute("src");
  $("doc-meta").classList.remove("warning-chip");
  $("doc-meta").textContent = relPath + " 불러오는 중…";
  $("doc-viewer").textContent = "";
  $("doc-rendered").replaceChildren();
  renderRelations(null);
  $("doc-sha").classList.add("hidden");
  const scroller = $("doc-rendered").parentElement;
  scroller.scrollTop = 0;

  try {
    const focus = Number.isSafeInteger(receipt?.offset) && receipt.offset >= 0 ? "&focusOffset=" + receipt.offset : "";
    const doc = await apiGet(`/api/v2/files/read?path=${encodeURIComponent(relPath)}${focus}&relations=0`);
    if (request !== documentRequest) return;
    $("doc-placeholder").hidden = true;
    $("doc-title").textContent = doc.title || relPath.split("/").pop();
    const changed = expectedHash && expectedHash !== doc.sha256;
    const issues = doc.extractionIssues || [];
    $("doc-meta").classList.toggle("warning-chip", Boolean(changed || issues.length));
    $("doc-meta").textContent = [doc.path, doc.totalChars + "자", doc.truncated && "일부 표시",
      changed && "인용 당시와 현재 문서의 SHA-256이 다릅니다.",
      issues.length && "원본 확인 필요 · " + issues.join(", ")].filter(Boolean).join(" · ");
    $("doc-sha").textContent = "SHA-256 " + (doc.sha256 || "").slice(0, 12);
    $("doc-sha").title = "SHA-256 " + (doc.sha256 || "");
    $("doc-sha").classList.toggle("hidden", !doc.sha256);
    $("doc-viewer").textContent = doc.content ?? "";
    if (doc.relations) {
      renderRelations(doc.relations);
    } else {
      loadDocumentRelations(doc.path || relPath, request);
    }
    $("doc-rendered").replaceChildren(renderMarkdownDom(doc.content, {
      knownPaths: knownPathSet(), sourcePath: doc.path, onOpenPath: openDocument
    }));
    enhanceCodeBlocks($("doc-rendered"), doc.content, true);
    const page = receipt?.pageNumber;
    const pageNumber = !changed && !issues.length && receipt?.pageMode === "layout" &&
      receipt.originalVerified && doc.originalFile?.pageMode === "layout" &&
      Number.isSafeInteger(page) && page > 0 ? page : null;
    configureOriginal(doc.originalFile, pageNumber);
    const sourceLine = receipt?.line - (doc.firstLine || 1) + 1;
    citationTarget = changed ? null : locateCitation(heading, highlightExcerpt, doc.path, sourceLine);
    setReaderMode(dialog.open && (preferOriginal || pageNumber) ? "original" : "read");
  } catch (err) {
    if (request === documentRequest) {
      $("doc-placeholder").hidden = true;
      $("doc-meta").textContent = "문서를 열 수 없습니다 · " + err.message;
    }
  }
}

function renderReceiptsInspector(receipts = [], paths = [], hasAnswer = false) {
  const list = $("receipt-list");
  list.replaceChildren();
  state.citedPaths = [...new Set(receipts.map(r => r.path).filter(Boolean))];
  state.readPaths = [...new Set([...paths, ...state.citedPaths])];
  renderGraphPanel();
  $("reference-count").textContent = String(receipts.length);
  $("reference-reads").textContent = paths.length ? ` · 읽은 문서 ${state.readPaths.length}개` : "";
  $("receipts-panel").hidden = !receipts.length;
  $("reference-prompt").hidden = Boolean(receipts.length);
  $("reference-prompt").textContent = hasAnswer
    ? (state.isStreaming ? "답변의 인용을 확인하고 있습니다." : "이 답변에는 검증된 인용이 없습니다.")
    : "질문을 보내거나 답변을 선택하면 검증된 인용이 여기에 표시됩니다.";
  receipts.forEach((receipt, index) => {
    const row = element("li");
    const button = actionButton("", () => openCitation(receipt), "reference-card");
    const title = element("strong", receipt.title || receipt.path.split("/").pop(), "reference-title");
    const format = /\.(pdf|pptx|docx|doc|rtf|csv|html?|hwpx?|hml|hwpml|xlsx?|png|jpe?g|webp)\.extracted\.md$/i.exec(receipt.path)?.[1];
    if (format) title.append(element("span", format.toUpperCase(), "source-format-tag"));
    button.append(element("span", `[${index + 1}]`, "reference-number"),
      title,
      element("span", citationLabel(receipt), "reference-path"),
      element("span", [receipt.evidenceId ? "발췌 위치 확인" : "문서 확인", receipt.originalVerified && "원본 대조",
        receipt.sha256 && "SHA-256 " + receipt.sha256.slice(0, 12)].filter(Boolean).join(" · "), "reference-status"));
    if (receipt.claim) button.append(element("span", receipt.claim, "reference-path"));
    for (const cell of receipt.tableCells || []) {
      button.append(element("span", "추출 표 " + cell.row + "행 " + cell.column + "열 · " +
        cell.header + " " + cell.value, "reference-path"));
    }
    if (receipt.excerpt) button.append(element("span", receipt.excerpt, "reference-path"));
    row.append(button);
    list.append(row);
  });
  const other = state.readPaths.filter(path => !state.citedPaths.includes(path));
  const disclosure = $("uncited-disclosure");
  disclosure.hidden = !other.length;
  disclosure.open = !receipts.length && other.length > 0 && !state.isStreaming;
  disclosure.querySelector("summary").textContent = `읽은 문서 ${other.length}개 · 인용 미확인`;
  disclosure.querySelector("ul").replaceChildren(...other.map(path => {
    const row = element("li");
    row.append(actionButton(path, () => openDocument(path), "read-path"));
    return row;
  }));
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
    chatLoomCards.delete(id);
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

const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
let disposeTruss;

function syncTruss() {
  disposeTruss?.();
  disposeTruss = null;
  const canvas = $("empty-truss-canvas");
  if (!canvas || document.hidden || !$("view-chat").classList.contains("active") || !$("studio-intro").hidden) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const listeners = new AbortController();
  const options = { signal: listeners.signal };
  const staticFrame = reducedMotion.matches;
  let seed = 0x446f6354;
  function random() {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 4294967296;
  }
  const glyphs = ["∑", "λ", "∂", "§", "π", "·", "⌁", "·"];
  const floor = Array.from({ length: 38 }, (_, i) => ({
    x: 17 + (i % 19 + random()) * 18, y: 112 + (Math.floor(i / 19) + random()) * 15,
    glyph: glyphs[i % glyphs.length], reach: 4 + random() ** 3 * 11, dx: 0, dy: 0,
  }));
  // Three staggered elliptical rings form the triangulated base and converge at the emblem.
  const points = [];
  const edges = [];
  const count = 8;
  for (const [ring, [radius, height]] of [[80, 0], [46, 16], [17, 34]].entries()) {
    for (let i = 0; i < count; i++) {
      const angle = Math.PI * (2 * i + ring * .5) / count;
      points.push({ x: Math.cos(angle) * radius, z: Math.sin(angle) * radius * .58, h: height });
      const index = ring * count + i;
      const next = ring * count + (i + 1) % count;
      edges.push([index, next]);
      if (ring < 2) edges.push([index, index + count], [next, index + count]);
    }
  }
  const pointer = { x: 190, y: 78, active: false };
  let frame = 0, last = 0, elapsed = 0, yaw = 0, pitch = 0;
  function line(x, y, endX, endY) {
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(endX, endY);
    ctx.stroke();
  }
  function dot(x, y, radius) {
    ctx.beginPath();
    ctx.arc(x, y, radius, 0, Math.PI * 2);
    ctx.fill();
  }
  function draw(dt) {
    elapsed += dt;
    const growth = staticFrame ? 1 : Math.min(1, .18 + elapsed * .92);
    const follow = 1 - Math.exp(-8 * dt);
    yaw += ((pointer.active ? (pointer.x - 190) / 190 : 0) - yaw) * follow;
    pitch += ((pointer.active ? (pointer.y - 78) / 78 : 0) - pitch) * follow;
    const angle = .20 + Math.sin(elapsed * .22) * .05 + yaw * .17;
    const cos = Math.cos(angle), sin = Math.sin(angle);
    ctx.clearRect(0, 0, 380, 156);
    ctx.font = "9px ui-monospace, monospace";
    ctx.fillStyle = "#84909c";
    for (const mark of floor) {
      const dx = mark.x - pointer.x, dy = mark.y - pointer.y;
      const dist = Math.hypot(dx, dy);
      const exposure = pointer.active ? Math.max(0, 1 - dist / 44) ** 2 : 0;
      const force = exposure * mark.reach / (dist || 1);
      const damping = 1 - Math.exp(-dt * (exposure ? 8 : 5));
      mark.dx += (dx * force - mark.dx) * damping;
      mark.dy += (dy * force - mark.dy) * damping;
      if (!exposure && Math.abs(mark.dx) + Math.abs(mark.dy) < .04) mark.dx = mark.dy = 0;
      ctx.globalAlpha = (mark.y - 78) / 105;
      ctx.fillText(mark.glyph, mark.x + mark.dx, mark.y + mark.dy);
    }
    ctx.globalAlpha = 1;
    for (const p of points) {
      p.depth = p.z * cos - p.x * sin;
      p.px = 190 + p.x * cos + p.z * sin;
      p.py = 122 - p.h * growth + p.depth * (.19 + pitch * .035);
    }
    for (const [a, b] of edges) {
      const p = points[a], q = points[b];
      const front = p.depth + q.depth > 0;
      ctx.strokeStyle = front ? "#53616d" : "#abb6c1";
      ctx.lineWidth = front ? 1.05 : .7;
      line(p.px, p.py, q.px, q.py);
    }
    ctx.fillStyle = "#39454f";
    for (const p of points) dot(p.px, p.py, p.depth > 0 ? 1.8 : 1.2);

    // The bowl, mast and radial joints use the studio-mark's proportions.
    const cx = 190 + yaw * 3, cy = 122 - 59 * growth, radius = 24;
    ctx.strokeStyle = "#232a31";
    ctx.lineWidth = 5.5;
    ctx.beginPath();
    ctx.arc(cx, cy, radius, 0, Math.PI * 2);
    ctx.stroke();
    line(cx + radius, cy + 19, cx + radius, cy - 44);
    ctx.lineWidth = .95;
    line(cx, cy, cx + radius, cy - 44);
    line(cx - radius, cy, cx + radius, cy);
    line(cx, cy - radius, cx, cy + radius);
    dot(cx, cy, 3.4);
    if (!staticFrame && elapsed > 1.1) {
      const phase = (elapsed - 1.1) % 4.8;
      if (phase < 1.5) {
        const route = [points[4], points[12], points[20], { px: cx, py: cy }];
        const leg = phase * 2, a = route[Math.floor(leg)], b = route[Math.floor(leg) + 1];
        ctx.fillStyle = "#2b54c4";
        dot(a.px + (b.px - a.px) * (leg % 1), a.py + (b.py - a.py) * (leg % 1), 2.2);
      }
    }
  }
  function resize() {
    const rect = canvas.getBoundingClientRect();
    const dpr = Math.min(devicePixelRatio || 1, 2);
    canvas.width = Math.max(1, Math.round(rect.width * dpr));
    canvas.height = Math.max(1, Math.round(rect.height * dpr));
    ctx.setTransform(canvas.width / 380, 0, 0, canvas.height / 156, 0, 0);
    draw(0);
  }
  function settled() {
    return elapsed >= 1.35 && !pointer.active && Math.abs(yaw) < 0.002 && Math.abs(pitch) < 0.002
      && floor.every(mark => !mark.dx && !mark.dy);
  }
  function animate(now) {
    if (!last || now - last >= 1000 / 60 - .5) {
      draw(last ? Math.min((now - last) / 1000, .05) : 0);
      last = now;
    }
    if (settled()) {
      frame = 0;
      last = 0;
      return;
    }
    frame = requestAnimationFrame(animate);
  }
  function wake() {
    if (!frame && !staticFrame) {
      last = 0;
      frame = requestAnimationFrame(animate);
    }
  }
  resize();
  const observer = new ResizeObserver(entries => {
    const rect = entries[0].contentRect;
    const dpr = Math.min(devicePixelRatio || 1, 2);
    if (canvas.width !== Math.round(rect.width * dpr) || canvas.height !== Math.round(rect.height * dpr)) resize();
  });
  observer.observe(canvas);
  if (!staticFrame) {
    canvas.addEventListener("pointermove", e => {
      const rect = canvas.getBoundingClientRect();
      pointer.x = (e.clientX - rect.left) * 380 / rect.width;
      pointer.y = (e.clientY - rect.top) * 156 / rect.height;
      pointer.active = true;
      wake();
    }, options);
    const leave = () => { pointer.active = false; wake(); };
    canvas.addEventListener("pointerleave", leave, options);
    canvas.addEventListener("pointercancel", leave, options);
    window.addEventListener("blur", leave, options);
    frame = requestAnimationFrame(animate);
  }
  disposeTruss = () => {
    cancelAnimationFrame(frame);
    listeners.abort();
    observer.disconnect();
  };
}

function renderChatOpening() {
  const opening = $("chat-opening").content.cloneNode(true);
  opening.querySelector(".workspace-summary").textContent = state.filesLoaded
    ? (state.filePage.total ? `작업 공간에 문서 ${state.filePage.total}개가 있습니다. 질문과 관련된 근거를 찾아 답합니다.` : "현재 작업 공간에 읽을 문서가 없습니다.")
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
  syncTruss();
}

function traceSummary(readPaths, receipts) {
  const details = element("details", null, "chat-trace-summary");
  const paths = [...new Set(readPaths)];
  details.append(element("summary", `검색 완료 · 문서 ${paths.length}개 읽음 · 검증 인용 ${receipts.length}개`));
  const list = element("ul");
  for (const path of paths) {
    const row = element("li");
    row.append(actionButton(path, () => openDocument(path), "read-path"));
    list.append(row);
  }
  if (paths.length) details.append(list);
  else details.append(element("p", "읽은 문서가 없습니다."));
  return details;
}

function liveChatTrace(host) {
  const steps = ["질의 분석 · 하이브리드 검색", "문서 읽는 중", "답변 생성 중"].map(label => {
    const step = element("div", null, "trace-step");
    step.append(element("span", label), element("small"));
    return step;
  });
  host.replaceChildren(...steps);
  let candidates;
  function phase(index) {
    steps.forEach((step, i) => { step.dataset.status = i === index ? "running" : i < index ? "done" : "pending"; });
  }
  phase(0);
  return {
    retrieved(count) {
      candidates = count;
      steps[0].lastChild.textContent = `${count}건 탐색`;
    },
    read(path, count) {
      phase(1);
      const counter = candidates >= count ? `${count}/${candidates}` : count;
      steps[1].lastChild.textContent = `읽음 ${counter} · ${path.split("/").pop()}`;
      steps[1].lastChild.title = path;
    },
    writing() { phase(2); },
  };
}

function nearChatBottom(chat) {
  return chat.scrollHeight - chat.scrollTop - chat.clientHeight < 90;
}

function appendMessageElement(role, content, receipts = [], warnings = [], readPaths, usage) {
  const container = $("chat-messages");
  const follow = nearChatBottom(container);
  const empty = container.querySelector(".empty-state");
  if (empty) {
    empty.remove();
    syncTruss();
  }

  const box = document.createElement("div");
  box.className = `msg msg-${role}`;

  const roleEl = document.createElement("div");
  roleEl.className = "msg-role";
  roleEl.textContent = role === "user" ? "나" : "DocTology Studio";
  box.appendChild(roleEl);

  const bodyEl = document.createElement("div");
  bodyEl.className = "msg-body";
  const evidence = { content, receipts, readPaths: readPaths || [] };
  let trace, actions;
  function selectAnswer() {
    const previous = container.querySelector(".msg-focused");
    previous?.classList.remove("msg-focused");
    previous?.removeAttribute("aria-current");
    box.classList.add("msg-focused");
    box.setAttribute("aria-current", "true");
    renderReceiptsInspector(evidence.receipts, evidence.readPaths, true);
  }
  if (role === "assistant") {
    box.tabIndex = 0;
    box.setAttribute("role", "group");
    box.setAttribute("aria-label", "답변 근거 선택");
    box.addEventListener("click", () => {
      if (!box.classList.contains("msg-focused")) selectAnswer();
    });
    box.addEventListener("keydown", event => {
      if (event.target === box && event.key === "Enter") {
        event.preventDefault();
        selectAnswer();
      }
    });
    trace = element("div", null, "chat-run-trace");
    if (content && readPaths) trace.append(traceSummary(readPaths, receipts));
    box.append(trace);
    actions = element("div", null, "msg-actions");
    actions.hidden = !content;
    const copy = copyButton("답변 복사", () => formatAnswerForCopy(evidence.content, evidence.receipts), "btn-sm answer-copy answer-copy-btn");
    copy.title = "원문 마크다운과 검증된 출처 복사";
    actions.append(copy);
    bodyEl.appendChild(answerMarkdown(content, receipts));
  } else {
    bodyEl.textContent = content;
  }
  box.appendChild(bodyEl);

  if (receipts && receipts.length) {
    box.append(citationRow(receipts));
  }

  if (role === "assistant" && usage) appendUsageBar(box, usage);
  if (warnings && warnings.length) {
    for (const w of warnings) {
      const warnEl = document.createElement("div");
      warnEl.className = "warning-chip";
      warnEl.textContent = `주의: ${w}`;
      box.appendChild(warnEl);
    }
  }

  if (actions) box.append(actions);
  container.appendChild(box);
  if (follow) container.scrollTop = container.scrollHeight;
  return { box, bodyEl, evidence, selectAnswer, trace, actions };
}

let chatRequest = 0;
async function loadConversation(convId) {
  const request = ++chatRequest;
  state.activeAbort?.abort();
  state.isStreaming = false;
  state.activeScanPaths.clear();
  renderGraphPanel();
  try {
    const conv = await apiGet(`/api/v2/conversations/${encodeURIComponent(convId)}`);
    if (request !== chatRequest || !state.conversations.some(item => item.id === convId)) return;
    destroyMiniLooms();
    state.activeConversationId = conv.id;
    renderConversationList();
    const container = $("chat-messages");
    clearElement(container);
    switchTab("chat");
    if (!conv.messages?.length) renderChatOpening();
    $("stream-status").classList.add("hidden");
    let lastAnswer;
    for (const m of conv.messages || []) {
      const message = appendMessageElement(m.role, m.content, m.receipts, m.warnings, m.readPaths, m.retrievalUsage);
      if (m.role === "assistant") lastAnswer = message;
    }
    updatePromoteButtonVisibility();
    restoreMiniCards(conv.id);
    if (lastAnswer) lastAnswer.selectAnswer();
    else renderReceiptsInspector([]);
  } catch (err) {
    if (request === chatRequest) showToast("대화를 열 수 없습니다 · " + err.message, "error");
  }
}

const nodeLabels = {
  classify_query: "분류", hybrid_retrieve: "검색", read_and_expand: "읽기",
  synthesize_answer: "작성", verify_citations: "검증"
};

function updateNodePill(nodeName, status) {
  const pill = [...$("node-pills").children].find(node => node.dataset.node === nodeName);
  if (!pill) return;
  pill.className = "node-pill " + status;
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
  const assistantUi = appendMessageElement("assistant", "");
  const trace = liveChatTrace(assistantUi.trace);
  const chat = $("chat-messages");

  state.activeScanPaths.clear();
  state.isStreaming = true;
  assistantUi.evidence.content = "";
  assistantUi.selectAnswer();
  const statusBar = $("stream-status");
  $("node-pills").replaceChildren(...Object.entries(nodeLabels).map(([key, text]) => {
    const step = element("span", text, "node-pill");
    step.dataset.node = key;
    return step;
  }));
  statusBar.classList.remove("hidden");
  $("send-chat-btn").disabled = true;
  $("stop-chat-btn").classList.remove("hidden");

  const controller = new AbortController();
  state.activeAbort = controller;
  updatePromoteButtonVisibility();

  let completed = false;
  let accumulated = "";
  let verifiedReceipts = [];
  let invalidated = [];
  let retrievalUsage = null;
  let warnings = [];
  let timer = null;
  let frame = null;
  let lastPaint = -Infinity;
  function cancelPaint() {
    clearTimeout(timer);
    cancelAnimationFrame(frame);
    timer = frame = null;
  }
  function schedulePaint() {
    if (frame !== null || timer !== null) return;
    timer = setTimeout(() => {
      timer = null;
      frame = requestAnimationFrame(() => {
        frame = null;
        if (request !== chatRequest) return;
        const follow = nearChatBottom(chat);
        assistantUi.bodyEl.replaceChildren(answerMarkdown(accumulated, verifiedReceipts));
        lastPaint = performance.now();
        if (follow) jumpChat(true);
      });
    }, Math.max(0, lastPaint + 65 - performance.now()));
  }
  function finishScan() {
    state.isStreaming = false;
    state.activeScanPaths.clear();
    assistantUi.evidence.receipts = verifiedReceipts;
    if (assistantUi.box.classList.contains("msg-focused")) {
      renderReceiptsInspector(verifiedReceipts, assistantUi.evidence.readPaths, true);
    } else {
      renderGraphPanel();
    }
  }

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
        if (!accumulated) {
          trace.writing();
          assistantUi.bodyEl.classList.add("is-streaming");
        }
        accumulated += payload.text;
        assistantUi.evidence.content = accumulated;
        schedulePaint();
      } else if (eventType === "tool_call" && state.isStreaming) {
        const follow = nearChatBottom(chat);
        if (payload.tool === "hybrid_retrieve") {
          trace.retrieved(payload.candidateCount ?? payload.candidates?.length ?? 0);
          for (const candidate of payload.candidates || []) {
            const path = typeof candidate === "string" ? candidate : candidate?.path;
            if (path) state.activeScanPaths.add(path);
          }
        } else if (payload.tool === "read_document" && payload.path) {
          state.activeScanPaths.add(payload.path);
          const paths = assistantUi.evidence.readPaths;
          if (!paths.includes(payload.path)) paths.push(payload.path);
          trace.read(payload.path, paths.length);
        }
        renderGraphPanel();
        if (follow) jumpChat(true);
      } else if (eventType === "citations") {
        // The server resolves explicit source IDs to this turn's read paths.
        if (typeof payload.answer === "string") {
          accumulated = payload.answer;
          assistantUi.evidence.content = accumulated;
        }
        invalidated = payload.invalidated || [];
        verifiedReceipts = payload.verified || [];
        warnings = payload.warnings || [];
        finishScan();
      } else if (eventType === "error") {
        throw new Error(payload.error || "응답 생성 실패");
      } else if (eventType === "done") {
        completed = true;
        state.activeConversationId = payload.conversationId || state.activeConversationId;
        verifiedReceipts = payload.verifiedCitations || verifiedReceipts;
        finishScan();
        retrievalUsage = payload.retrievalUsage || null;
        warnings = payload.warnings || warnings;
        break;
      }
    }
    if (!completed) throw new Error("답변 연결이 완료 전에 종료되었습니다.");

    const follow = nearChatBottom(chat);
    cancelPaint();
    assistantUi.bodyEl.classList.remove("is-streaming");
    assistantUi.bodyEl.replaceChildren(answerMarkdown(accumulated || "(응답이 비어 있습니다.)", verifiedReceipts));
    assistantUi.trace.replaceChildren(traceSummary(assistantUi.evidence.readPaths, verifiedReceipts));
    if (verifiedReceipts.length) {
      assistantUi.box.append(citationRow(verifiedReceipts));
    }

    for (const entry of invalidated) {
      const location = entry.path + (entry.anchor ? "#" + entry.anchor : "");
      if (warnings.some(warning => warning.endsWith(location))) continue;
      const note = document.createElement("div");
      note.className = "warning-chip";
      note.textContent = "인용 제외 · " + location;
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
    assistantUi.box.append(assistantUi.actions);
    assistantUi.actions.hidden = !accumulated;
    if (follow) jumpChat(true);
    await refreshConversations().catch(reportError);
    updatePromoteButtonVisibility();
  } catch (err) {
    if (request !== chatRequest) return;
    const stopped = err.name === "AbortError";
    assistantUi.trace.textContent = stopped ? "답변 생성 중지" : "답변 생성 실패";
    assistantUi.bodyEl.replaceChildren(answerMarkdown(accumulated || (stopped ? "사용자가 생성을 중지했습니다." : err.message), verifiedReceipts));
    assistantUi.actions.hidden = !accumulated;
    if (!stopped) showToast(err.message, "error");
  } finally {
    cancelPaint();
    assistantUi.bodyEl.classList.remove("is-streaming");
    if (request === chatRequest && state.isStreaming) finishScan();
    if (request === chatRequest) statusBar.classList.add("hidden");
    if (state.activeAbort === controller) {
      state.activeAbort = null;
      updatePromoteButtonVisibility();
      $("send-chat-btn").disabled = false;
      $("stop-chat-btn").classList.add("hidden");
    }
  }
}

/* ---------- Ingest Runner & Interrupt Review ---------- */

function renderRunList() {
  const list = $("run-list");
  clearElement(list);
  if (!state.runs.length) {
    const li = document.createElement("li");
    li.className = "doc-meta";
    li.textContent = "위키 추가 기록이 없습니다.";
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
    statusSpan.textContent = ingestLabel(run.state || run);
    btn.disabled = Boolean(state.ingestGraph);
    btn.appendChild(idSpan);
    btn.appendChild(statusSpan);
    btn.addEventListener("click", () => {
      switchTab("ingest");
      renderIngestState(run.state);
      showRunOnLoom(run.state);
      if (run.state.status === "cancelled") $("continue-ingest-btn").focus();
    });
    li.appendChild(btn);
    list.appendChild(li);
  }
}

function renderIngestState(runState) {
  if (state.activeRun?.run_id !== runState.run_id) $("review-feedback").value = "";
  state.activeRun = runState;
  setIngestStage("active");
  $("continue-ingest-btn").hidden = Boolean(state.ingestGraph) || runState.status !== "cancelled";
  renderRunList();

  const resultCard = $("ingest-result-card");
  resultCard.classList.remove("hidden");
  $("ingest-run-title").textContent = `실행 ${runState.run_id}`;
  setStatusBadge($("ingest-status-badge"), runState);

  // Meta grid
  const meta = $("ingest-meta");
  clearElement(meta);
  const skippedSources = runState.skipped_sources || [];
  const quarantinedTargets = runState.quarantined_targets || [];
  const refreshStatusMap = { refreshed: "갱신 완료", skipped: "스킵", error: "오류" };
  const refreshLabel = refreshStatusMap[runState.retrieval_refresh?.status] || "-";
  const sourceLabel = skippedSources.length
    ? `${(runState.source_paths || []).length} (스킵 ${skippedSources.length})`
    : String((runState.source_paths || []).length);
  const stats = [
    ["모드", runState.autonomous ? "무인 자율" : "표준"],
    ["원본", sourceLabel],
    ["자율 수선", `${runState.repair_attempts || 0}/${runState.max_retries || 0}`],
    ["격리", String(quarantinedTargets.length)],
    ["검색 인덱스", refreshLabel],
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

  // Written targets + diff tags + audit report chip
  const targetsWrap = $("ingest-targets");
  clearElement(targetsWrap);
  const diffByTarget = new Map((runState.diff_summary || []).map((d) => [d.targetPath, d]));
  for (const t of runState.written_targets || []) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "citation-chip";
    chip.textContent = t;
    const diff = diffByTarget.get(t);
    if (diff) {
      const tag = document.createElement("span");
      tag.className = "diff-tag";
      tag.textContent = diff.action === "created"
        ? `신규 +${diff.addedLines || 0}`
        : `수정 +${diff.addedLines || 0}/-${diff.removedLines || 0}`;
      chip.appendChild(tag);
    }
    chip.addEventListener("click", () => openDocument(t));
    targetsWrap.appendChild(chip);
  }
  const reportPath = (runState.meta_updates || []).find((p) => p.includes("ingest_reports/"));
  if (reportPath) {
    const reportChip = document.createElement("button");
    reportChip.type = "button";
    reportChip.className = "citation-chip report-chip";
    reportChip.textContent = "사후 감사 리포트";
    reportChip.addEventListener("click", () => openDocument(reportPath));
    targetsWrap.appendChild(reportChip);
  }

  // Skipped incremental sources
  const skippedWrap = $("ingest-skipped");
  if (skippedSources.length) {
    skippedWrap.classList.remove("hidden");
    skippedWrap.textContent = `증분 스킵 (${skippedSources.length}건): ${skippedSources.join(", ")}`;
  } else {
    skippedWrap.classList.add("hidden");
    skippedWrap.textContent = "";
  }

  // Quarantined targets
  const quarantineList = $("ingest-quarantine");
  clearElement(quarantineList);
  if (quarantinedTargets.length) {
    quarantineList.classList.remove("hidden");
    for (const q of quarantinedTargets) {
      const li = document.createElement("li");
      const reason = (q.errors || []).join(" · ") || "게이트 미통과";
      li.textContent = `격리됨(원복): ${q.targetPath} · ${reason}`;
      quarantineList.appendChild(li);
    }
  } else {
    quarantineList.classList.add("hidden");
  }

  // Coverage receipts table
  const receiptsWrap = $("ingest-receipts");
  clearElement(receiptsWrap);
  for (const warning of runState.warnings || []) {
    if (warning.startsWith("removed_sections:")) {
      receiptsWrap.append(element("p", warning.slice("removed_sections:".length).trim(), "source-issue"));
    }
  }
  if (runState.coverage_receipts && runState.coverage_receipts.length) {
    const table = document.createElement("table");
    table.className = "receipt-table";
    const thead = document.createElement("thead");
    const hr = document.createElement("tr");
    for (const h of ["원본", "전체 단위", "반영", "반영 중 재사용", "생략", "보류"]) {
      const th = document.createElement("th");
      th.textContent = h;
      hr.appendChild(th);
    }
    thead.appendChild(hr);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");
    for (const r of runState.coverage_receipts) {
      const tr = document.createElement("tr");
      for (const val of [r.rawPath, r.totalUnits, r.projectedUnits, r.reusedUnits ?? 0, r.omittedUnits, r.deferredUnits]) {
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
  reconcile_conflicts: "충돌 병합", review_gate: "검토 게이트", single_writer_apply: "위키 반영",
  run_loop_gates: "품질 게이트 검증", repair_node: "자율 수선", seal_and_certify: "검증 및 메타 동기화",
  apply_and_gate: "위키 반영·검증", refresh_retrieval: "검색 인덱스 갱신"
};

function runSummary(run) {
  if (run.status === "certified") {
    const skipped = run.skipped_sources?.length || 0;
    const quarantine = run.quarantined_targets?.length || 0;
    const parts = [`위키 ${run.written_targets?.length || 0}개 검증`];
    if (skipped) parts.push(`원문 ${skipped}개 건너뜀`);
    if (quarantine) parts.push(`대상 ${quarantine}개 격리`);
    return parts.join(" · ");
  }
  if (run.status === "interrupted") return "위키 반영 전 검토 대기";
  if (run.status === "cancelled") return `중단됨 · 초안 ${run.completed_unit_ids?.length || 0}개 보관 · 위키 미반영`;
  if (run.status === "rejected") return "반영 거절";
  return run.gate_errors?.join(" · ") || run.status;
}

function showRunOnLoom(run) {
  previewSelection = false;
  ingestLoom.hydrateRun(run);
  pipelineDeck.applyFinalState(run);
  $("loom-summary").textContent = runSummary(run);
}

function destroyMiniLooms() {
  for (const card of visibleMiniLooms) {
    card.loom.destroy();
    card.loom = null;
  }
  visibleMiniLooms.clear();
}

function mountMiniCard(card, before = null) {
  const timeline = $("chat-messages");
  timeline.insertBefore(card.box, before);
  card.stage.replaceChildren();
  card.loom = createKnowledgeLoom(card.stage, { mode: "mini", onSelectPath: openDocument });
  if (card.run) {
    card.loom.hydrateRun(card.run);
  } else {
    card.loom.reset(boardOptions([card.path]));
  }
  for (const [type, event] of card.events) card.loom.ingestEvent(type, event);
  visibleMiniLooms.add(card);
}

function restoreMiniCards(conversationId) {
  const messages = $("chat-messages").querySelectorAll(".msg-user, .msg-assistant");
  for (const card of chatLoomCards.get(conversationId) || []) {
    mountMiniCard(card, messages[card.position] || null);
  }
}

function createMiniCard(path, conversationId, position) {
  const box = element("article", null, "msg msg-loom");
  box.setAttribute("aria-label", "대화에서 위키 만들기");
  const heading = element("header", null, "loom-heading");
  const status = element("span", "원문 저장 완료");
  status.setAttribute("role", "status");
  heading.append(element("h3", "대화에서 위키로"), status);
  const stage = element("div", null, "loom-host mini-loom-stage");
  const links = element("div", null, "loom-results");
  links.append(actionButton(path, () => openDocument(path), "citation-chip"));
  box.append(heading, stage, links);
  const card = { box, stage, status, links, path, position, loom: null, run: null, events: [] };
  if (!chatLoomCards.has(conversationId)) chatLoomCards.set(conversationId, []);
  chatLoomCards.get(conversationId).push(card);
  if (conversationId === state.activeConversationId) {
    mountMiniCard(card);
    const timeline = $("chat-messages");
    timeline.scrollTop = timeline.scrollHeight;
  }
  return card;
}

function updateIngestGraph(type, event) {
  const live = state.ingestGraph;
  if (!live) return;
  let paths;
  if (type === "unit_drafted") {
    const source = event.rawPath || event.sourcePath;
    const target = event.targetPath;
    paths = [source, target];
    if (source && target) live.edges.set(JSON.stringify([source, target]), { source, target });
  } else if (type === "certified" || (type === "node_end" && event.node === "single_writer_apply")) {
    paths = event.writtenTargets || [];
  } else {
    return;
  }
  for (const path of paths) {
    if (!path) continue;
    const title = path === event.targetPath ? event.title : live.nodes.get(path)?.title;
    live.nodes.set(path, { id: path, title: title || path.split("/").pop() });
    live.readPaths.delete(path);
    live.readPaths.add(path);
  }
  // Keep the graph's force layout bounded while the Loom tracks the entire batch.
  live.activeScanPaths = paths.filter(Boolean).slice(-16);
  while (live.readPaths.size > 48) live.readPaths.delete(live.readPaths.values().next().value);
  if (!live.frame) live.frame = requestAnimationFrame(() => {
    live.frame = 0;
    renderGraphPanel();
  });
}

async function refreshIngestViews() {
  const results = await Promise.allSettled([
    refreshGraph(), refreshFiles(), refreshRawBoard(), refreshRuns(), refreshRetrievalStatus(),
  ]);
  const failure = results.find(result => result.status === "rejected");
  if (failure) showToast("작업실 상태 갱신 실패 · " + failure.reason.message, "error");
}

async function ingestWithProgress(resume, payload, onEvent) {
  const stream = resume ? "/api/v2/ingest/resume/stream" : "/api/v2/ingest/start/stream";
  const route = resume ? "/api/v2/ingest/resume" : "/api/v2/ingest/start";
  const resp = await fetch(stream, {
    method: "POST",
    headers: { Accept: "text/event-stream", "Content-Type": "application/json", "X-Studio-Token": state.token },
    body: JSON.stringify({ ...payload, expectedRoot: state.workspaceRoot }),
  });
  if ([404, 405, 406, 415, 501].includes(resp.status)) {
    const result = await apiPost(route, payload);
    if (result.body.run_id) return result.body;
    throw new Error(result.body.error || `실행 실패 (${result.status})`);
  }
  if (!resp.ok || !resp.headers.get("Content-Type")?.includes("text/event-stream")) {
    const data = await resp.json().catch(() => ({}));
    if (data.run_id) return data;
    throw new Error(data.error || `진행 응답을 읽을 수 없습니다 (${resp.status})`);
  }
  let failure = "";
  for await (const { eventType, payload: event } of readEvents(resp)) {
    onEvent(eventType, event);
    if (eventType === "error") failure = event.error || event.errors?.join(" · ") || "위키 추가 실패";
    if (eventType === "done") {
      const record = event.run || event;
      const run = record.state || record;
      if (run.run_id) return run;
    }
  }
  throw new Error(failure || "진행 연결이 종료되었습니다. 실행 기록을 확인하세요.");
}

function updateStopButtons(live) {
  for (const button of live.stopButtons) {
    button.hidden = !live.canCancel;
    button.disabled = !live.runId || live.stopping;
    button.textContent = live.stopping ? "중단 요청 중…" : "작업 중단";
  }
}

async function stopIngest() {
  const live = state.ingestGraph;
  if (!live?.runId || !live.canCancel || live.stopping) return;
  live.stopping = true;
  updateStopButtons(live);
  try {
    const result = await apiPost("/api/v2/ingest/cancel", { runId: live.runId });
    if (state.ingestGraph !== live || !live.canCancel) return;
    if (result.status === 409) {
      live.canCancel = false;
      showToast("이미 반영 단계에 들어갔거나 종료된 작업입니다.");
    } else if (!result.ok) {
      throw new Error(result.body.error || "중단 요청 실패");
    } else {
      live.setProgress("진행 중인 요청이 끝나면 중단합니다. 완료한 초안은 보관합니다.");
    }
  } catch (err) {
    if (state.ingestGraph === live) {
      live.stopping = false;
      reportError(err);
    }
  } finally {
    if (state.ingestGraph === live) updateStopButtons(live);
  }
}

async function runIngest(options, card = null) {
  if (state.ingestGraph) return;
  const resume = Boolean(options.runId);
  const live = { nodes: new Map(), edges: new Map(), activeScanPaths: [], readPaths: new Set(), frame: 0 };
  state.ingestGraph = live;
  previewSelection = false;
  setIngestStage("active");
  let certifiedRefresh;
  let drafted = resume ? state.activeRun.completed_unit_ids?.length || 0 : 0;
  live.canCancel = !state.legacyServer && !options.decision;
  live.stopButtons = [$("stop-ingest-btn")];
  if (card && live.canCancel) {
    live.chatStop = actionButton("작업 중단", stopIngest, "btn-danger");
    card.links.append(live.chatStop);
    live.stopButtons.push(live.chatStop);
  }
  live.setProgress = setProgress;
  updateStopButtons(live);
  const strip = $("ingest-stream-status");
  function setProgress(message) {
    strip.textContent = message;
    if (card) card.status.textContent = message;
  }
  try {
    if (resume) {
      ingestLoom.hydrateRun(state.activeRun);
      pipelineDeck.applyFinalState(state.activeRun);
      for (const mapping of state.activeRun.unit_mappings || []) {
        if (mapping.targetPath) updateIngestGraph("unit_drafted", mapping);
      }
    } else {
      options = { ...options, parallelism: options.parallelism || Number($("ingest-parallelism-select")?.value || 6) };
      ingestLoom.reset(options);
      pipelineDeck.beginRun(options);
      card?.loom?.reset(options);
      if (!card) {
        const reduced = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
        document.querySelector("#view-ingest .ingest-layout")?.scrollTo?.({ top: 0, behavior: reduced ? "auto" : "smooth" });
      }
    }
    setProgress(options.decision ? "검토 결과 반영 중…" : "원문 확인 중…");
    strip.classList.remove("hidden");
    $("loom-summary").hidden = true;
    $("approve-ingest-btn").disabled = $("reject-ingest-btn").disabled = true;
    updateSelection(false);
    updatePromoteButtonVisibility();
    renderRunList();
    // Continue a stopped run with the saved model and effort, even after a reload.
    const run = await ingestWithProgress(resume, resume && !options.decision ? options : {
      ...options,
      model: $("model-input").value.trim() || (resume ? state.activeRun.model : ""),
      reasoningEffort: state.reasoningEffort,
    }, (type, event) => {
      if (type === "node_start" && event.runId) live.runId = event.runId;
      if ((type === "node_start" && ["review_gate", "apply_and_gate", "refresh_retrieval"].includes(event.node))
          || ["cancelled", "interrupted", "certified", "error", "done"].includes(type)) live.canCancel = false;
      updateStopButtons(live);
      ingestLoom.ingestEvent(type, event);
      pipelineDeck.handleEvent(type, event);
      if (card) {
        card.events.push([type, event]);
        card.loom?.ingestEvent(type, event);
      }
      updateIngestGraph(type, event);
      if (live.stopping && live.canCancel) return;
      if (type === "node_start" || type === "node_end") {
        setProgress((ingestStages[event.node] || event.node) + (type === "node_end" ? " 완료" : " 진행 중…"));
      } else if (type === "unit_drafted") {
        setProgress(`초안 ${++drafted}개 · ${event.title || event.targetPath || event.unitId}`);
      } else if (type === "quarantined") {
        setProgress(`복구 불가 대상 ${event.targets?.length || 0}개 격리`);
      } else if (type === "interrupt" || type === "interrupted") {
        setProgress("위키 반영 전 검토 대기");
      } else if (type === "certified") {
        setProgress(`위키 ${event.writtenTargets?.length || 0}개 검증 · 검색 갱신 중`);
        certifiedRefresh = refreshIngestViews();
      } else if (type === "rejected") {
        setProgress("위키 반영 거절");
      } else if (type === "error") {
        setProgress(event.error || event.errors?.join(" · ") || "위키 추가 오류");
      }
    });
    if (resume) $("review-feedback").value = "";
    showRunOnLoom(run);
    renderIngestState(run);
    if (run.status === "certified" && state.latestLint) void runWikiLint().catch(reportError);
    if (run.status === "cancelled") showToast(runSummary(run));
    if (card) {
      card.run = run;
      card.events = [];
      card.loom?.hydrateRun(run);
      card.status.textContent = runSummary(run);
      card.status.dataset.status = run.status;
      card.reviewButton?.remove();
      if (run.status === "cancelled") {
        card.reviewButton = actionButton("중단한 작업 보기", () => {
          if (state.ingestGraph) return;
          switchTab("ingest");
          renderIngestState(run);
          showRunOnLoom(run);
          $("continue-ingest-btn").focus();
        });
        card.links.append(card.reviewButton);
      } else if (run.status === "interrupted") {
        card.reviewButton = actionButton("초안 검토하기", () => {
          if (state.ingestGraph) return;
          switchTab("ingest");
          renderIngestState(run);
          showRunOnLoom(run);
          $("review-card").scrollIntoView({ block: "nearest" });
        });
        card.links.append(card.reviewButton);
      }
      if (run.status === "certified") {
        for (const path of run.written_targets || []) {
          card.links.append(actionButton(path, () => openDocument(path), "citation-chip"));
        }
      }
    }
  } catch (err) {
    const message = "위키 추가 상태 확인 필요 · " + err.message;
    pipelineDeck.handleEvent("connection_lost", { error: err.message });
    $("loom-summary").textContent = message;
    if (card) card.status.textContent = message;
    showToast(message, "error");
  } finally {
    live.canCancel = false;
    updateStopButtons(live);
    live.chatStop?.remove();
    // A later refresh must win even if certification and the final record arrive together.
    await certifiedRefresh;
    await refreshIngestViews();
    cancelAnimationFrame(live.frame);
    state.ingestGraph = null;
    renderGraphPanel();
    renderRunList();
    strip.classList.add("hidden");
    $("loom-summary").hidden = false;
    $("approve-ingest-btn").disabled = $("reject-ingest-btn").disabled = false;
    updateSelection(false);
    updatePromoteButtonVisibility();
  }
}

function startIngest() {
  if (state.selectedRaw.size && !promotingChat) return runIngest(boardOptions());
}

async function resumeIngest(decision) {
  if (!state.activeRun || promotingChat) return;
  const runId = state.activeRun.run_id;
  const card = [...chatLoomCards.values()].flat().find(item => item.run?.run_id === runId);
  if (!decision && state.activeRun.status === "cancelled") return runIngest({ runId }, card);
  return runIngest({ runId, decision, feedback: $("review-feedback").value.trim() }, card);
}

/* ---------- Navigation & Bootstrap ---------- */

function switchTab(name) {
  const tabs = ["chat", "ingest", "email"];
  const target = tabs.includes(name) ? name : "chat";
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
  syncTruss();
}

/* ---------- Outlook Email Tab ---------- */

function formatEmailDate(iso) {
  if (!iso) return "시각 미상";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function updateEmailControls() {
  const busy = state.emailBusy;
  const available = Boolean(state.emailStatus?.canExport);
  const hasFolders = state.emailFolders.length > 0;
  const hasMessages = state.emailMessages.length > 0;
  const selectedCount = state.emailSelected.size;
  const exportedCount = state.emailMessages.filter(m => m.alreadyExported).length;
  $("email-refresh-folders-btn").disabled = busy;
  $("email-folder-select").disabled = busy || !hasFolders;
  $("email-days-select").disabled = busy || !hasFolders;
  $("email-limit-select").disabled = busy || !hasFolders;
  $("email-subfolders-checkbox").disabled = busy || !hasFolders;
  $("email-load-btn").disabled = busy || !available || !hasFolders || !$("email-folder-select").value;
  $("email-select-new-btn").disabled = busy || !hasMessages;
  $("email-select-all-btn").disabled = busy || !hasMessages;
  $("email-clear-selection-btn").disabled = busy || !selectedCount;
  $("email-save-images-checkbox").disabled = busy;
  $("email-ocr-checkbox").disabled = busy;
  $("email-export-btn").disabled = busy || !available || !selectedCount;
  $("email-export-wiki-btn").disabled = busy || !available || !selectedCount;
  $("email-selected-count").textContent = exportedCount
    ? `${selectedCount}통 선택 · 이미 저장됨 ${exportedCount}통`
    : `${selectedCount}통 선택`;
}

function renderEmailFolderOptions() {
  const select = $("email-folder-select");
  const prev = select.value;
  select.replaceChildren();
  if (!state.emailFolders.length) {
    select.append(new Option("조회된 Outlook 폴더가 없습니다", ""));
    updateEmailControls();
    return;
  }
  const byStore = new Map();
  for (const folder of state.emailFolders) {
    const store = folder.storeName || "Outlook";
    if (!byStore.has(store)) byStore.set(store, []);
    byStore.get(store).push(folder);
  }
  let defaultPath = "";
  for (const [store, folders] of byStore) {
    const group = document.createElement("optgroup");
    group.label = store;
    for (const folder of folders) {
      const label = `${folder.fullPath} (${folder.itemCount}통)`;
      group.append(new Option(label, folder.fullPath));
      if (!defaultPath && /(받은 편지함|inbox)$/i.test(folder.name)) defaultPath = folder.fullPath;
    }
    select.append(group);
  }
  const exists = state.emailFolders.some(f => f.fullPath === prev);
  select.value = exists ? prev : (defaultPath || state.emailFolders[0].fullPath);
  updateEmailControls();
}

function renderEmailMessageList() {
  const host = $("email-message-list");
  clearElement(host);
  $("email-dest-label").textContent = state.emailOutputRelDir
    ? `저장 위치 · ${state.emailOutputRelDir}/`
    : "저장 위치 · raw/outlook/";
  if (!state.emailMessages.length) {
    host.append(element("p", "조회된 메일이 없습니다. 폴더나 조회 기간을 변경해 보세요.", "doc-meta"));
    updateEmailControls();
    return;
  }
  for (const msg of state.emailMessages) {
    const row = element("div", null, "email-row");
    const left = element("label", null, "email-row-left");
    const checkbox = element("input");
    checkbox.type = "checkbox";
    checkbox.value = msg.dedupKey;
    checkbox.checked = state.emailSelected.has(msg.dedupKey);
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) state.emailSelected.add(msg.dedupKey);
      else state.emailSelected.delete(msg.dedupKey);
      updateEmailControls();
    });
    const body = element("span", null, "email-row-body");
    body.append(element("span", msg.subject || "(제목 없음)", "email-row-subject"));
    const sender = msg.senderName && msg.senderEmail
      ? `${msg.senderName} <${msg.senderEmail}>`
      : (msg.senderEmail || msg.senderName || "발신자 미상");
    const extras = [
      formatEmailDate(msg.receivedAt),
      sender,
      msg.imageCount > 0 && `이미지 ${msg.imageCount}`,
      msg.attachmentCount > 0 && `첨부 ${msg.attachmentCount}`,
    ].filter(Boolean).join(" · ");
    body.append(element("span", extras, "email-row-meta"));
    left.append(checkbox, body);

    const right = element("div", null, "email-row-right");
    right.append(element("span", msg.alreadyExported ? "저장됨" : "신규",
      msg.alreadyExported ? "badge badge-success" : "badge badge-warn"));
    if (msg.alreadyExported && msg.exportedFile && state.emailOutputRelDir) {
      const relPath = `${state.emailOutputRelDir}/${msg.exportedFile}`;
      right.append(actionButton("열기", () => openDocument(relPath), "btn-sm"));
    }
    row.append(left, right);
    host.append(row);
  }
  updateEmailControls();
}

async function loadOutlookFolders() {
  state.emailInitialized = true;
  state.emailBusy = true;
  $("email-status-badge").className = "badge";
  $("email-status-badge").textContent = "연결 확인 중";
  updateEmailControls();
  try {
    const status = await apiGet("/api/v2/outlook/status");
    state.emailStatus = status;
    $("email-status-note").textContent = status.reason || "";
    if (!status.canExport) {
      $("email-status-badge").className = "badge badge-warn";
      $("email-status-badge").textContent = status.platform === "win32" ? "설정 필요" : "Windows 전용";
      state.emailFolders = [];
      renderEmailFolderOptions();
      return;
    }
    const data = await apiGet("/api/v2/outlook/folders");
    state.emailFolders = data.folders || [];
    $("email-status-badge").className = "badge badge-success";
    $("email-status-badge").textContent = `연결됨 · 폴더 ${state.emailFolders.length}개`;
    renderEmailFolderOptions();
  } catch (err) {
    $("email-status-badge").className = "badge badge-danger";
    $("email-status-badge").textContent = "연결 실패";
    $("email-status-note").textContent = err.message;
    state.emailFolders = [];
    renderEmailFolderOptions();
  } finally {
    state.emailBusy = false;
    updateEmailControls();
  }
}

async function loadOutlookMessages(event) {
  event?.preventDefault();
  const folder = $("email-folder-select").value;
  if (!folder || state.emailBusy) return;
  state.emailBusy = true;
  $("email-load-btn").textContent = "불러오는 중…";
  updateEmailControls();
  try {
    const rawDays = $("email-days-select").value;
    const days = rawDays === "all" ? null : Number(rawDays);
    const limit = Number($("email-limit-select").value || 100);
    const subfolders = $("email-subfolders-checkbox").checked;
    const res = await apiPost("/api/v2/outlook/messages", { folder, days, limit, subfolders });
    if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
    state.emailMessages = res.body.messages || [];
    state.emailOutputRelDir = res.body.outputRelDir || "";
    state.emailSelected = new Set(state.emailMessages.filter(m => !m.alreadyExported).map(m => m.dedupKey));
    renderEmailMessageList();
    if (res.body.errors?.length) {
      showToast(`일부 메일(${res.body.errors.length}건)을 읽지 못했습니다.`, "error");
    }
  } catch (err) {
    showToast("메일 불러오기 실패 · " + err.message, "error");
  } finally {
    state.emailBusy = false;
    $("email-load-btn").textContent = "메일 불러오기";
    updateEmailControls();
  }
}

function renderEmailExportResult(result) {
  const card = $("email-result-card");
  card.classList.remove("hidden");
  const badge = $("email-result-badge");
  badge.className = result.failed > 0 ? "badge badge-warn" : "badge badge-success";
  badge.textContent = result.failed > 0 ? "일부 실패" : "저장 완료";

  const meta = $("email-result-meta");
  clearElement(meta);
  const stats = [
    ["새로 저장", `${result.exported || 0}통`],
    ["이미 저장됨(스킵)", `${result.skipped || 0}통`],
    ["저장 이미지", `${result.imagesSaved || 0}장`],
    ["실패", `${result.failed || 0}건`],
  ];
  for (const [label, value] of stats) {
    const box = element("div", null, "meta-box");
    box.append(element("div", label, "meta-label"), element("div", value, "meta-value"));
    meta.append(box);
  }

  const filesWrap = $("email-result-files");
  clearElement(filesWrap);
  const paths = result.exportedPaths || [];
  for (const relPath of paths.slice(0, 20)) {
    filesWrap.append(actionButton(relPath, () => openDocument(relPath), "citation-chip"));
  }
  if (paths.length > 20) {
    filesWrap.append(element("span", `외 ${paths.length - 20}건`, "doc-meta"));
  }

  const errList = $("email-result-errors");
  clearElement(errList);
  const errs = result.errors || [];
  if (errs.length || result.indexError) {
    errList.classList.remove("hidden");
    for (const item of errs) {
      errList.append(element("li", `${item.subject || item.entryId || item.folder || "메일"} · ${item.error}`));
    }
    if (result.indexError) errList.append(element("li", `인덱스 저장 실패 · ${result.indexError}`));
  } else {
    errList.classList.add("hidden");
  }
}

function formatRemainingSeconds(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  const rounded = Math.max(1, Math.round(seconds));
  if (rounded < 60) return `약 ${rounded}초 남음`;
  const min = Math.floor(rounded / 60);
  const sec = rounded % 60;
  return sec ? `약 ${min}분 ${sec}초 남음` : `약 ${min}분 남음`;
}

function showEmailExportProgress({ processed = 0, total = 0, exported = 0, imagesSaved = 0, subject = "", phaseText = "", startedAt = 0 } = {}) {
  const wrap = $("email-export-progress-wrap");
  const bar = $("email-export-progress-bar");
  const label = $("email-export-progress-label");
  const eta = $("email-export-progress-eta");
  const current = $("email-export-progress-current");
  wrap.hidden = false;
  if (total > 0) {
    bar.max = total;
    bar.value = Math.min(total, processed);
    const pct = Math.min(100, Math.round((processed * 100) / total));
    label.textContent = phaseText || `${processed} / ${total}통 처리 (${pct}% · 저장 ${exported} · 이미지 ${imagesSaved}장)`;
    const remaining = Math.max(0, total - processed);
    if (remaining === 0) {
      eta.textContent = phaseText ? "" : "마무리 중…";
    } else if (processed > 0 && startedAt > 0) {
      const elapsedSec = (Date.now() - startedAt) / 1000;
      const etaText = formatRemainingSeconds((elapsedSec / processed) * remaining);
      eta.textContent = `남은 메일 ${remaining}통${etaText ? " · " + etaText : ""}`;
    } else {
      eta.textContent = `남은 메일 ${remaining}통`;
    }
  } else {
    bar.removeAttribute("value");
    label.textContent = phaseText || `${processed}통 처리 중 (저장 ${exported} · 이미지 ${imagesSaved}장)`;
    eta.textContent = "";
  }
  current.textContent = subject ? `현재 메일 · ${subject}` : "";
}

async function runEmailExportRequest(payload, onProgress) {
  const response = await fetch("/api/v2/outlook/export/stream", {
    method: "POST",
    headers: {
      Accept: "text/event-stream",
      "Content-Type": "application/json",
      "X-Studio-Token": state.token,
    },
    body: JSON.stringify({ ...payload, expectedRoot: state.workspaceRoot }),
  });
  if (response.status === 404 || response.status === 405) {
    await response.text();
    const fallback = await apiPost("/api/v2/outlook/export", payload);
    if (!fallback.ok) throw new Error(fallback.body.error || `HTTP ${fallback.status}`);
    return fallback.body;
  }
  if (!response.ok || !response.body) {
    const errBody = await response.json().catch(() => ({}));
    throw new Error(errBody.error || `HTTP ${response.status}`);
  }
  let finalResult = null;
  for await (const { eventType, payload: evt } of readEvents(response)) {
    if (eventType === "start" || eventType === "progress" || eventType === "phase") {
      onProgress(eventType, evt);
    } else if (eventType === "error") {
      throw new Error(evt.error || "이메일 저장 실패");
    } else if (eventType === "done") {
      finalResult = evt;
      break;
    }
  }
  if (!finalResult) throw new Error("저장 완료 응답을 받기 전에 연결이 종료되었습니다.");
  return finalResult;
}

async function exportSelectedEmails(openInWikiTab = false) {
  const folder = $("email-folder-select").value;
  if (!folder || !state.emailSelected.size || state.emailBusy) return;
  state.emailBusy = true;
  const activeBtn = openInWikiTab ? $("email-export-wiki-btn") : $("email-export-btn");
  const originalLabel = activeBtn.textContent;
  activeBtn.textContent = "저장 중…";
  updateEmailControls();
  const dedupKeys = [...state.emailSelected];
  const startedAt = Date.now();
  let lastProgress = { processed: 0, total: dedupKeys.length, exported: 0, imagesSaved: 0, subject: "" };
  showEmailExportProgress({ ...lastProgress, startedAt });
  try {
    const rawDays = $("email-days-select").value;
    const days = rawDays === "all" ? null : Number(rawDays);
    const limit = Number($("email-limit-select").value || 100);
    const subfolders = $("email-subfolders-checkbox").checked;
    const saveImages = $("email-save-images-checkbox").checked;
    const enableOcr = $("email-ocr-checkbox").checked;
    const result = await runEmailExportRequest(
      { folder, days, limit, subfolders, saveImages, enableOcr, dedupKeys },
      (type, evt) => {
        if (type === "start") {
          lastProgress = { ...lastProgress, total: evt.total ?? dedupKeys.length };
          showEmailExportProgress({ ...lastProgress, startedAt });
        } else if (type === "progress") {
          lastProgress = {
            processed: evt.processed ?? lastProgress.processed,
            total: evt.total ?? lastProgress.total,
            exported: evt.exported ?? lastProgress.exported,
            imagesSaved: evt.imagesSaved ?? lastProgress.imagesSaved,
            subject: evt.subject || "",
          };
          showEmailExportProgress({ ...lastProgress, startedAt });
        } else if (type === "phase") {
          showEmailExportProgress({ ...lastProgress, phaseText: evt.message || "마무리 중…", subject: "", startedAt });
        }
      },
    );
    renderEmailExportResult(result);
    const exportedPaths = result.exportedPaths || [];
    const exportedByKey = result.exportedByKey || {};
    const exportedSet = new Set(exportedPaths);
    for (const msg of state.emailMessages) {
      const savedRel = exportedByKey[msg.dedupKey];
      if (savedRel) {
        msg.alreadyExported = true;
        msg.exportedFile = savedRel.split("/").pop();
      }
    }
    state.emailSelected.clear();
    renderEmailMessageList();
    await Promise.allSettled([refreshFiles(), refreshRawBoard()]);
    showToast(`이메일 ${result.exported || 0}통 저장 완료 (이미지 ${result.imagesSaved || 0}장)`);
    if (openInWikiTab && exportedSet.size && !$("tab-ingest").disabled) {
      state.selectedRaw = new Set(exportedSet);
      previewSelection = true;
      switchTab("ingest");
      document.querySelector('.filter-btn[data-filter="attention"]')?.click();
      updateSelection(true);
    }
  } catch (err) {
    showToast("이메일 저장 실패 · " + err.message, "error");
  } finally {
    state.emailBusy = false;
    activeBtn.textContent = originalLabel;
    $("email-export-progress-wrap").hidden = true;
    updateEmailControls();
  }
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
const binaryRawFile = /\.(pdf|docx|pptx|doc|rtf|hwp|hwpx|hml|hwpml|xls|xlsx|png|jpe?g|webp)$/i;
const supportedRawFile = name => textRawFile.test(name) || binaryRawFile.test(name);
const batchBudget = 10_000_000;

function encodeBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const parts = [];
  // Multiples of three keep padding in the final piece and bound the argument list.
  const step = 24 * 1024;
  for (let i = 0; i < bytes.length; i += step) {
    parts.push(btoa(String.fromCharCode(...bytes.subarray(i, i + step))));
  }
  return parts.join("");
}
let intakeBusy = false;

function setIntakeBusy(busy) {
  intakeBusy = busy;
  for (const id of ["upload-raw-btn", "upload-folder-btn", "import-folder-btn"]) {
    $(id).disabled = busy || state.mode !== "wiki";
  }
  if (!busy) $("intake-progress").hidden = true;
}

function showIntakeProgress(label, done, total) {
  $("intake-progress").hidden = false;
  $("intake-progress-label").textContent = label;
  const bar = $("intake-progress-bar");
  if (total) {
    bar.max = total;
    bar.value = done;
  } else {
    bar.removeAttribute("value");
  }
}

function pickedFiles(files) {
  return Array.from(files, file => ({ file, relativePath: file.webkitRelativePath || file.name }));
}

async function droppedFiles(transfer, failures) {
  // Capture protected drag data before the first asynchronous directory read.
  const fallback = pickedFiles(transfer.files);
  const items = Array.from(transfer.items || []).filter(item => item.kind === "file");
  const entries = items.map(item => item.webkitGetAsEntry?.());
  if (!entries.some(Boolean)) return fallback;
  const looseFiles = items.map((item, index) => entries[index] ? null : item.getAsFile?.());
  const files = [];

  async function visit(entry, prefix) {
    if (entry.name.startsWith(".")) return;
    const relativePath = prefix + entry.name;
    try {
      if (entry.isFile && supportedRawFile(entry.name)) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        files.push({ file, relativePath });
      } else if (entry.isDirectory) {
        const reader = entry.createReader();
        while (true) {
          const page = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
          if (!page.length) break;
          for (const child of page) await visit(child, relativePath + "/");
        }
      }
    } catch (err) {
      failures.push({ name: relativePath, error: err.message || "읽을 수 없습니다." });
    }
  }

  for (const [index, entry] of entries.entries()) {
    if (entry) await visit(entry, "");
    else if (looseFiles[index]) files.push(...pickedFiles([looseFiles[index]]));
  }
  return files;
}

async function finishIntake(added, skipped, failures, truncated = false) {
  let summary = `신규 ${added.length}개 추가 · 중복 스킵 ${skipped}개`;
  if (failures.length) {
    const first = failures[0];
    summary += ` · 실패 ${failures.length}개 (${first.name || first.path || "원문"} · ${first.error})`;
  }
  if (truncated) summary += " · 500개 한도 도달";
  try {
    await Promise.all([refreshFiles(), refreshRawBoard(), refreshCoverageAfterWrite()]);
    const blocked = new Set(state.rawBoard.sources.filter(s => s.extractionIssues?.length).map(s => s.path));
    const held = added.filter(item => blocked.has(item.path));
    if (held.length) summary += ` · 추출 확인 필요 ${held.length}개`;
    for (const { path } of added) if (!blocked.has(path)) state.selectedRaw.add(path);
    if (added.length) {
      if (state.boardFilter === "certified") {
        state.boardFilter = "all";
        for (const btn of document.querySelectorAll(".filter-btn")) {
          btn.classList.toggle("active", btn.dataset.filter === "all");
        }
      }
      previewSelection = true;
      renderRawSourceChecklist();
    }
  } catch (err) {
    summary += ` · 목록 갱신 실패 (${err.message})`;
    showToast(summary, "error");
    return;
  }
  showToast(summary, failures.length ? "error" : "info");
}

async function uploadCollectedFiles(collect) {
  if (intakeBusy || state.mode !== "wiki") return;
  setIntakeBusy(true);
  showIntakeProgress("추가할 원문 확인 중…");
  const added = [], failures = [];
  let skipped = 0, processed = 0, legacy = false;
  try {
    const files = (await collect(failures)).filter(({ file, relativePath }) =>
      supportedRawFile(file.name) && !relativePath.split("/").some(part => part.startsWith(".")));
    if (!files.length && !failures.length) {
      showToast("추가할 수 있는 원문 파일이 없습니다.");
      return;
    }

    const label = files.some(({ file }) => binaryRawFile.test(file.name)) ? "문서 변환 및 업로드 중…" : "배치 업로드 중";
    const progress = () => showIntakeProgress(
      `${label} ${processed} / ${files.length} · 중복 스킵 ${skipped}`, processed, files.length);
    progress();
    let batch = [];
    const encoder = new TextEncoder();
    const envelopeSize = encoder.encode(JSON.stringify({
      files: [], dedupeByHash: true, expectedRoot: state.workspaceRoot,
    })).length;
    let batchSize = envelopeSize;

    async function flush() {
      if (!batch.length) return;
      try {
        if (!legacy) {
          const res = await apiPost("/api/v2/files/upload-batch", { files: batch, dedupeByHash: true });
          if (res.status === 404) legacy = true;
          else {
            if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
            added.push(...res.body.uploaded);
            skipped += res.body.skipped.length;
            failures.push(...res.body.failed);
          }
        }
        if (legacy) {
          for (const { name, content, contentBase64 } of batch) {
            try {
              if (contentBase64 !== undefined) throw new Error("이 서버는 PDF/Office 업로드를 지원하지 않습니다.");
              let res = await apiPost("/api/v2/files/upload", { name, content });
              // Older servers can reject the first request on the reused socket
              // after a missing batch route. Only retry an HTTP parser rejection.
              if ([400, 414, 431, 501].includes(res.status) && res.contentType?.startsWith("text/html")) {
                res = await apiPost("/api/v2/files/upload", { name, content });
              }
              if (!res.ok || !res.body.path) throw new Error(res.body.error || `HTTP ${res.status}`);
              added.push(res.body);
            } catch (err) {
              failures.push({ name, error: err.message });
            }
          }
        }
      } catch (err) {
        for (const file of batch) failures.push({ name: file.relativePath, error: err.message });
      }
      processed += batch.length;
      batch = [];
      batchSize = envelopeSize;
      progress();
    }

    for (const { file, relativePath } of files) {
      try {
        const binary = binaryRawFile.test(file.name);
        const limit = binary ? 25_000_000 : 2_000_000;
        if (file.size > limit) throw new Error(`${limit / 1_000_000} MB를 초과합니다.`);
        const item = { name: file.name, relativePath };
        let size;
        if (binary) {
          size = encoder.encode(JSON.stringify({ ...item, contentBase64: "" })).length + 4 * Math.ceil(file.size / 3);
          if (batchSize + size + 1 > batchBudget) await flush();
          item.contentBase64 = encodeBase64(await file.arrayBuffer());
        } else {
          item.content = await file.text();
          size = encoder.encode(JSON.stringify(item)).length;
        }
        if (batch.length >= 30 || batchSize + size + 1 > batchBudget) await flush();
        batchSize += size + (batch.length ? 1 : 0);
        batch.push(item);
        // The API accepts whole files. An oversized document travels alone.
        if (batchSize >= batchBudget) await flush();
      } catch (err) {
        failures.push({ name: relativePath, error: err.message });
        processed++;
        progress();
      }
    }
    await flush();
    await finishIntake(added, skipped, failures);
  } catch (err) {
    reportError(err);
  } finally {
    setIntakeBusy(false);
  }
}

function setImportPending(pending) {
  for (const id of ["import-folder-fields", "import-folder-submit", "import-folder-close", "import-folder-cancel"]) {
    $(id).disabled = pending;
  }
}

async function pickImportFolder() {
  setImportPending(true);
  const status = $("import-folder-status");
  const input = $("import-folder-path");
  status.textContent = "폴더 선택 창을 여는 중…";
  try {
    const res = await apiPost("/api/v2/folders/pick", {}, false);
    if (res.status === 501) {
      status.textContent = "폴더 선택 창을 사용할 수 없습니다. 경로를 직접 입력하세요.";
    } else {
      if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
      if (!res.body.cancelled) input.value = res.body.path;
      status.textContent = "";
    }
  } catch (err) {
    status.textContent = err.message;
  } finally {
    setImportPending(false);
    input.focus();
  }
}

async function importLocalFolder(event) {
  event.preventDefault();
  const input = $("import-folder-path");
  const status = $("import-folder-status");
  const folderPath = input.value.trim();
  if (!folderPath) {
    status.textContent = "로컬 폴더 경로를 입력하세요.";
    input.focus();
    return;
  }
  if (intakeBusy || state.mode !== "wiki" || $("import-folder-submit").disabled) return;
  setIntakeBusy(true);
  setImportPending(true);
  status.textContent = "원문을 가져오는 중…";
  try {
    const res = await apiPost("/api/v2/files/import-folder", {
      folderPath, recursive: $("import-folder-recursive").checked,
      dedupeByHash: $("import-folder-dedupe").checked, maxFiles: 500,
    });
    if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
    const { imported, skipped, failed, truncated } = res.body;
    await finishIntake(imported, skipped.length, failed, truncated);
    $("import-folder-dialog").close();
  } catch (err) {
    status.textContent = err.message;
  } finally {
    setImportPending(false);
    setIntakeBusy(false);
  }
}

function buildFromChatSource(path, card) {
  return runIngest(boardOptions([path]), card);
}

async function promoteActiveConversation(buildWiki = false) {
  const id = state.activeConversationId;
  if (!id || state.mode !== "wiki" || promotingChat || state.ingestGraph || state.activeAbort) return;
  const position = $("chat-messages").querySelectorAll(".msg-user, .msg-assistant").length;
  promotingChat = true;
  updatePromoteButtonVisibility();
  updateSelection(false);
  try {
    const res = await apiPost(`/api/v2/conversations/${encodeURIComponent(id)}/promote`, {});
    const path = res.body.path;
    if (!res.ok || !path) throw new Error(res.body.error || `원문 저장 실패 (${res.status})`);
    if (id === state.activeConversationId) switchTab("chat");
    const card = createMiniCard(path, id, position);
    if (buildWiki) {
      await buildFromChatSource(path, card);
    } else {
      const build = actionButton("저장한 원문으로 위키 만들기", () => {
        if (promotingChat || state.ingestGraph) {
          showToast("진행 중인 작업이 끝난 뒤 실행하세요.");
          return;
        }
        build.remove();
        buildFromChatSource(path, card);
      });
      card.links.append(build);
      showToast("원문 저장 완료 · " + path);
      await Promise.all([refreshFiles(), refreshRawBoard(), refreshCoverageAfterWrite()]);
    }
  } finally {
    promotingChat = false;
    updatePromoteButtonVisibility();
    updateSelection(false);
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
  settingsDraft = { models: state.llmModels, usesSavedCatalog: true, revision: 0 };
  $("llm-base-url").value = config?.baseUrl || "";
  syncPreset();
  $("llm-clear-key").disabled = !config?.hasApiKey;
  renderKeyStatus();
  $("llm-reasoning-format").value = config?.reasoningFormat || "auto";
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
  const engines = health.extraction;
  if (!engines) return;
  const engine = /^kordoc-\d/.test(engines.kordoc) ? "kordoc 연결됨" : "kordoc 필요";
  const ocr = engines.ocr === "off" ? "OCR 꺼짐" : engines.ocr === "unavailable" ? "OCR 설치 확인 필요" : "로컬 OCR 켜짐";
  $("optional-formats").textContent = `HWP · HWPX · HML · HWPML · XLS · XLSX (${engine}) · PNG · JPG · WebP (${ocr})`;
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
  $("raw-dropzone").hidden = !hasIngest;
  $("runs-section").classList.toggle("hidden", !hasIngest);
  $("onnx-settings-btn").hidden = state.mode !== "wiki";
  $("status-onnx-settings-btn").hidden = $("onnx-settings-btn").hidden;
  setIntakeBusy(false);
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
  for (const [label, refresh] of panels) {
    void refresh().catch(err => showToast(`${label} 불러오기 실패 · ${err.message}`, "error"));
  }
  updatePromoteButtonVisibility();
}

const LAYOUT_STORAGE_PREFIX = "doctology.v2.layout.";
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

const panelToggleSetters = {};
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
    if (className === "wide-panels") resetCustomPanelWidths({ persist: true });
    panelToggleSetters[className](active, true);
    if (className === "right-collapsed" || className === "wide-panels") {
      requestAnimationFrame(() => refreshGraphAfterResize());
    }
  });
}

const customPanelWidths = { left: null, right: null };
const panelHandles = { left: $("resize-left-handle"), right: $("resize-right-handle") };
const panelNodes = { left: $("library"), right: $("inspector") };

let customWidthRuleIndex = -1;

function layoutStyleSheet() {
  for (const sheet of document.styleSheets || []) {
    try {
      if (sheet.href && new URL(sheet.href, location.href).pathname.endsWith("/styles.css")) {
        void sheet.cssRules;
        return sheet;
      }
    } catch { /* Ignore unreadable stylesheets. */ }
  }
  return null;
}

function syncCustomPanelWidthRule() {
  const sheet = layoutStyleSheet();
  if (!sheet) return;
  if (customWidthRuleIndex >= 0 && customWidthRuleIndex < sheet.cssRules.length) {
    sheet.deleteRule(customWidthRuleIndex);
    customWidthRuleIndex = -1;
  }
  const declarations = [];
  if (customPanelWidths.left !== null) declarations.push(`--left-custom-width:${customPanelWidths.left}px`);
  if (customPanelWidths.right !== null) declarations.push(`--right-custom-width:${customPanelWidths.right}px`);
  if (declarations.length) {
    customWidthRuleIndex = sheet.insertRule(`#studio-shell{${declarations.join(";")}}`, sheet.cssRules.length);
  }
}

function refreshGraphAfterResize() {
  if ($("inspector-graph-view")?.classList.contains("active") && (state.knowledgeGraph.nodes.length || state.ingestGraph)) {
    renderGraphPanel();
  }
}

function activePanelWidth(side) {
  const shell = $("studio-shell");
  if (shell.classList.contains(`${side}-collapsed`)) return 0;
  if (customPanelWidths[side] !== null) return customPanelWidths[side];
  return panelNodes[side]?.getBoundingClientRect().width || PANEL_RESIZE_BOUNDS[side].min;
}

function activeResizerCount() {
  const shell = $("studio-shell");
  return (shell.classList.contains("left-collapsed") ? 0 : 1) + (shell.classList.contains("right-collapsed") ? 0 : 1);
}

function applyCustomPanelWidth(side, width, { persist = false } = {}) {
  const shell = $("studio-shell");
  const spec = PANEL_RESIZE_BOUNDS[side];
  const handle = panelHandles[side];
  const prefName = LAYOUT_STORAGE_PREFIX + spec.suffix;
  if (width === null || width === undefined) {
    customPanelWidths[side] = null;
    syncCustomPanelWidthRule();
    handle?.removeAttribute("aria-valuenow");
    if (persist) {
      try { localStorage.removeItem(prefName); } catch { /* Ignore storage errors. */ }
    }
    return null;
  }
  const other = side === "left" ? "right" : "left";
  const clamped = clampPanelWidth(side, width, shell.clientWidth || window.innerWidth, activePanelWidth(other), activeResizerCount());
  if (clamped === null) return null;
  customPanelWidths[side] = clamped;
  syncCustomPanelWidthRule();
  handle?.setAttribute("aria-valuenow", String(clamped));
  if (persist) {
    try { localStorage.setItem(prefName, String(clamped)); } catch { /* Ignore storage errors. */ }
  }
  return clamped;
}

function resetCustomPanelWidths({ persist = false } = {}) {
  applyCustomPanelWidth("left", null, { persist });
  applyCustomPanelWidth("right", null, { persist });
}

for (const side of ["left", "right"]) {
  const spec = PANEL_RESIZE_BOUNDS[side];
  let saved = null;
  try { saved = localStorage.getItem(LAYOUT_STORAGE_PREFIX + spec.suffix); } catch { saved = null; }
  if (saved !== null && saved !== "") {
    applyCustomPanelWidth(side, Number(saved), { persist: false });
  }
  const handle = panelHandles[side];
  if (!handle) continue;

  handle.addEventListener("pointerdown", event => {
    const shell = $("studio-shell");
    if (event.button !== 0 || !matchMedia("(min-width: 901px)").matches || shell.classList.contains(`${side}-collapsed`)) return;
    event.preventDefault();
    const startX = event.clientX;
    const startWidth = panelNodes[side].getBoundingClientRect().width;
    let moved = false;
    shell.classList.add("is-resizing");
    handle.classList.add("dragging");
    try { handle.setPointerCapture?.(event.pointerId); } catch { /* Fallback to window listeners. */ }

    function onMove(moveEvent) {
      const delta = side === "left" ? moveEvent.clientX - startX : startX - moveEvent.clientX;
      if (Math.abs(delta) > 1 && shell.classList.contains("wide-panels")) {
        panelToggleSetters["wide-panels"]?.(false, true);
      }
      moved = true;
      applyCustomPanelWidth(side, startWidth + delta, { persist: false });
    }

    function onFinish(endEvent) {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onFinish);
      window.removeEventListener("pointercancel", onFinish);
      shell.classList.remove("is-resizing");
      handle.classList.remove("dragging");
      try { handle.releasePointerCapture?.(endEvent.pointerId); } catch { /* Ignore capture release errors. */ }
      if (moved && customPanelWidths[side] !== null) {
        applyCustomPanelWidth(side, customPanelWidths[side], { persist: true });
        if (side === "right") refreshGraphAfterResize();
      }
    }

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onFinish);
    window.addEventListener("pointercancel", onFinish);
  });

  handle.addEventListener("dblclick", () => {
    applyCustomPanelWidth(side, null, { persist: true });
    if (side === "right") requestAnimationFrame(() => refreshGraphAfterResize());
  });

  handle.addEventListener("keydown", event => {
    const shell = $("studio-shell");
    if (!matchMedia("(min-width: 901px)").matches || shell.classList.contains(`${side}-collapsed`)) return;
    if (event.key === "Home" || event.key === "Enter") {
      event.preventDefault();
      applyCustomPanelWidth(side, null, { persist: true });
      if (side === "right") requestAnimationFrame(() => refreshGraphAfterResize());
      return;
    }
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    const step = event.shiftKey ? 48 : 16;
    const grow = (side === "left" && event.key === "ArrowRight") || (side === "right" && event.key === "ArrowLeft");
    if (shell.classList.contains("wide-panels")) panelToggleSetters["wide-panels"]?.(false, true);
    const current = panelNodes[side].getBoundingClientRect().width;
    applyCustomPanelWidth(side, current + (grow ? step : -step), { persist: true });
    if (side === "right") refreshGraphAfterResize();
  });
}

let resizeClampFrame = 0;
window.addEventListener("resize", () => {
  if (resizeClampFrame) return;
  resizeClampFrame = requestAnimationFrame(() => {
    resizeClampFrame = 0;
    if (!matchMedia("(min-width: 901px)").matches) return;
    if (customPanelWidths.left !== null) applyCustomPanelWidth("left", customPanelWidths.left, { persist: false });
    if (customPanelWidths.right !== null) applyCustomPanelWidth("right", customPanelWidths.right, { persist: false });
  });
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
$("email-refresh-folders-btn").addEventListener("click", () => void loadOutlookFolders());
$("email-folder-select").addEventListener("change", updateEmailControls);
$("email-query-form").addEventListener("submit", event => void loadOutlookMessages(event));
$("email-select-new-btn").addEventListener("click", () => {
  state.emailSelected = new Set(state.emailMessages.filter(m => !m.alreadyExported).map(m => m.dedupKey));
  renderEmailMessageList();
});
$("email-select-all-btn").addEventListener("click", () => {
  state.emailSelected = new Set(state.emailMessages.map(m => m.dedupKey));
  renderEmailMessageList();
});
$("email-clear-selection-btn").addEventListener("click", () => {
  state.emailSelected.clear();
  renderEmailMessageList();
});
$("email-export-btn").addEventListener("click", () => void exportSelectedEmails(false));
$("email-export-wiki-btn").addEventListener("click", () => void exportSelectedEmails(true));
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

function newConversation() {
  destroyMiniLooms();
  ++chatRequest;
  state.activeAbort?.abort();
  state.isStreaming = false;
  state.activeScanPaths.clear();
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
$("upload-folder-btn").addEventListener("click", () => $("raw-folder-upload").click());
for (const id of ["raw-file-upload", "raw-folder-upload"]) {
  $(id).addEventListener("change", ({ target }) => {
    const files = pickedFiles(target.files);
    target.value = "";
    if (files.length) void uploadCollectedFiles(() => files);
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
        void uploadCollectedFiles(failures => droppedFiles(transfer, failures));
      }
    } else if (type === "dragleave") {
      dragDepth = Math.max(0, dragDepth - 1);
      if (!dragDepth) dropzone.classList.remove("is-dragover");
    } else if (transfer.types.includes("Files")) {
      transfer.dropEffect = intakeBusy ? "none" : "copy";
      if (type === "dragenter") dragDepth++;
      dropzone.classList.toggle("is-dragover", !intakeBusy);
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
$("pick-import-folder-btn").addEventListener("click", pickImportFolder);
$("import-folder-form").addEventListener("submit", importLocalFolder);
$("import-folder-dialog").addEventListener("cancel", event => {
  if ($("import-folder-submit").disabled) event.preventDefault();
});
$("retrieval-badge").addEventListener("click", () => {
  renderDiagnostics();
  $("status-dialog").showModal();
  refreshDiagnostics();
});
$("refresh-status-btn").addEventListener("click", refreshDiagnostics);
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
$("chat-build-wiki-btn").addEventListener("click", () => promoteActiveConversation(true).catch(reportError));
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
$("doc-read-btn").addEventListener("click", () => setReaderMode("read"));
$("doc-raw-btn").addEventListener("click", () => setReaderMode("raw"));
$("doc-original-btn").addEventListener("click", () => setReaderMode("original"));
$("doc-excerpt-pdf").addEventListener("click", () => setReaderMode("original"));
$("doc-open-native-btn").addEventListener("click", () => {
  if (originalFile?.path) openNative(originalFile.path).catch(reportError);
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
window.addEventListener("pagehide", () => { disposeTruss?.(); disposeTruss = null; });
window.addEventListener("pageshow", syncTruss);
reducedMotion.addEventListener("change", syncTruss);
renderChatOpening();
bootstrap();
