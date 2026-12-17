/**
 * Raw file intake (upload, folder drag-and-drop, local folder snapshot import) and chat promotion.
 */

export function encodeBase64(buffer) {
  const bytes = new Uint8Array(buffer);
  const parts = [];
  // Multiples of three keep padding in the final piece and bound the argument list.
  const step = 24 * 1024;
  for (let i = 0; i < bytes.length; i += step) {
    parts.push(btoa(String.fromCharCode(...bytes.subarray(i, i + step))));
  }
  return parts.join("");
}

export function createIntakeController({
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
  onPreviewSelection,
  getPromotingChat,
  setPromotingChat,
  updatePromoteButtonVisibility,
  updateSelection,
  switchTab,
  createMiniCard,
  buildFromChatSource,
}) {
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
        onPreviewSelection();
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

  async function promoteActiveConversation(buildWiki = false, { messageIds, title, onSaved } = {}) {
    const id = state.activeConversationId;
    if (!id || state.mode !== "wiki" || getPromotingChat() || state.ingestGraph || state.activeAbort) return;
    const root = state.workspaceRoot;
    const messages = [...$("chat-messages").querySelectorAll(".msg-user, .msg-assistant")];
    const selected = new Set(messageIds);
    const lastSelected = messages.findLastIndex(message => selected.has(message.dataset.messageId));
    const position = lastSelected === -1 ? messages.length : lastSelected + 1;
    const payload = messageIds ? { messageIds, title } : {};
    setPromotingChat(true);
    updatePromoteButtonVisibility();
    updateSelection(false);
    try {
      const res = await apiPost(`/api/v2/conversations/${encodeURIComponent(id)}/promote`, payload);
      const path = res.body.path;
      if (!res.ok || !path) throw new Error(res.body.error || `원문 저장 실패 (${res.status})`);
      if (state.workspaceRoot !== root || state.mode !== "wiki") return;
      if (id === state.activeConversationId) switchTab("chat");
      const card = createMiniCard(path, id, position, messages[lastSelected]?.dataset.messageId);
      onSaved?.(card);
      if (buildWiki) {
        await buildFromChatSource(path, card);
      } else {
        const build = actionButton("저장한 원문으로 위키 만들기", () => {
          if (state.workspaceRoot !== root || state.mode !== "wiki") return;
          if (getPromotingChat() || state.ingestGraph) {
            showToast("진행 중인 작업이 끝난 뒤 실행하세요.");
            return;
          }
          build.remove();
          buildFromChatSource(path, card).catch(reportError);
        });
        card.links.append(build);
        showToast("원문 저장 완료 · " + path);
        await Promise.all([refreshFiles(), refreshRawBoard(), refreshCoverageAfterWrite()]);
      }
    } finally {
      setPromotingChat(false);
      updatePromoteButtonVisibility();
      updateSelection(false);
    }
  }

  return {
    isBusy: () => intakeBusy,
    setIntakeBusy,
    pickedFiles,
    droppedFiles,
    uploadCollectedFiles,
    pickImportFolder,
    importLocalFolder,
    promoteActiveConversation,
  };
}
