/**
 * Classic Outlook email browsing, selection, and SSE Markdown export controller.
 */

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
    const totalCount = state.emailMessages.length;
    $("email-selected-count").textContent = !totalCount
      ? "0통 선택"
      : exportedCount
      ? `${selectedCount}통 선택 · 이미 저장됨 ${exportedCount}통 · 전체 ${totalCount}통`
      : `${selectedCount}통 선택 · 전체 ${totalCount}통`;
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
    const frag = document.createDocumentFragment();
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
      frag.append(row);
    }
    host.append(frag);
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
      const rawLimit = $("email-limit-select").value;
      const limit = rawLimit === "all" ? null : Number(rawLimit || 100);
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
    const rawIndexFailed = result.rawIndexRefresh?.status === "error";
    const vectorIndexFailed = result.vectorRefresh?.status === "error";
    const indexWarning = rawIndexFailed || vectorIndexFailed;
    badge.className = result.failed > 0 || indexWarning ? "badge badge-warn" : "badge badge-success";
    badge.textContent = result.failed > 0 ? "일부 실패" : indexWarning ? "저장 완료 · 검색 색인 경고" : "저장 완료";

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
      const rawLimit = $("email-limit-select").value;
      const limit = rawLimit === "all" ? null : Number(rawLimit || 100);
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
      if (result.vectorRefresh?.status === "error" || result.rawIndexRefresh?.status === "error") {
        showToast(`이메일 ${result.exported || 0}통 저장 완료 · 검색 색인 갱신 실패`, "error");
      } else {
        showToast(`이메일 ${result.exported || 0}통 저장 완료 (이미지 ${result.imagesSaved || 0}장)`);
      }
      if (openInWikiTab && exportedSet.size && !$("tab-ingest").disabled) {
        onSelectExportedForIngest(exportedSet);
        switchTab("ingest");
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

  function bindEvents() {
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
  }

  return {
    loadOutlookFolders,
    renderOcrStatus,
    bindEvents,
  };
}
