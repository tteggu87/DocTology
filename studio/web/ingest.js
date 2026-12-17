/**
 * Ingest runner, run history list, draft review diff viewer, mini Loom cards, and SSE progress.
 */

const INGEST_STAGES = {
  preflight_and_plan: "원문 확인",
  plan_units: "단위 계획",
  draft_units: "초안 작성",
  reconcile_conflicts: "충돌 병합",
  review_gate: "검토 게이트",
  single_writer_apply: "위키 반영",
  run_loop_gates: "품질 게이트 검증",
  repair_node: "자율 수선",
  seal_and_certify: "검증 및 메타 동기화",
  apply_and_gate: "위키 반영·검증",
  refresh_retrieval: "검색 인덱스 갱신",
};

export function createIngestController({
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
  setPreviewSelection,
  getPromotingChat,
  runIngestProxy,
}) {
  function runSummary(run) {
    if (run.status === "certified") {
      const skipped = run.skipped_sources?.length || 0;
      const quarantine = run.quarantined_targets?.length || 0;
      const parts = [`위키 ${run.written_targets?.length || 0}개 검증`];
      if (skipped) parts.push(`원문 ${skipped}개 건너뜀`);
      if (quarantine) parts.push(`대상 ${quarantine}개 격리`);
      const usage = run.llm_usage;
      if (usage?.cachedTokens > 0) {
        const cached = usage.cachedTokens.toLocaleString("ko-KR");
        if (usage.promptTokens >= usage.cachedTokens) {
          const rate = Math.round(usage.cacheHitRate * 100);
          const prompt = usage.promptTokens.toLocaleString("ko-KR");
          parts.push(`캐시 히트 ${rate}% (${cached} / ${prompt} 토큰)`);
        } else {
          parts.push(`캐시 히트 ${cached} 토큰`);
        }
      }
      return parts.join(" · ");
    }
    if (run.status === "interrupted") return "위키 반영 전 검토 대기";
    if (run.status === "cancelled") return `중단됨 · 초안 ${run.completed_unit_ids?.length || 0}개 보관 · 위키 미반영`;
    if (run.status === "rejected") return "반영 거절";
    return run.gate_errors?.join(" · ") || run.status;
  }

  function showRunOnLoom(run) {
    setPreviewSelection(false);
    ingestLoom.hydrateRun(run);
    pipelineDeck.applyFinalState(run);
    $("loom-summary").textContent = runSummary(run);
  }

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

    const targetsWrap = $("ingest-targets");
    clearElement(targetsWrap);
    const diffByTarget = new Map((runState.diff_summary || []).map(d => [d.targetPath, d]));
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
    const reportPath = (runState.meta_updates || []).find(p => p.includes("ingest_reports/"));
    if (reportPath) {
      const reportChip = document.createElement("button");
      reportChip.type = "button";
      reportChip.className = "citation-chip report-chip";
      reportChip.textContent = "사후 감사 리포트";
      reportChip.addEventListener("click", () => openDocument(reportPath));
      targetsWrap.appendChild(reportChip);
    }

    const skippedWrap = $("ingest-skipped");
    if (skippedSources.length) {
      skippedWrap.classList.remove("hidden");
      skippedWrap.textContent = `증분 스킵 (${skippedSources.length}건): ${skippedSources.join(", ")}`;
    } else {
      skippedWrap.classList.add("hidden");
      skippedWrap.textContent = "";
    }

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
    const messages = [...$("chat-messages").querySelectorAll(".msg-user, .msg-assistant")];
    for (const card of chatLoomCards.get(conversationId) || []) {
      mountMiniCard(card, miniCardNextMessage(card, messages));
    }
  }

  function miniCardNextMessage(card, messages) {
    const anchor = card.anchorMessageId
      ? messages.findIndex(message => message.dataset.messageId === card.anchorMessageId) : -1;
    return messages[anchor === -1 ? card.position : anchor + 1] || null;
  }

  function createMiniCard(path, conversationId, position, anchorMessageId) {
    const box = element("article", null, "msg msg-loom");
    box.setAttribute("aria-label", "대화에서 위키 만들기");
    box.tabIndex = -1;
    const heading = element("header", null, "loom-heading");
    const status = element("span", "원문 저장 완료");
    status.setAttribute("role", "status");
    heading.append(element("h3", "대화에서 위키로"), status);
    const stage = element("div", null, "loom-host mini-loom-stage");
    const links = element("div", null, "loom-results");
    links.append(actionButton(path, () => openDocument(path), "citation-chip"));
    box.append(heading, stage, links);
    const card = { box, stage, status, links, path, position, anchorMessageId, loom: null, run: null, events: [] };
    if (!chatLoomCards.has(conversationId)) chatLoomCards.set(conversationId, []);
    chatLoomCards.get(conversationId).push(card);
    if (conversationId === state.activeConversationId) {
      const timeline = $("chat-messages");
      const messages = [...timeline.querySelectorAll(".msg-user, .msg-assistant")];
      mountMiniCard(card, miniCardNextMessage(card, messages));
      if (anchorMessageId) box.scrollIntoView({ block: "nearest" });
      else timeline.scrollTop = timeline.scrollHeight;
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
    setPreviewSelection(false);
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
        options = { ...options, parallelism: options.parallelism || Number($("ingest-parallelism-select")?.value || 3) };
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
          setProgress((INGEST_STAGES[event.node] || event.node) + (type === "node_end" ? " 완료" : " 진행 중…"));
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

  async function resumeIngest(decision) {
    if (!state.activeRun || getPromotingChat()) return;
    const runId = state.activeRun.run_id;
    const card = [...chatLoomCards.values()].flat().find(item => item.run?.run_id === runId);
    if (!decision && state.activeRun.status === "cancelled") return runIngestProxy({ runId }, card);
    return runIngestProxy({ runId, decision, feedback: $("review-feedback").value.trim() }, card);
  }

  return {
    renderRunList,
    renderIngestState,
    showRunOnLoom,
    destroyMiniLooms,
    restoreMiniCards,
    createMiniCard,
    stopIngest,
    runIngest,
    resumeIngest,
  };
}
