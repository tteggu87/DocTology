/**
 * Conversations list, empty-state truss animation, live chat trace, and SSE chat streaming.
 */

const NODE_LABELS = {
  classify_query: "분류",
  hybrid_retrieve: "검색",
  read_and_expand: "읽기",
  synthesize_answer: "작성",
  verify_citations: "검증",
};

export function createChatController({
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
  refreshConversations,
  switchTab,
  destroyMiniLooms,
  restoreMiniCards,
  chatLoomCards,
  nearChatBottom,
  reducedMotion,
}) {
  let deleteTarget;
  const deleting = new Set();
  let disposeTrussFn = null;
  let chatRequest = 0;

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

  function confirmDelete(conv) {
    if (deleting.has(conv.id)) return;
    deleteTarget = conv.id;
    $("delete-description").textContent = "대화 기록을 영구 삭제합니다. " + (conv.title || conv.id);
    $("delete-dialog").returnValue = "";
    $("delete-dialog").showModal();
  }

  async function deleteConversation(id = deleteTarget) {
    if (!id) return;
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
    chat.scrollTo({
      top: bottom ? chat.scrollHeight : 0,
      behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
    });
  }

  function disposeTruss() {
    disposeTrussFn?.();
    disposeTrussFn = null;
  }

  function syncTruss() {
    disposeTruss();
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
    disposeTrussFn = () => {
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

  function updateNodePill(nodeName, status) {
    const pill = [...$("node-pills").children].find(node => node.dataset.node === nodeName);
    if (!pill) return;
    pill.className = "node-pill " + status;
    pill.setAttribute("aria-label", pill.textContent + (status === "done" ? " 완료" : " 진행 중"));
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
    $("node-pills").replaceChildren(...Object.entries(NODE_LABELS).map(([key, text]) => {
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
          sourceScope: state.mode === "wiki" ? { ...state.sourceScope } : undefined,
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

  return {
    newConversation,
    renderConversationList,
    deleteConversation,
    updateChatJump,
    jumpChat,
    syncTruss,
    disposeTruss,
    renderChatOpening,
    loadConversation,
    sendChatMessage,
  };
}
