/**
 * Classic Outlook email browsing, selection, and SSE Markdown export controller.
 */

const EMAIL_EXPORT_CHUNK_SIZE = 500;
const EMAIL_LIST_RENDER_STEP = 200;
const EXPORT_PROGRESS_FIELDS = ["exported", "skipped", "failed", "imagesSaved"];
const BACKGROUND_VECTOR_NOTICE = "FTS 검색 준비 완료 · 벡터 색인 백그라운드 진행 중";

function formatEmailDate(iso) {
  if (!iso) return "시각 미상";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  const pad = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function formatRemainingSeconds(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return "";
  const rounded = Math.max(1, Math.round(seconds));
  if (rounded < 60) return `약 ${rounded}초 남음`;
  const min = Math.floor(rounded / 60);
  const sec = rounded % 60;
  return sec ? `약 ${min}분 ${sec}초 남음` : `약 ${min}분 남음`;
}

export function createOutlookController({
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
  refreshFiles,
  refreshRawBoard,
  switchTab,
  onSelectExportedForIngest,
}) {
  let visibleFolders = [];
  let visibleMessages = [];
  let loadedQuery = null;
  let seededFolders = false;
  let exportAbortController = null;
  let exportCancelRequest = null;
  let exportBatch = null;
  let bulkRequestAwaitingHeaders = false;
  const BULK_EXPORT_CONFIRM_THRESHOLD = 1000;

  function syncCustomDateVisibility() {
    const custom = $("email-days-select").value === "custom";
    $("email-custom-dates").hidden = !custom;
    return custom;
  }

  function readQueryOptions() {
    const days = $("email-days-select").value;
    const limit = $("email-limit-select").value;
    if (days === "custom") {
      const since = $("email-since-input").value.trim();
      const until = $("email-until-input").value.trim();
      if (since && until && since > until) {
        throw new Error("시작일은 종료일보다 늦을 수 없습니다.");
      }
      return {
        days: null,
        since: since || null,
        until: until || null,
        limit: limit === "all" ? null : Number(limit || 100),
        subfolders: $("email-subfolders-checkbox").checked,
      };
    }
    return {
      days: days === "all" ? null : Number(days),
      limit: limit === "all" ? null : Number(limit || 100),
      subfolders: $("email-subfolders-checkbox").checked,
    };
  }

  function renderOcrStatus() {
    const engine = state.health?.extraction?.ocr;
    const config = state.llmConfig || state.health?.llm;
    const vision = config?.ocrMode === "llm";
    const local = config?.ocrMode === "tesseract" || engine?.startsWith("local-") || engine === "unavailable";
    $("email-ocr-status").textContent = vision && config.ocrConfigured
      ? "멀티모달 LLM · " + config.ocrEffectiveModel
      : !vision && local ? "로컬 Tesseract" + (engine === "unavailable" ? " · 설치 확인 필요" : "")
      : "미설정 · API 설정에서 지정";
  }

  function updateEmailControls() {
    renderOcrStatus();
    const busy = state.emailBusy;
    const available = Boolean(state.emailStatus?.canExport);
    const hasFolders = state.emailFolders.length > 0;
    const hasMessages = state.emailMessages.length > 0;
    const selectedCount = state.emailSelected.size;
    const exportedCount = state.emailMessages.filter(m => m.alreadyExported).length;
    $("email-refresh-folders-btn").disabled = busy;
    for (const id of [
      "email-folder-search", "email-folder-sort", "email-folder-hide-empty-checkbox",
      "email-days-select", "email-limit-select", "email-subfolders-checkbox",
    ]) {
      $(id).disabled = busy || !hasFolders;
    }
    const isCustom = syncCustomDateVisibility();
    $("email-since-input").disabled = busy || !hasFolders || !isCustom;
    $("email-until-input").disabled = busy || !hasFolders || !isCustom;
    $("email-folder-list").inert = busy;
    $("email-message-list").inert = busy;
    $("email-folder-select-visible-btn").disabled = busy || !visibleFolders.some(
      folder => !state.emailSelectedFolders.has(folder.fullPath),
    );
    $("email-folder-clear-btn").disabled = busy || !hasFolders || !state.emailSelectedFolders.size;
    const selectedMailTotal = state.emailFolders.reduce(
      (sum, folder) => sum + (state.emailSelectedFolders.has(folder.fullPath) ? (Number(folder.itemCount) || 0) : 0),
      0,
    );
    $("email-folder-selected-count").textContent = state.emailSelectedFolders.size
      ? `${state.emailSelectedFolders.size}개 폴더 선택 · 총 ${selectedMailTotal}통`
      : "0개 폴더 선택";
    $("email-load-btn").disabled = busy || !available || !hasFolders || !state.emailSelectedFolders.size;
    $("email-message-filter").disabled = busy || !hasMessages;
    $("email-select-new-btn").disabled = busy || !visibleMessages.some(msg => !msg.alreadyExported);
    $("email-select-all-btn").disabled = busy || !visibleMessages.length;
    $("email-clear-selection-btn").disabled = busy || !selectedCount;
    $("email-save-images-checkbox").disabled = busy;
    $("email-ocr-checkbox").disabled = busy;
    $("email-save-attachments-checkbox").disabled = busy;
    $("email-export-btn").disabled = busy || !available || !selectedCount;
    $("email-export-wiki-btn").disabled = busy || !available || !selectedCount;
    const totalCount = state.emailMessages.length;
    const visibleSelected = visibleMessages.filter(msg => state.emailSelected.has(msg.dedupKey)).length;
    $("email-selected-count").textContent = [
      `${selectedCount}통 선택`,
      visibleMessages.length !== totalCount && `표시 ${visibleMessages.length}통 (선택 ${visibleSelected}통)`,
      exportedCount > 0 && `이미 저장됨 ${exportedCount}통`,
      totalCount > 0 && `전체 ${totalCount}통`,
    ].filter(Boolean).join(" · ");
  }

  function renderEmailFolderOptions() {
    const host = $("email-folder-list");
    const query = state.emailFolderQuery.trim().toLowerCase();
    const tree = state.emailFolderSort === "tree" && !query;
    visibleFolders = state.emailFolders.filter(folder =>
      (!state.emailFolderHideEmpty || folder.itemCount > 0) &&
      `${folder.name} ${folder.fullPath}`.toLowerCase().includes(query),
    );
    const selected = folder => Number(state.emailSelectedFolders.has(folder.fullPath));
    const byName = (a, b) => a.name.localeCompare(b.name, "ko");
    const sort = {
      count: (a, b) => b.itemCount - a.itemCount || byName(a, b),
      unread: (a, b) => b.unreadCount - a.unreadCount || byName(a, b),
      name: byName,
      selected: (a, b) => selected(b) - selected(a),
    }[state.emailFolderSort];
    if (sort) visibleFolders.sort(sort);
    clearElement(host);
    const fragment = document.createDocumentFragment();
    const checkboxes = new Map();
    if (!visibleFolders.length) {
      fragment.append(element("p", "표시할 Outlook 폴더가 없습니다.", "doc-meta"));
    }
    let previousStore;
    for (const folder of visibleFolders) {
      const store = folder.storeName || "Outlook";
      if (tree && previousStore !== store) {
        fragment.append(element("div", store, "email-folder-store"));
        previousStore = store;
      }
      const row = element("label", null, "email-folder-row");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.value = folder.fullPath;
      checkboxes.set(folder.fullPath, checkbox);
      checkbox.checked = Boolean(selected(folder));
      checkbox.addEventListener("change", () => {
        if (checkbox.checked) state.emailSelectedFolders.add(folder.fullPath);
        else state.emailSelectedFolders.delete(folder.fullPath);
        resetEmailMessageRenderLimit();
        if (state.emailFolderSort === "selected") {
          renderEmailFolderOptions().get(folder.fullPath)?.focus();
        } else {
          updateEmailControls();
        }
      });
      const description = element("span");
      description.append(element("span", folder.name, "email-folder-name"));
      if (tree) {
        row.dataset.depth = String(Math.min(4, Math.max(0, folder.depth ?? folder.fullPath.split("/").length - 1)));
      } else {
        description.append(element("span", folder.fullPath, "email-folder-path doc-meta"));
      }
      const counts = element("span", null, "email-folder-counts");
      if (folder.unreadCount > 0) {
        counts.append(element("span", `안 읽음 ${folder.unreadCount}`, "badge badge-warn"));
      }
      counts.append(element("span", `${folder.itemCount}통`));
      row.append(checkbox, description, counts);
      fragment.append(row);
    }
    host.append(fragment);
    updateEmailControls();
    return checkboxes;
  }

  function resetEmailMessageRenderLimit() {
    const expanded = state.emailVisibleRenderLimit > EMAIL_LIST_RENDER_STEP;
    state.emailVisibleRenderLimit = EMAIL_LIST_RENDER_STEP;
    if (expanded) renderEmailMessageList();
  }

  function renderEmailMessageList(focusIndex = -1) {
    const host = $("email-message-list");
    clearElement(host);
    $("email-dest-label").textContent = state.emailOutputRelDir
      ? `저장 위치 · ${state.emailOutputRelDir}/`
      : "저장 위치 · raw/outlook/";
    const query = state.emailMessageFilter.trim().toLowerCase();
    visibleMessages = state.emailMessages.filter(msg =>
      [msg.subject, msg.senderName, msg.senderEmail, msg.folderPath].some(value => value?.toLowerCase().includes(query)),
    );
    const durationMs = state.emailQueryTiming?.durationMs;
    $("email-query-timing").textContent = loadedQuery
      ? [`${state.emailMessages.length}통`, Number.isFinite(durationMs) && `${(durationMs / 1000).toFixed(2)}초`]
        .filter(Boolean).join(" · ")
      : "";
    if (!visibleMessages.length) {
      host.append(element("p", state.emailMessages.length ? "필터에 맞는 메일이 없습니다." : "조회된 메일이 없습니다.", "doc-meta"));
      updateEmailControls();
      return;
    }
    const frag = document.createDocumentFragment();
    const folders = loadedQuery?.folders || [];
    const showFolderBadges = folders.length > 1 || new Set(state.emailMessages.map(msg => msg.folderPath)).size > 1;
    const limit = state.emailVisibleRenderLimit ?? EMAIL_LIST_RENDER_STEP;
    const renderedMessages = visibleMessages.slice(0, limit);
    let nextFocus;
    for (const [index, msg] of renderedMessages.entries()) {
      const row = element("div", null, "email-row");
      const left = element("label", null, "email-row-left");
      const checkbox = element("input");
      checkbox.type = "checkbox";
      checkbox.value = msg.dedupKey;
      checkbox.checked = state.emailSelected.has(msg.dedupKey);
      if (index === focusIndex) nextFocus = checkbox;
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
        !msg.imageCount && !msg.attachmentCount && msg.hasAttachments && "첨부 있음",
      ].filter(Boolean).join(" · ");
      body.append(element("span", extras, "email-row-meta"));
      if (msg.folderPath && (showFolderBadges || msg.folderPath !== folders[0])) {
        body.append(element("span", msg.folderPath, "email-folder-badge"));
      }
      left.append(checkbox, body);

      const right = element("div", null, "email-row-right");
      right.append(element("span", msg.alreadyExported ? "저장됨" : "신규",
        msg.alreadyExported ? "badge badge-success" : "badge badge-warn"));
      const outputRelDir = msg.outputRelDir || state.emailOutputRelDir;
      if (msg.alreadyExported && msg.exportedFile && outputRelDir) {
        const relPath = `${outputRelDir}/${msg.exportedFile}`;
        right.append(actionButton("열기", () => openDocument(relPath), "btn-sm"));
      }
      row.append(left, right);
      frag.append(row);
    }
    if (visibleMessages.length > limit) {
      frag.append(actionButton(`더 보기 (남은 ${visibleMessages.length - limit}통)`, () => {
        state.emailVisibleRenderLimit = limit + EMAIL_LIST_RENDER_STEP;
        renderEmailMessageList(limit);
      }));
    }
    host.append(frag);
    nextFocus?.focus();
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
      const existing = new Set(state.emailFolders.map(folder => folder.fullPath));
      state.emailSelectedFolders = new Set([...state.emailSelectedFolders].filter(path => existing.has(path)));
      if (!seededFolders && state.emailFolders.length) {
        const initial = state.emailFolders.find(folder => /^(받은 편지함|inbox)$/i.test(folder.name))
          || state.emailFolders.find(folder => folder.itemCount > 0)
          || state.emailFolders[0];
        state.emailSelectedFolders.add(initial.fullPath);
        seededFolders = true;
      }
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
    const folders = [...state.emailSelectedFolders];
    if (!folders.length || state.emailBusy) return;
    state.emailBusy = true;
    $("email-load-btn").textContent = "불러오는 중…";
    updateEmailControls();
    try {
      const query = { folders, ...readQueryOptions() };
      const res = await apiPost("/api/v2/outlook/messages", query);
      if (!res.ok) throw new Error(res.body.error || `HTTP ${res.status}`);
      loadedQuery = { ...query, folders: res.body.folders || folders };
      state.emailMessages = res.body.messages || [];
      state.emailOutputRelDir = res.body.outputRelDir || "";
      state.emailOutputRelDirs = res.body.outputRelDirs || {};
      state.emailQueryTiming = res.body.timings || null;
      state.emailSelected = new Set(state.emailMessages.filter(m => !m.alreadyExported).map(m => m.dedupKey));
      state.emailVisibleRenderLimit = EMAIL_LIST_RENDER_STEP;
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
    const rawIndexFailed = result.rawIndexRefresh?.status === "error";
    const vectorIndexFailed = result.vectorRefresh?.status === "error";
    const indexWarning = rawIndexFailed || vectorIndexFailed;
    const cancelled = Boolean(result.cancelled);
    const vectorNotice = emailVectorNotice(result);
    badge.className = cancelled || result.interrupted || result.failed > 0 || indexWarning ? "badge badge-warn" : "badge badge-success";
    badge.textContent = cancelled
      ? "저장 취소됨"
      : result.interrupted ? "저장 중단됨"
      : result.failed > 0 ? "일부 실패"
      : indexWarning ? "저장 완료 · 검색 색인 경고"
      : "저장 완료";
    if (vectorNotice) badge.textContent += ` · ${vectorNotice}`;

    const meta = $("email-result-meta");
    clearElement(meta);
    const stats = [
      ["새로 저장", `${result.exported || 0}통`],
      ["이미 저장됨(스킵)", `${result.skipped || 0}통`],
      ["저장 이미지", `${result.imagesSaved || 0}장`],
      ...(result.attachmentsSaved > 0 ? [["저장 첨부문서", `${result.attachmentsSaved}건`]] : []),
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
    if (errs.length || result.indexError || indexWarning) {
      errList.classList.remove("hidden");
      for (const item of errs) {
        errList.append(element("li", `${item.subject || item.entryId || item.folder || "메일"} · ${item.error}`));
      }
      if (result.indexError) errList.append(element("li", `인덱스 저장 실패 · ${result.indexError}`));
      if (rawIndexFailed) errList.append(element("li", "원문 검색 색인을 갱신하지 못했습니다."));
      if (vectorIndexFailed) errList.append(element("li", "벡터 검색 색인을 갱신하지 못했습니다."));
    } else {
      errList.classList.add("hidden");
    }
  }

  function emailVectorNotice(result) {
    if (result.vectorRefresh?.status !== "queued") return "";
    return result.rawIndexRefresh?.status === "error"
      ? "벡터 색인 백그라운드 진행 중"
      : BACKGROUND_VECTOR_NOTICE;
  }

  function showEmailExportProgress({
    processed = 0, total = 0, exported = 0, skipped = 0, failed = 0, imagesSaved = 0,
    subject = "", phaseText = "", startedAt = 0,
  } = {}) {
    const wrap = $("email-export-progress-wrap");
    const bar = $("email-export-progress-bar");
    const label = $("email-export-progress-label");
    const eta = $("email-export-progress-eta");
    const current = $("email-export-progress-current");
    const counts = `저장 ${exported} · 스킵 ${skipped} · 실패 ${failed} · 이미지 ${imagesSaved}장`;
    wrap.hidden = false;
    if (total > 0) {
      bar.max = total;
      bar.value = Math.min(total, processed);
      const pct = Math.min(100, Math.round((processed * 100) / total));
      label.textContent = phaseText || `${processed} / ${total}통 처리 (${pct}% · ${counts})`;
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
      label.textContent = phaseText || `${processed}통 처리 중 (${counts})`;
      eta.textContent = "";
    }
    current.textContent = subject ? `현재 메일 · ${subject}` : "";
  }

  async function runEmailExportRequest(payload, onProgress, signal) {
    const batch = exportBatch;
    bulkRequestAwaitingHeaders = Boolean(batch);
    const response = await fetch("/api/v2/outlook/export/stream", {
      method: "POST",
      headers: {
        Accept: "text/event-stream",
        "Content-Type": "application/json",
        "X-Studio-Token": state.token,
      },
      body: JSON.stringify({ ...payload, expectedRoot: batch ? batch.root : state.workspaceRoot }),
      ...(signal ? { signal } : {}),
    }).finally(() => {
      bulkRequestAwaitingHeaders = false;
    });
    if (response.status === 404 || response.status === 405) {
      await response.text();
      if (exportCancelRequest) throw new DOMException("이메일 저장이 취소되었습니다.", "AbortError");
      const fallback = batch
        ? await apiPost("/api/v2/outlook/export", { ...payload, expectedRoot: batch.root }, false)
        : await apiPost("/api/v2/outlook/export", payload);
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

  function cancelEmailExport() {
    if (!state.emailBusy || exportCancelRequest) return;
    const cancelBtn = $("email-export-cancel-btn");
    cancelBtn.disabled = true;
    cancelBtn.textContent = "취소 중…";
    const controller = exportAbortController;
    exportCancelRequest = requestEmailExportCancel()
      .then(result => {
        // The export request might still be waiting to register on the server.
        if (!result?.cancelling && bulkRequestAwaitingHeaders) controller?.abort();
        return result;
      })
      .catch(() => {
        controller?.abort();
        return null;
      });
  }

  async function requestEmailExportCancel(finalizeOnly = false) {
    const scope = finalizeOnly ? { finalizeOnly: true } : {};
    const res = exportBatch
      ? await apiPost("/api/v2/outlook/export/cancel", { ...scope, batchId: exportBatch.id, expectedRoot: exportBatch.root }, false)
      : await apiPost("/api/v2/outlook/export/cancel", scope);
    if (!res?.ok) throw new Error(res?.body?.error || "이메일 저장 취소에 실패했습니다.");
    return res.body;
  }

  async function runSelectedEmailExports(payload, startedAt) {
    const { items, dedupKeys } = payload;
    const bulk = items.length > EMAIL_EXPORT_CHUNK_SIZE;
    const root = state.workspaceRoot;
    if (bulk) {
      const id = Array.from(globalThis.crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
      exportBatch = { id, root };
    }
    const combined = {
      scanned: 0,
      ...Object.fromEntries(EXPORT_PROGRESS_FIELDS.map(field => [field, 0])),
      exportedByKey: {}, exportedPaths: [], errors: [], indexError: "",
    };
    const retainRefreshStatus = outcome => {
      if (outcome?.rawIndexRefresh) combined.rawIndexRefresh = outcome.rawIndexRefresh;
      if (outcome?.vectorRefresh) combined.vectorRefresh = outcome.vectorRefresh;
    };
    const settleInterruptedRefresh = async () => {
      if (state.workspaceRoot !== root) return;
      try {
        retainRefreshStatus((await exportCancelRequest) ?? (await requestEmailExportCancel(true)));
      } catch {
        combined.rawIndexRefresh = { status: "error" };
      }
    };
    showEmailExportProgress({ total: dedupKeys.length, startedAt });
    for (let offset = 0; offset < (bulk ? items.length : 1); offset += EMAIL_EXPORT_CHUNK_SIZE) {
      const chunk = items.slice(offset, offset + EMAIL_EXPORT_CHUNK_SIZE);
      const request = bulk ? {
        ...payload,
        items: chunk,
        dedupKeys: chunk.map(item => item.dedupKey),
        skipRefresh: offset + chunk.length < items.length,
        batchId: exportBatch.id,
      } : payload;
      const progress = { total: bulk ? items.length : dedupKeys.length, processed: combined.scanned };
      for (const field of EXPORT_PROGRESS_FIELDS) progress[field] = combined[field];
      let result;
      try {
        if (state.workspaceRoot !== root) throw new Error("작업 공간이 변경되었습니다.");
        result = await runEmailExportRequest(request, (type, evt) => {
          if (!bulk && evt.total != null) progress.total = evt.total;
          if (type === "progress") {
            if (evt.processed != null) progress.processed = combined.scanned + evt.processed;
            for (const field of EXPORT_PROGRESS_FIELDS) {
              if (evt[field] != null) progress[field] = combined[field] + evt[field];
            }
            progress.subject = evt.subject || "";
          }
          showEmailExportProgress({
            ...progress, startedAt,
            ...(type === "phase" ? { phaseText: evt.message || "마무리 중…", subject: "" } : {}),
          });
        }, exportAbortController?.signal);
      } catch (err) {
        if (!bulk) throw err;
        combined.cancelled = Boolean(exportCancelRequest || err?.name === "AbortError");
        combined.interrupted = !combined.cancelled;
        if (combined.interrupted) combined.errors.push({ error: err.message });
        await settleInterruptedRefresh();
        return combined;
      }
      if (!bulk) {
        await exportCancelRequest;
        return result;
      }
      combined.scanned += result.scanned ?? (progress.processed - combined.scanned);
      for (const field of EXPORT_PROGRESS_FIELDS) combined[field] += result[field] ?? 0;
      Object.assign(combined.exportedByKey, result.exportedByKey);
      combined.exportedPaths.push(...(result.exportedPaths || []));
      combined.errors.push(...(result.errors || []));
      if (result.indexError) combined.indexError = [combined.indexError, result.indexError].filter(Boolean).join("\n");
      retainRefreshStatus(result);
      if (result.cancelled || (request.skipRefresh && exportCancelRequest)) {
        combined.cancelled = true;
        if (exportCancelRequest) await settleInterruptedRefresh();
        break;
      }
      if (exportCancelRequest) await exportCancelRequest;
    }
    return combined;
  }

  async function exportSelectedEmails(openInWikiTab = false) {
    if (!loadedQuery || !state.emailSelected.size || state.emailBusy) return;
    if (
      state.emailSelected.size > BULK_EXPORT_CONFIRM_THRESHOLD
      && typeof globalThis.confirm === "function"
      && !globalThis.confirm(
        `선택한 메일이 ${state.emailSelected.size.toLocaleString()}통입니다. 시간이 오래 걸릴 수 있으며, 진행 중 언제든 '저장 취소'를 누를 수 있습니다. 계속할까요?`,
      )
    ) {
      return;
    }
    state.emailBusy = true;
    exportCancelRequest = null;
    exportAbortController = typeof AbortController === "function" ? new AbortController() : null;
    const activeBtn = openInWikiTab ? $("email-export-wiki-btn") : $("email-export-btn");
    const cancelBtn = $("email-export-cancel-btn");
    const originalLabel = activeBtn.textContent;
    activeBtn.textContent = "저장 중…";
    cancelBtn.hidden = false;
    cancelBtn.disabled = false;
    cancelBtn.textContent = "저장 취소";
    updateEmailControls();
    const dedupKeys = [...state.emailSelected];
    try {
      const saveImages = $("email-save-images-checkbox").checked;
      const enableOcr = $("email-ocr-checkbox").checked;
      const saveAttachments = Boolean($("email-save-attachments-checkbox").checked);
      const items = state.emailMessages
        .filter(msg => state.emailSelected.has(msg.dedupKey))
        .map(({ entryId, storeId, folderPath, dedupKey }) => ({ entryId, storeId, folderPath, dedupKey }));
      const exportPayload = {
        ...loadedQuery,
        saveImages,
        enableOcr,
        ...(saveAttachments ? { saveAttachments: true } : {}),
        dedupKeys,
        items,
      };
      const result = await runSelectedEmailExports(exportPayload, Date.now());
      cancelBtn.disabled = true;
      renderEmailExportResult(result);
      const exportedPaths = result.exportedPaths || [];
      const exportedByKey = result.exportedByKey || {};
      const exportedSet = new Set(exportedPaths);
      for (const msg of state.emailMessages) {
        const savedRel = exportedByKey[msg.dedupKey];
        if (savedRel) {
          msg.alreadyExported = true;
          const lastSlash = savedRel.lastIndexOf("/");
          if (lastSlash > 0) {
            msg.outputRelDir = savedRel.slice(0, lastSlash);
            msg.exportedFile = savedRel.slice(lastSlash + 1);
          } else {
            msg.exportedFile = savedRel;
          }
        }
      }
      if (result.cancelled || result.interrupted) {
        for (const key of Object.keys(exportedByKey)) state.emailSelected.delete(key);
      } else {
        state.emailSelected.clear();
      }
      renderEmailMessageList();
      await Promise.allSettled([refreshFiles(), refreshRawBoard()]);
      const vectorNotice = emailVectorNotice(result);
      if (result.cancelled || result.interrupted) {
        const outcome = result.cancelled ? "저장이 취소되었습니다" : "이메일 저장이 중단되었습니다";
        const status = vectorNotice ? ` · ${vectorNotice}` : "";
        showToast(`${outcome} · ${result.exported || 0}통 저장 완료${status}`, result.interrupted ? "error" : undefined);
      } else if (result.vectorRefresh?.status === "error" || result.rawIndexRefresh?.status === "error") {
        showToast(`이메일 ${result.exported || 0}통 저장 완료 · 검색 색인 갱신 실패`, "error");
      } else if (vectorNotice) {
        showToast(`이메일 ${result.exported || 0}통 저장 완료 · ${vectorNotice}`);
      } else {
        showToast(`이메일 ${result.exported || 0}통 저장 완료 (이미지 ${result.imagesSaved || 0}장)`);
      }
      if (!result.cancelled && !result.interrupted && openInWikiTab && exportedSet.size && !$("tab-ingest").disabled) {
        onSelectExportedForIngest(exportedSet);
        switchTab("ingest");
      }
    } catch (err) {
      if (err?.name === "AbortError" || exportCancelRequest) {
        await exportCancelRequest;
        await Promise.allSettled([refreshFiles(), refreshRawBoard()]);
        showToast("이메일 저장이 취소되었습니다.");
      } else {
        showToast("이메일 저장 실패 · " + err.message, "error");
      }
    } finally {
      state.emailBusy = false;
      exportCancelRequest = null;
      exportAbortController = null;
      exportBatch = null;
      activeBtn.textContent = originalLabel;
      cancelBtn.hidden = true;
      cancelBtn.disabled = true;
      cancelBtn.textContent = "저장 취소";
      $("email-export-progress-wrap").hidden = true;
      updateEmailControls();
    }
  }

  function bindEvents() {
    $("email-refresh-folders-btn").addEventListener("click", () => void loadOutlookFolders());
    for (const [id, event, field, property] of [
      ["email-folder-search", "input", "emailFolderQuery", "value"],
      ["email-folder-sort", "change", "emailFolderSort", "value"],
      ["email-folder-hide-empty-checkbox", "change", "emailFolderHideEmpty", "checked"],
    ]) {
      $(id).addEventListener(event, () => {
        state[field] = $(id)[property];
        renderEmailFolderOptions();
      });
    }
    $("email-folder-select-visible-btn").addEventListener("click", () => {
      for (const folder of visibleFolders) state.emailSelectedFolders.add(folder.fullPath);
      resetEmailMessageRenderLimit();
      renderEmailFolderOptions();
    });
    $("email-folder-clear-btn").addEventListener("click", () => {
      state.emailSelectedFolders.clear();
      resetEmailMessageRenderLimit();
      renderEmailFolderOptions();
    });
    $("email-days-select").addEventListener("change", () => updateEmailControls());
    $("email-query-form").addEventListener("submit", event => void loadOutlookMessages(event));
    $("email-message-filter").addEventListener("input", () => {
      state.emailMessageFilter = $("email-message-filter").value;
      state.emailVisibleRenderLimit = EMAIL_LIST_RENDER_STEP;
      renderEmailMessageList();
    });
    $("email-select-new-btn").addEventListener("click", () => {
      for (const msg of visibleMessages) {
        if (msg.alreadyExported) state.emailSelected.delete(msg.dedupKey);
        else state.emailSelected.add(msg.dedupKey);
      }
      renderEmailMessageList();
    });
    $("email-select-all-btn").addEventListener("click", () => {
      for (const msg of visibleMessages) state.emailSelected.add(msg.dedupKey);
      renderEmailMessageList();
    });
    $("email-clear-selection-btn").addEventListener("click", () => {
      state.emailSelected.clear();
      renderEmailMessageList();
    });
    $("email-export-btn").addEventListener("click", () => void exportSelectedEmails(false));
    $("email-export-wiki-btn").addEventListener("click", () => void exportSelectedEmails(true));
    $("email-export-cancel-btn").addEventListener("click", () => void cancelEmailExport());
  }

  return {
    loadOutlookFolders,
    renderOcrStatus,
    bindEvents,
  };
}
