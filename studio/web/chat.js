/**
 * Conversations list, empty-state truss animation, live chat trace, and SSE chat streaming.
 */

const CHAT_GRAPH_NODES = [
  { key: "classify_query", label: "질의 분류", short: "분류" },
  { key: "hybrid_retrieve", label: "하이브리드 검색", short: "검색" },
  { key: "read_and_expand", label: "본문 읽기", short: "읽기" },
  { key: "plan_followup", label: "재검색 계획", optional: true },
  { key: "execute_tools", label: "도구 실행", optional: true },
  { key: "clarify_scope", label: "범위 확인", optional: true },
  { key: "map_reduce", label: "병렬 집계", optional: true },
  { key: "synthesize_answer", label: "답변 생성", short: "생성" },
  { key: "verify_citations", label: "인용 검증", short: "검증" },
];

const INTENT_LABELS = {
  lookup: "조회",
  overview: "개요",
  source_check: "출처 확인",
};

const CHANNEL_ORDER = ["inventory", "onnx", "fts", "scan", "fusion", "ppr"];

const CHANNEL_LABELS = {
  inventory: "목록 수집",
  onnx: "ONNX 벡터",
  fts: "SQLite FTS",
  scan: "본문 스캔",
  fusion: "융합·그래프",
  ppr: "이분 그래프 PPR",
};

const CHAT_TOOL_LABELS = new Map([
  ["filter_meta", "메타 필터"],
  ["grep_literal", "정밀 검색"],
  ["peek_outline", "목차 스캔"],
  ["read_lines", "구간 열람"],
  ["traverse_links", "링크 추적"],
]);

const SOURCE_TAG_LABELS = {
  onnx_semantic: "벡터",
  vault_wiki_fts: "FTS",
  vault_raw_fts: "FTS",
  sqlite_literal: "FTS",
  sqlite_metadata: "FTS",
  lexical_scan: "스캔",
  graph_bridge: "브리지",
  wikilink: "위키링크",
  prior_citation: "이전 인용",
  overview: "개요",
};

function formatDurationMs(ms) {
  if (!Number.isFinite(ms) || ms < 0) return "";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const mins = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return `${mins}m ${rem}s`;
}

function formatCharsShort(chars) {
  if (!Number.isFinite(chars) || chars <= 0) return "";
  if (chars >= 1000) return `${(chars / 1000).toFixed(1)}k자`;
  return `${chars.toLocaleString("ko-KR")}자`;
}

function channelResultText(key, entry) {
  if (!entry || typeof entry !== "object") return "";
  if (key === "inventory") {
    const docs = entry.docs ?? 0;
    const total = entry.total;
    if (Number.isFinite(total) && total !== docs) return `${docs}/${total}건`;
    return `${docs}건`;
  }
  if (key === "onnx") {
    if (entry.active === false) return "비활성";
    return `${entry.hits ?? 0}건`;
  }
  if (key === "fts" || key === "ppr") return `${entry.hits ?? 0}건`;
  if (key === "scan") {
    const scanned = entry.scanned ?? 0;
    const hits = entry.hits ?? 0;
    return `${scanned}건 스캔 · ${hits}매칭${entry.limited ? " (상한)" : ""}`;
  }
  if (key === "fusion") {
    return `${entry.hits ?? 0}건${entry.pprBridge ? " +PPR" : ""}`;
  }
  return "";
}

function buildChannelChips(channels, element) {
  const entries = CHANNEL_ORDER
    .filter(key => Boolean(channels && channels[key] && typeof channels[key] === "object"))
    .map(key => [key, channels[key]]);
  if (!entries.length) return null;

  const totalMs = entries.reduce((sum, [, entry]) => sum + (Number.isFinite(entry.durationMs) ? entry.durationMs : 0), 0);
  let slowestKey = "";
  let slowestMs = -1;
  for (const [key, entry] of entries) {
    const ms = Number.isFinite(entry.durationMs) ? entry.durationMs : -1;
    if (ms > slowestMs) {
      slowestMs = ms;
      slowestKey = key;
    }
  }

  const wrap = element("div", null, "chat-dag-channels");
  wrap.append(element("div", "검색 채널별 결과 · 소요 시간", "chat-dag-section-label"));
  const grid = element("div", null, "chat-dag-channel-grid");
  for (const [key, entry] of entries) {
    const chip = element("div", null, "chat-dag-channel-chip");
    chip.dataset.channel = key;
    if (key === "onnx" && entry.active === false) {
      chip.dataset.inactive = "true";
    }
    const ms = entry.durationMs;
    const isSlow = Number.isFinite(ms) && (
      ms >= 250 || (totalMs >= 80 && key === slowestKey && ms >= totalMs * 0.5)
    );
    if (isSlow) chip.dataset.slow = "true";
    chip.append(
      element("span", CHANNEL_LABELS[key] || key, "chat-dag-channel-name"),
      element("span", channelResultText(key, entry), "chat-dag-channel-hits"),
      element("span", Number.isFinite(ms) ? formatDurationMs(ms) : "-", "chat-dag-channel-time"),
    );
    grid.append(chip);
  }
  wrap.append(grid);
  return wrap;
}

function summarizeSourceTags(sources) {
  if (!Array.isArray(sources) || !sources.length) return "";
  const tags = [];
  for (const raw of sources) {
    const label = SOURCE_TAG_LABELS[raw] || raw;
    if (label && !tags.includes(label)) tags.push(label);
  }
  return tags.slice(0, 2).join("·");
}

export function recentTopicTurns(turns, anchorIndex = turns.length - 1) {
  if (!turns[anchorIndex]) return [];
  let start = anchorIndex;
  while (start > 0) {
    const next = turns[start];
    const nextPaths = new Set(next.readPaths || []);
    if (next.retrievalUsage?.followupCarryover !== true &&
        !(turns[start - 1].readPaths || []).some(path => nextPaths.has(path))) break;
    start--;
  }
  return turns.slice(start, anchorIndex + 1);
}

function questionTitle(content) {
  const firstLine = content.split(/\r\n?|\n/).map(line => line.trim()).find(Boolean) || "";
  return Array.from(firstLine).slice(0, 120).join("");
}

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
  promoteActiveConversation,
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
  let disposeActiveTraceFn = null;
  let chatRequest = 0;
  const messageDetails = new WeakMap();
  let turnSelection = null;
  let canPromote = false;
  let promoteBusy = false;

  function chatMessageBoxes() {
    return [...$("chat-messages").querySelectorAll(".msg-user, .msg-assistant")];
  }

  function completedTurns() {
    const messages = chatMessageBoxes();
    const turns = [];
    for (let i = 1; i < messages.length; i++) {
      const user = messages[i - 1];
      const assistant = messages[i];
      if (!user.classList.contains("msg-user") || !assistant.classList.contains("msg-assistant") ||
          !user.dataset.messageId || !assistant.dataset.messageId) continue;
      const { readPaths, retrievalUsage } = messageDetails.get(assistant);
      turns.push({ user, assistant, readPaths, retrievalUsage, question: messageDetails.get(user).content });
    }
    return turns;
  }

  function syncPromotionControls(allowed, busy) {
    canPromote = allowed;
    promoteBusy = busy;
    if (!canPromote) cancelTurnSelection();
    syncAnswerWikiButtons();
    if (turnSelection) renderTurnSelection();
  }

  function syncAnswerWikiButtons() {
    for (const answer of $("chat-messages").querySelectorAll(".msg-assistant")) {
      const button = answer.querySelector(".answer-wiki-btn");
      button.hidden = !canPromote || !answer.dataset.messageId;
      button.disabled = promoteBusy || Boolean(turnSelection);
    }
  }

  function renderTurnSelection() {
    const selected = turnSelection.turns.filter(turn => turn.checkbox.checked);
    if (!turnSelection.titleEdited) {
      $("chat-promote-title").value = selected.length ? questionTitle(selected[0].question) : "";
    }
    $("chat-promote-count").textContent = `${selected.length}턴 선택됨`;
    for (const turn of turnSelection.turns) turn.checkbox.disabled = promoteBusy;
    for (const id of ["chat-promote-select-all", "chat-promote-recent", "chat-promote-title", "chat-promote-cancel"]) {
      $(id).disabled = promoteBusy;
    }
    for (const id of ["chat-promote-build", "chat-promote-save"]) $(id).disabled = promoteBusy || !selected.length;
  }

  function setTurnSelection(preset) {
    if (!turnSelection || promoteBusy) return;
    const { turns } = turnSelection;
    const focused = turns.findIndex(turn => turn.assistant.classList.contains("msg-focused"));
    const selected = new Set(preset === "all" ? turns : recentTopicTurns(turns, focused < 0 ? undefined : focused));
    for (const turn of turns) turn.checkbox.checked = selected.has(turn);
    renderTurnSelection();
  }

  function cancelTurnSelection(restoreFocus = false) {
    if (!turnSelection) return;
    const { turns, trigger } = turnSelection;
    turnSelection = null;
    for (const turn of turns) turn.choice.remove();
    $("chat-messages").classList.remove("is-selecting-turns");
    $("chat-promote-bar").hidden = true;
    $("chat-promote-title").value = "";
    for (const id of ["chat-build-wiki-btn", "promote-chat-btn"]) $(id).setAttribute("aria-expanded", "false");
    syncAnswerWikiButtons();
    if (restoreFocus) trigger?.focus({ preventScroll: true });
  }

  async function requestConversationPromotion(buildWiki = false, trigger = null) {
    if (!canPromote || promoteBusy) return;
    const turns = completedTurns();
    if (turns.length < 2) return promoteActiveConversation(buildWiki);
    if (!turnSelection) {
      turnSelection = { turns, titleEdited: false, trigger };
      for (const [index, turn] of turns.entries()) {
        const question = questionTitle(turn.question);
        turn.choice = element("label", null, "chat-turn-choice");
        turn.checkbox = element("input", null, "chat-turn-checkbox");
        turn.checkbox.type = "checkbox";
        turn.checkbox.setAttribute("aria-label", `${index + 1}번째 턴 선택${question ? " · " + question : ""}`);
        turn.checkbox.addEventListener("change", renderTurnSelection);
        turn.choice.append(turn.checkbox, element("span", "선택"));
        turn.user.querySelector(".msg-role").append(turn.choice);
      }
      $("chat-messages").classList.add("is-selecting-turns");
      $("chat-promote-bar").hidden = false;
      for (const id of ["chat-build-wiki-btn", "promote-chat-btn"]) $(id).setAttribute("aria-expanded", "true");
      setTurnSelection("recent");
      syncAnswerWikiButtons();
    }
    turnSelection.trigger = trigger;
    switchTab("chat");
    const action = $(buildWiki ? "chat-promote-build" : "chat-promote-save");
    (action.disabled ? $("chat-promote-title") : action).focus();
  }

  async function submitTurnSelection(buildWiki) {
    if (!turnSelection || !canPromote || promoteBusy) return;
    const selection = turnSelection;
    const messageIds = selection.turns.filter(turn => turn.checkbox.checked)
      .flatMap(turn => [turn.user.dataset.messageId, turn.assistant.dataset.messageId]);
    if (!messageIds.length) return;
    await promoteActiveConversation(buildWiki, {
      messageIds,
      title: $("chat-promote-title").value.trim(),
      onSaved: card => {
        if (selection !== turnSelection) return;
        cancelTurnSelection();
        card.box.focus({ preventScroll: true });
      },
    });
  }

  function markSelectionTitleEdited() {
    if (turnSelection) turnSelection.titleEdited = true;
  }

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

  function buildCompletedHeadline({ totalMs, nodeMs, ttftMs, readCount, verifiedCount }) {
    const parts = [];
    parts.push(Number.isFinite(totalMs) ? `완료 ${formatDurationMs(totalMs)}` : "검색 완료");
    if (Number.isFinite(nodeMs?.hybrid_retrieve)) {
      parts.push(`검색 ${formatDurationMs(nodeMs.hybrid_retrieve)}`);
    }
    if (Number.isFinite(readCount)) {
      const readDur = Number.isFinite(nodeMs?.read_and_expand) ? `(${formatDurationMs(nodeMs.read_and_expand)})` : "";
      parts.push(`읽기 ${readCount}건${readDur}`);
    }
    if (Number.isFinite(nodeMs?.synthesize_answer)) {
      const ttft = Number.isFinite(ttftMs) ? `(첫 토큰 ${formatDurationMs(ttftMs)})` : "";
      parts.push(`생성 ${formatDurationMs(nodeMs.synthesize_answer)}${ttft}`);
    }
    if (Number.isFinite(verifiedCount)) {
      parts.push(`인용 ${verifiedCount}건`);
    }
    return parts.join(" · ");
  }

  function agenticStrips(host) {
    const tools = element("div", null, "chat-dag-tools");
    const notebook = element("div", null, "chat-dag-notebook");
    const map = element("div", null, "chat-dag-mapreduce");
    tools.setAttribute("aria-label", "도구 실행");
    notebook.setAttribute("aria-label", "근거 체크리스트");
    map.setAttribute("role", "status");
    host.append(tools, notebook, map);

    function tool(item) {
      const label = CHAT_TOOL_LABELS.get(item?.tool);
      if (!label || tools.children.length >= 12) return;
      const summary = typeof item.summary === "string" ? item.summary.trim().slice(0, 100) : "";
      const hitsText = Number.isInteger(item.hits) ? `${item.hits}건` : "";
      const metrics = [summary, hitsText && summary !== hitsText ? hitsText : "", formatDurationMs(item.durationMs)];
      const chip = element("span", [label, ...metrics.filter(Boolean)].join(" · "), "chat-dag-chip");
      chip.dataset.tool = item.tool;
      tools.append(chip);
    }

    function updateNotebook(data) {
      const chips = [];
      for (const slot of Array.isArray(data.slots) ? data.slots.slice(0, 4) : []) {
        if (typeof slot?.label !== "string" || !["covered", "open"].includes(slot.status)) continue;
        chips.push(element("span", `${slot.status === "covered" ? "☑" : "☐"} ${slot.label.slice(0, 40)}`, "chat-dag-chip"));
      }
      chips.push(element("span", `단서 ${data.cluesCount ?? 0}건`, "chat-dag-chip"));
      if (data.conflictsCount > 0) {
        chips.push(element("span", `⚠ 시점·수치 충돌 ${data.conflictsCount}건`, "chat-dag-chip chat-dag-conflicts"));
      }
      notebook.replaceChildren(...chips);
    }

    function mapProgress(data) {
      const total = data.total ?? data.batches ?? 0;
      const completed = Math.max(0, Math.min(data.completed ?? total, total));
      const bar = element("progress", null, "chat-dag-progress");
      bar.setAttribute("max", String(Math.max(1, total)));
      bar.setAttribute("value", String(completed));
      bar.setAttribute("aria-label", "병렬 분석 진행률");
      const failed = data.failedBatches > 0 ? ` · 실패 ${data.failedBatches}배치` : "";
      const selected = Number.isInteger(data.selectedDocs) && Number.isInteger(data.totalMatched)
        ? ` · 대상 ${data.selectedDocs}/${data.totalMatched}건` : "";
      map.replaceChildren(bar, element("span",
        `병렬 분석 ${completed}/${total} 배치 · ${data.docsProcessed ?? 0}건${failed}${selected}`));
    }

    return {
      tool,
      notebook: updateNotebook,
      mapProgress,
      restore(usage) {
        if (Array.isArray(usage?.toolsUsed)) {
          tools.replaceChildren();
          for (const item of usage.toolsUsed) tool(item);
        }
        if (usage?.notebook) updateNotebook(usage.notebook);
        if (usage?.mapReduce) mapProgress(usage.mapReduce);
      },
    };
  }

  function appendDrillDowns(host, usage) {
    if (!usage?.runId || !Array.isArray(usage.drillDowns) || !usage.drillDowns.length) return;
    const row = element("div", null, "chat-drilldown-row");
    for (const chip of usage.drillDowns.slice(0, 3)) {
      if (typeof chip?.id !== "string" || typeof chip.label !== "string") continue;
      row.append(actionButton(`+ ${chip.label}`, () => sendChatMessage(chip.label, {
        searchMode: "auto",
        continueFromRunId: usage.runId,
        drillDownId: chip.id,
      }), "drilldown-chip"));
    }
    if (row.children.length) host.append(row);
  }

  function traceSummary(readPaths, receipts, usage) {
    const paths = [...new Set(readPaths || [])];
    const verifiedCount = Array.isArray(receipts) ? receipts.length : 0;
    const timings = usage?.timings;

    const details = element("details", null, "chat-dag-trace chat-trace-summary");
    details.dataset.state = "done";

    const summary = element("summary", null, "chat-dag-summary");
    const headlineText = timings && (timings.nodes || timings.channels || Number.isFinite(timings.totalMs))
      ? buildCompletedHeadline({
          totalMs: timings.totalMs,
          nodeMs: timings.nodes,
          ttftMs: timings.ttftMs,
          readCount: paths.length,
          verifiedCount,
        })
      : `검색 완료 · 문서 ${paths.length}개 읽음 · 검증 인용 ${verifiedCount}개`;
    summary.append(
      element("span", null, "chat-dag-dot"),
      element("span", headlineText, "chat-dag-headline"),
      element("span", Number.isFinite(timings?.totalMs) ? formatDurationMs(timings.totalMs) : "", "chat-dag-total"),
      element("span", null, "chat-dag-chevron"),
    );
    details.append(summary);
    const totalEl = summary.querySelector(".chat-dag-total");
    const mode = modeBadge(usage?.searchMode);
    if (mode) summary.insertBefore(mode, totalEl);
    const round = roundBadge(usage?.searchRounds);
    if (round) summary.insertBefore(round, totalEl);

    const body = element("div", null, "chat-dag-body");
    if (timings?.nodes && Object.keys(timings.nodes).length) {
      const nodesRow = element("div", null, "chat-dag-nodes");
      for (const spec of CHAT_GRAPH_NODES) {
        const ms = timings.nodes[spec.key];
        if (spec.optional && !Number.isFinite(ms)) continue;
        const card = element("div", null, "chat-dag-node");
        card.dataset.node = spec.key;
        card.dataset.status = Number.isFinite(ms) ? "done" : "pending";
        const head = element("div", null, "chat-dag-node-head");
        head.append(
          element("span", null, "chat-dag-node-dot"),
          element("span", spec.label, "chat-dag-node-label"),
          element("span", Number.isFinite(ms) ? formatDurationMs(ms) : "-", "chat-dag-node-time"),
        );
        card.append(head);
        if (spec.key === "synthesize_answer" && Number.isFinite(timings.ttftMs)) {
          card.append(element("div", `첫 토큰 ${formatDurationMs(timings.ttftMs)}`, "chat-dag-node-meta"));
        }
        nodesRow.append(card);
      }
      body.append(nodesRow);
    }
    const queries = followupChips(usage?.followupQueries);
    if (queries) body.append(queries);

    const channelStrip = buildChannelChips(timings?.channels, element);
    if (channelStrip) body.append(channelStrip);
    agenticStrips(body).restore(usage);

    const feed = element("div", null, "chat-dag-feed");
    if (paths.length) {
      feed.append(element("div", `읽은 문서 (${paths.length})`, "chat-dag-section-label"));
      const list = element("ul", null, "chat-dag-doc-list");
      for (const path of paths) {
        const row = element("li", null, "chat-dag-doc-item");
        row.append(actionButton(path, () => openDocument(path), "read-path"));
        list.append(row);
      }
      feed.append(list);
    } else {
      feed.append(element("p", "읽은 문서가 없습니다.", "chat-dag-empty"));
    }
    body.append(feed);
    details.append(body);
    return details;
  }

  const SEARCH_MODE_LABELS = { auto: "자동", fast: "빠른", deep: "심층" };

  function modeBadge(mode) {
    const label = SEARCH_MODE_LABELS[mode];
    if (!label) return null;
    const badge = element("span", label, "chat-dag-mode");
    badge.dataset.mode = mode;
    return badge;
  }

  function roundBadge(round) {
    if (!Number.isInteger(round) || round < 2) return null;
    return element("span", `${round}라운드`, "chat-dag-round");
  }

  function followupChips(queries) {
    if (!Array.isArray(queries) || !queries.length) return null;
    const list = element("ul", null, "chat-dag-followup-queries");
    list.setAttribute("aria-label", "재검색어");
    for (const query of queries) list.append(element("li", query, "chat-dag-followup-query"));
    return list;
  }

  function liveChatTrace(host, initialSearchMode = null) {
    disposeActiveTraceFn?.();

    let startedAt = performance.now();
    let pausedAt = null;
    let userToggled = false;
    let disposed = false;
    let activeNode = null;
    let activeNodeStartedAt = null;
    let llmWaitStartedAt = null;
    let inBackoffWait = false;
    let firstTokenReceived = false;
    let ttftMs = null;
    let readCount = 0;
    let totalReadChars = 0;
    let plannedReads = 0;
    let currentRound = 1;
    let modeEl = null;
    let roundEl = null;
    const followupQueries = new Set();
    const readPathsSeen = new Set();
    const nodeMs = {};

    const details = element("details", null, "chat-dag-trace");
    details.open = true;
    details.dataset.state = "running";

    const summary = element("summary", null, "chat-dag-summary");
    const dot = element("span", null, "chat-dag-dot");
    dot.setAttribute("aria-hidden", "true");
    const headline = element("span", "답변 준비 중 · 질의 분류 대기…", "chat-dag-headline");
    const totalClock = element("span", "0.0s", "chat-dag-total");
    const chevron = element("span", null, "chat-dag-chevron");
    chevron.setAttribute("aria-hidden", "true");
    summary.append(dot, headline, totalClock, chevron);
    summary.addEventListener("click", () => { userToggled = true; });
    summary.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") userToggled = true;
    });

    const body = element("div", null, "chat-dag-body");
    const nodesRow = element("div", null, "chat-dag-nodes");
    const nodeUi = new Map();
    function addNode(spec) {
      const card = element("div", null, "chat-dag-node");
      card.dataset.node = spec.key;
      card.dataset.status = "pending";
      const head = element("div", null, "chat-dag-node-head");
      const nodeDot = element("span", null, "chat-dag-node-dot");
      nodeDot.setAttribute("aria-hidden", "true");
      const label = element("span", spec.label, "chat-dag-node-label");
      const timeEl = element("span", "대기", "chat-dag-node-time");
      head.append(nodeDot, label, timeEl);
      const metaEl = element("div", "", "chat-dag-node-meta");
      card.append(head, metaEl);
      const ui = { card, timeEl, metaEl, label: spec.label };
      nodeUi.set(spec.key, ui);
      const next = spec.optional && CHAT_GRAPH_NODES.slice(CHAT_GRAPH_NODES.indexOf(spec) + 1)
        .find(item => nodeUi.has(item.key));
      nodesRow.insertBefore(card, next ? nodeUi.get(next.key).card : null);
      return ui;
    }
    for (const spec of CHAT_GRAPH_NODES) {
      if (!spec.optional) addNode(spec);
    }

    const queryHost = element("div", null, "chat-dag-followup-host");
    const channelHost = element("div", null, "chat-dag-channels-host");
    const feed = element("div", null, "chat-dag-feed");
    const statusFeed = element("div", null, "chat-dag-status-log");
    const docListLabel = element("div", "", "chat-dag-section-label hidden");
    const docList = element("ul", null, "chat-dag-doc-list");
    feed.append(statusFeed, docListLabel, docList);

    body.append(nodesRow, queryHost, channelHost);
    const strips = agenticStrips(body);
    body.append(feed);
    details.append(summary, body);
    host.replaceChildren(details);

    function showMode(mode) {
      const next = modeBadge(mode);
      if (!next) return;
      modeEl?.remove();
      modeEl = next;
      summary.insertBefore(modeEl, roundEl || totalClock);
    }
    if (initialSearchMode) showMode(initialSearchMode);

    function showRound(round) {
      if (!Number.isInteger(round) || round <= currentRound) return;
      currentRound = round;
      roundEl?.remove();
      roundEl = roundBadge(round);
      summary.insertBefore(roundEl, totalClock);
    }

    function ensureNode(name) {
      const spec = CHAT_GRAPH_NODES.find(item => item.key === name && item.optional);
      return nodeUi.get(name) || (spec && addNode(spec));
    }

    function showQueries(queries) {
      for (const query of queries || []) followupQueries.add(query);
      const chips = followupChips([...followupQueries]);
      if (chips) queryHost.replaceChildren(chips);
    }

    function appendStatusLine(text, tone = "info") {
      const row = element("div", text, "chat-dag-status-line");
      row.dataset.tone = tone;
      statusFeed.append(row);
      while (statusFeed.children.length > 6) statusFeed.firstElementChild.remove();
    }

    function refreshStreamingHeadline() {
      const prepParts = [];
      if (Number.isFinite(nodeMs.hybrid_retrieve)) prepParts.push(`검색 ${formatDurationMs(nodeMs.hybrid_retrieve)}`);
      if (readCount > 0) {
        const rd = Number.isFinite(nodeMs.read_and_expand) ? ` ${formatDurationMs(nodeMs.read_and_expand)}` : "";
        prepParts.push(`읽기 ${readCount}건${rd}`);
      }
      if (Number.isFinite(ttftMs)) prepParts.push(`첫 토큰 ${formatDurationMs(ttftMs)}`);
      headline.textContent = prepParts.length
        ? `답변 작성 중 · ${prepParts.join(" · ")}`
        : "답변 작성 중…";
    }

    function renderChannels(channels) {
      if (!channels || typeof channels !== "object") return;
      const strip = buildChannelChips(channels, element);
      if (strip) channelHost.replaceChildren(strip);
    }

    function tickClock() {
      const now = performance.now();
      totalClock.textContent = formatDurationMs(now - startedAt);
      if (activeNode && activeNodeStartedAt !== null) {
        const ui = nodeUi.get(activeNode);
        if (ui) ui.timeEl.textContent = formatDurationMs((nodeMs[activeNode] || 0) + now - activeNodeStartedAt);
      }
      if (activeNode === "synthesize_answer" && llmWaitStartedAt !== null && !firstTokenReceived && !inBackoffWait) {
        const waited = formatDurationMs(now - llmWaitStartedAt);
        const ui = nodeUi.get("synthesize_answer");
        if (ui) ui.metaEl.textContent = `첫 토큰 대기 ${waited}`;
        headline.textContent = `답변 준비 중 · LLM 첫 토큰 대기 (${waited})`;
      }
    }
    let tick = setInterval(tickClock, 100);

    function stopClock() {
      if (disposed) return;
      disposed = true;
      clearInterval(tick);
      if (disposeActiveTraceFn === abortOrDispose) disposeActiveTraceFn = null;
    }

    function markFailed(message, { stopped = false } = {}) {
      if (disposed && details.dataset.state !== "running") return;
      stopClock();
      const totalMs = Math.round(performance.now() - startedAt);
      details.dataset.state = stopped ? "stopped" : "error";
      totalClock.textContent = formatDurationMs(totalMs);
      if (activeNode) {
        const ui = nodeUi.get(activeNode);
        if (ui) {
          ui.card.dataset.status = stopped ? "stopped" : "error";
          if (activeNodeStartedAt !== null) {
            ui.timeEl.textContent = formatDurationMs(performance.now() - activeNodeStartedAt);
          }
        }
      }
      const activeLabel = activeNode ? nodeUi.get(activeNode)?.label : "";
      headline.textContent = stopped
        ? `답변 생성 중지${activeLabel ? ` (${activeLabel} 단계)` : ""}`
        : `답변 생성 실패${activeLabel ? ` (${activeLabel} 단계)` : ""}`;
      if (message && !stopped) appendStatusLine(message, "error");
      if (!userToggled) details.open = true;
    }

    function abortOrDispose(markStopped = false) {
      if (markStopped && details.dataset.state === "running") {
        markFailed("", { stopped: true });
      } else {
        stopClock();
      }
    }
    disposeActiveTraceFn = abortOrDispose;

    function appendReadRow(payload) {
      const { path } = payload;
      const isReRead = Boolean(payload.reRead);
      const focus = typeof payload.focus === "string" ? payload.focus.trim() : "";
      docListLabel.classList.remove("hidden");
      docListLabel.textContent = `읽은 문서 (${readCount})`;
      const row = element("li", null, "chat-dag-doc-item");
      if (isReRead) row.dataset.reread = "true";
      const btn = actionButton(path, () => openDocument(path), "read-path");
      const meta = element("span", null, "chat-dag-doc-meta");
      const bits = [];
      if (isReRead && focus) bits.push(focus);
      const srcTag = summarizeSourceTags(payload.sources);
      if (srcTag) bits.push(srcTag);
      if (Number.isFinite(payload.chars)) bits.push(formatCharsShort(payload.chars));
      if (Number.isFinite(payload.durationMs)) bits.push(formatDurationMs(payload.durationMs));
      meta.textContent = bits.join(" · ");
      if (isReRead) row.append(btn, element("span", "재열람", "chat-dag-reread"), meta);
      else row.append(btn, meta);
      docList.append(row);
    }

    return {
      nodeStart(nodeName, payload = {}) {
        if (disposed) return;
        showRound(payload.round);
        const ui = ensureNode(nodeName);
        if (!ui) return;
        activeNode = nodeName;
        activeNodeStartedAt = performance.now();
        ui.card.dataset.status = "running";
        ui.timeEl.textContent = formatDurationMs(nodeMs[nodeName] || 0);
        if (nodeName === "classify_query") {
          headline.textContent = "답변 준비 중 · 질의 분류 중…";
        } else if (nodeName === "hybrid_retrieve") {
          headline.textContent = "답변 준비 중 · 하이브리드 검색 실행 중…";
        } else if (nodeName === "read_and_expand") {
          headline.textContent = "답변 준비 중 · 관련 문서 읽는 중…";
        } else if (nodeName === "plan_followup") {
          headline.textContent = "답변 준비 중 · 재검색 계획 작성 중…";
        } else if (nodeName === "synthesize_answer") {
          headline.textContent = "답변 준비 중 · 근거 확인 중…";
          ui.metaEl.textContent = "근거 확인 중";
        } else if (nodeName === "verify_citations") {
          headline.textContent = "답변 마무리 · 인용 근거 검증 중…";
        } else {
          headline.textContent = `답변 준비 중 · ${ui.label} 중…`;
        }
      },
      nodeEnd(nodeName, payload = {}) {
        if (disposed) return;
        showRound(payload.round);
        const ui = ensureNode(nodeName);
        if (!ui) return;
        const ms = Number.isFinite(payload.durationMs)
          ? payload.durationMs
          : (activeNode === nodeName && activeNodeStartedAt !== null ? Math.round(performance.now() - activeNodeStartedAt) : 0);
        nodeMs[nodeName] = (nodeMs[nodeName] || 0) + ms;
        ui.card.dataset.status = "done";
        ui.timeEl.textContent = formatDurationMs(nodeMs[nodeName]);
        if (activeNode === nodeName) {
          activeNode = null;
          activeNodeStartedAt = null;
        }
        if (nodeName === "classify_query") {
          const intentLabel = INTENT_LABELS[payload.intent] || payload.intent || "조회";
          ui.metaEl.textContent = intentLabel;
        } else if (nodeName === "hybrid_retrieve") {
          const count = payload.candidateCount ?? 0;
          ui.metaEl.textContent = `후보 ${count}건`;
          if (payload.channels) renderChannels(payload.channels);
        } else if (nodeName === "read_and_expand") {
          const docs = payload.readDocs ?? readCount;
          const charsText = formatCharsShort(payload.totalChars ?? totalReadChars);
          const linkNote = payload.wikilinkAdded ? ` · 링크+${payload.wikilinkAdded}` : "";
          ui.metaEl.textContent = `${docs}건${charsText ? " · " + charsText : ""}${linkNote}`;
        } else if (nodeName === "plan_followup") {
          showQueries(payload.queries);
          ui.metaEl.textContent = payload.action === "search"
            ? `검색어 ${payload.queries?.length || 0}개 · 지정 문서 ${payload.readTargets?.length || 0}건`
            : "답변 진행";
        } else if (nodeName === "synthesize_answer") {
          inBackoffWait = false;
          if (Number.isFinite(payload.ttftMs)) ttftMs = payload.ttftMs;
          const metaParts = [];
          if (payload.evidenceStatus === "insufficient") {
            metaParts.push("근거 부족 · 모델 미호출");
          } else {
            if (Number.isFinite(ttftMs)) metaParts.push(`첫 토큰 ${formatDurationMs(ttftMs)}`);
            if (payload.recovered) metaParts.push("자동 복구");
            else if (payload.tokenChars) metaParts.push(formatCharsShort(payload.tokenChars));
          }
          ui.metaEl.textContent = metaParts.join(" · ") || "완료";
        } else if (nodeName === "verify_citations") {
          const verified = payload.verifiedCount ?? 0;
          const invalidated = payload.invalidatedCount ?? 0;
          ui.metaEl.textContent = invalidated ? `검증 ${verified} · 제외 ${invalidated}` : `검증 ${verified}건`;
        }
      },
      retrieved(payload) {
        if (disposed) return;
        showRound(payload.round);
        if ((payload.round || 1) > 1 && Array.isArray(payload.queries)) showQueries(payload.queries);
        const count = payload.candidateCount ?? payload.candidates?.length ?? 0;
        const ui = nodeUi.get("hybrid_retrieve");
        if (ui) ui.metaEl.textContent = `후보 ${count}건`;
        if (payload.channels) renderChannels(payload.channels);
        if (payload.searchProfileLabel) {
          appendStatusLine(`검색 완료 · 후보 ${count}건 (${payload.searchProfileLabel})`, "info");
        }
      },
      read(payload) {
        if (disposed) return;
        showRound(payload.round);
        const path = payload.path;
        if (!path) return;
        const isReRead = Boolean(payload.reRead);
        readPathsSeen.add(path);
        readCount = readPathsSeen.size;
        if (Number.isFinite(payload.chars)) totalReadChars += payload.chars;
        if (Number.isFinite(payload.planned) && payload.planned > plannedReads) {
          plannedReads = payload.planned;
        }
        const ui = nodeUi.get("read_and_expand");
        const progress = plannedReads >= readCount ? `${readCount}/${plannedReads}건` : `${readCount}건`;
        const fileName = path.split("/").pop();
        const readLabel = isReRead ? `재열람 · ${fileName}` : `${progress} · ${fileName}`;
        if (ui) ui.metaEl.textContent = readLabel;
        headline.textContent = isReRead
          ? `답변 준비 중 · 추가 구간 재열람 · ${fileName}`
          : `답변 준비 중 · 본문 읽기 (${progress}) · ${fileName}`;

        appendReadRow(payload);
      },
      llmStatus(payload = {}) {
        if (disposed) return;
        if (payload.phase === "planning_followup") {
          const waiting = payload.waitSeconds ? ` · 약 ${payload.waitSeconds}s 대기` : "";
          appendStatusLine(`재검색 계획 작성 중${waiting}`, waiting ? "warn" : "info");
          return;
        }
        const ui = nodeUi.get("synthesize_answer");
        if (payload.phase === "waiting_first_token") {
          inBackoffWait = false;
          llmWaitStartedAt = performance.now();
          headline.textContent = "답변 준비 중 · LLM 첫 토큰 대기 중…";
          if (ui) ui.metaEl.textContent = "첫 토큰 대기 중";
          const docs = payload.docCount ?? readCount;
          const chars = formatCharsShort(payload.contextChars ?? totalReadChars);
          const modelNote = payload.model ? ` · ${payload.model}` : "";
          appendStatusLine(`LLM 요청 전송 · 문서 ${docs}건${chars ? " (" + chars + ")" : ""}${modelNote}`, "info");
        } else if (payload.phase === "resumed") {
          inBackoffWait = false;
          if (llmWaitStartedAt === null) llmWaitStartedAt = performance.now();
          const waited = formatDurationMs(performance.now() - llmWaitStartedAt);
          headline.textContent = `답변 준비 중 · LLM 첫 토큰 대기 (${waited})`;
          if (ui) ui.metaEl.textContent = `첫 토큰 대기 ${waited}`;
          appendStatusLine("속도 제한 대기 종료 · LLM 응답 대기 재개", "info");
        } else if (payload.phase === "rate_limit_wait") {
          inBackoffWait = true;
          const wait = payload.waitSeconds ? `${payload.waitSeconds}s` : "잠시";
          const msg = `속도 제한 페이싱 대기 중 (약 ${wait})`;
          headline.textContent = `답변 준비 중 · ${msg}`;
          if (ui) ui.metaEl.textContent = `대기 ${wait}`;
          appendStatusLine(msg, "warn");
        } else if (payload.phase === "rate_limit") {
          inBackoffWait = true;
          const wait = payload.waitSeconds ? `${payload.waitSeconds}s` : "잠시";
          const msg = `429 속도 제한 감지 · 재시도 ${payload.attempt || 1}/${payload.maxRetries || "?"} (${wait} 대기)`;
          headline.textContent = `답변 준비 중 · ${msg}`;
          if (ui) ui.metaEl.textContent = `429 재시도 (${wait})`;
          appendStatusLine(msg, "warn");
        } else if (payload.phase === "retry") {
          inBackoffWait = true;
          const wait = payload.waitSeconds ? `${payload.waitSeconds}s` : "잠시";
          const why = payload.status ? `HTTP ${payload.status}` : "연결 오류";
          const msg = `${why} 재시도 ${payload.attempt || 1}/${payload.maxRetries || "?"} (${wait} 대기)`;
          headline.textContent = `답변 준비 중 · ${msg}`;
          if (ui) ui.metaEl.textContent = `재시도 (${wait})`;
          appendStatusLine(msg, "warn");
        } else if (payload.phase === "recovering_empty") {
          inBackoffWait = true;
          const reason = payload.sawReasoning ? "추론 출력만 반환됨" : "빈 스트림 감지";
          const msg = `${reason} → 추론 강도를 낮춰 자동 복구 시도 중…`;
          headline.textContent = `답변 준비 중 · 자동 복구 중…`;
          if (ui) ui.metaEl.textContent = "자동 복구 중";
          appendStatusLine(msg, "warn");
        }
      },
      firstToken() {
        if (disposed || firstTokenReceived) return;
        firstTokenReceived = true;
        inBackoffWait = false;
        if (llmWaitStartedAt !== null && ttftMs === null) {
          ttftMs = Math.max(0, Math.round(performance.now() - llmWaitStartedAt));
        }
        const ui = nodeUi.get("synthesize_answer");
        if (ui && Number.isFinite(ttftMs)) {
          ui.metaEl.textContent = `첫 토큰 ${formatDurationMs(ttftMs)} · 작성 중`;
        }
        refreshStreamingHeadline();
        if (!userToggled) details.open = false;
      },
      tool(payload) {
        if (!CHAT_TOOL_LABELS.has(payload.tool)) return;
        showRound(payload.round);
        ensureNode("execute_tools");
        strips.tool(payload);
      },
      notebook(payload) {
        showRound(payload.round);
        strips.notebook(payload);
      },
      mapProgress(payload) {
        ensureNode("map_reduce");
        strips.mapProgress(payload);
      },
      interrupt() {
        tickClock();
        clearInterval(tick);
        pausedAt ??= performance.now();
        activeNode = null;
        activeNodeStartedAt = null;
        const clarify = ensureNode("clarify_scope");
        clarify.card.dataset.status = "interrupted";
        clarify.timeEl.textContent = "선택 대기";
        details.dataset.state = "interrupted";
        headline.textContent = "분석 범위 선택 대기";
      },
      resume() {
        if (disposed) return;
        startedAt += performance.now() - pausedAt;
        pausedAt = null;
        const clarify = ensureNode("clarify_scope");
        clarify.card.dataset.status = "done";
        clarify.timeEl.textContent = formatDurationMs(nodeMs.clarify_scope) || "완료";
        details.dataset.state = "running";
        headline.textContent = "분석 재개 중…";
        tick = setInterval(tickClock, 100);
      },
      cancel() {
        stopClock();
        const clarify = ensureNode("clarify_scope");
        clarify.card.dataset.status = "cancelled";
        clarify.timeEl.textContent = "취소";
        details.dataset.state = "cancelled";
        headline.textContent = "분석 취소";
      },
      finish({ readPaths = [], receipts = [], usage = null } = {}) {
        stopClock();
        showMode(usage?.searchMode);
        showRound(usage?.searchRounds);
        showQueries(usage?.followupQueries);
        const timings = usage?.timings || {};
        if (timings.nodes) {
          for (const [key, ms] of Object.entries(timings.nodes)) {
            if (Number.isFinite(ms)) {
              nodeMs[key] = ms;
              const ui = ensureNode(key);
              if (ui) {
                ui.card.dataset.status = "done";
                ui.timeEl.textContent = formatDurationMs(ms);
              }
            }
          }
        }
        renderChannels(timings.channels);
        strips.restore(usage);
        if (Number.isFinite(timings.ttftMs)) ttftMs = timings.ttftMs;
        const totalMs = Number.isFinite(timings.totalMs) ? timings.totalMs : Math.round(performance.now() - startedAt);
        for (const path of readPaths) {
          if (readPathsSeen.has(path)) continue;
          readPathsSeen.add(path);
          readCount = readPathsSeen.size;
          appendReadRow({ path });
        }
        const uniqueReadCount = new Set(readPaths).size;
        const verifiedCount = Array.isArray(receipts) ? receipts.length : 0;

        details.dataset.state = "done";
        totalClock.textContent = formatDurationMs(totalMs);
        headline.textContent = buildCompletedHeadline({
          totalMs,
          nodeMs,
          ttftMs,
          readCount: uniqueReadCount,
          verifiedCount,
        });
        if (!uniqueReadCount && !docList.children.length) {
          docListLabel.classList.add("hidden");
          feed.append(element("p", "읽은 문서가 없습니다.", "chat-dag-empty"));
        }
        if (!userToggled) details.open = false;
      },
      fail: markFailed,
      dispose: stopClock,
    };
  }

  function appendMessageElement(role, content, receipts = [], warnings = [], readPaths, usage, messageId) {
    const container = $("chat-messages");
    const follow = nearChatBottom(container);
    const empty = container.querySelector(".empty-state");
    if (empty) {
      empty.remove();
      syncTruss();
    }

    const box = document.createElement("div");
    box.className = `msg msg-${role}`;
    if (messageId) box.dataset.messageId = messageId;

    const roleEl = document.createElement("div");
    roleEl.className = "msg-role";
    roleEl.textContent = role === "user" ? "나" : "DocTology Studio";
    box.appendChild(roleEl);

    const bodyEl = document.createElement("div");
    bodyEl.className = "msg-body";
    const evidence = { content, receipts, readPaths: readPaths || [], retrievalUsage: usage };
    messageDetails.set(box, evidence);
    let trace, actions, copy;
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
      if (content && (readPaths || usage)) trace.append(traceSummary(readPaths, receipts, usage));
      box.append(trace);
      actions = element("div", null, "msg-actions");
      actions.hidden = !content && !messageId;
      copy = copyButton("답변 복사", () => formatAnswerForCopy(evidence.content, evidence.receipts), "btn-sm answer-copy answer-copy-btn");
      copy.title = "원문 마크다운과 검증된 출처 복사";
      copy.hidden = !content;
      const wiki = actionButton("이 답변 위키화", event => {
        event.stopPropagation();
        const answerId = box.dataset.messageId;
        if (!canPromote || promoteBusy || turnSelection || !answerId || !container.contains(box)) return;
        const messages = chatMessageBoxes();
        const previous = messages[messages.indexOf(box) - 1];
        const userId = previous?.classList.contains("msg-user") && previous.dataset.messageId;
        const messageIds = userId ? [userId, answerId] : [answerId];
        const title = userId ? questionTitle(messageDetails.get(previous).content) : "";
        promoteActiveConversation(true, { messageIds, title }).catch(reportError);
      }, "btn-sm answer-wiki-btn");
      wiki.hidden = true;
      actions.append(copy, wiki);
      bodyEl.appendChild(answerMarkdown(content, receipts));
    } else {
      bodyEl.textContent = content;
    }
    box.appendChild(bodyEl);

    if (receipts && receipts.length) {
      box.append(citationRow(receipts));
    }
    if (role === "assistant") appendDrillDowns(box, usage);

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
    return { box, bodyEl, evidence, selectAnswer, trace, actions, copy };
  }

  async function loadConversation(convId) {
    cancelTurnSelection();
    const request = ++chatRequest;
    disposeActiveTraceFn?.(true);
    state.activeAbort?.abort();
    state.isStreaming = false;
    state.activeScanPaths.clear();
    renderGraphPanel();
    try {
      const conv = await apiGet(`/api/v2/conversations/${encodeURIComponent(convId)}`);
      if (request !== chatRequest || !state.conversations.some(item => item.id === convId)) return;
      cancelTurnSelection();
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
        const message = appendMessageElement(m.role, m.content, m.receipts, m.warnings, m.readPaths, m.retrievalUsage, m.id);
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

  async function sendChatMessage(query, options = {}) {
    if (!query.trim() || state.activeAbort) return;

    cancelTurnSelection();
    const request = ++chatRequest;
    const chat = $("chat-messages");
    const followAtStart = nearChatBottom(chat);
    const isDrillDown = Boolean(options.continueFromRunId && options.drillDownId);
    const selectedSearchMode = isDrillDown ? (options.searchMode || "auto") : ($("chat-search-mode-select")?.value || "auto");
    const userUi = appendMessageElement("user", query);
    const assistantUi = appendMessageElement("assistant", "");
    const trace = liveChatTrace(assistantUi.trace, selectedSearchMode);
    if (followAtStart) chat.scrollTop = chat.scrollHeight;

    const statusBar = $("stream-status");
    $("node-pills").replaceChildren(...CHAT_GRAPH_NODES.filter(spec => !spec.optional).map(spec => {
      const step = element("span", spec.short, "node-pill");
      step.dataset.node = spec.key;
      return step;
    }));

    let accumulated = "";
    let sawVisibleToken = false;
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

    let phase;
    function renderInterrupt(payload) {
      const conversationId = state.activeConversationId;
      const workspaceRoot = state.workspaceRoot;
      const card = element("div", null, "chat-interrupt-card");
      card.dataset.state = "interrupted";
      const message = element("p", `일치하는 문서 ${payload.totalMatched ?? 0}건의 분석 범위를 선택하세요.`);
      message.setAttribute("role", "status");
      const actions = element("div", null, "chat-interrupt-actions");
      card.append(message, actions);

      async function choose(optionId) {
        if (card.dataset.state !== "interrupted" || request !== chatRequest
            || conversationId !== state.activeConversationId || workspaceRoot !== state.workspaceRoot) return;
        card.dataset.state = "resuming";
        for (const button of actions.children) button.disabled = true;
        await phase;
        if (request !== chatRequest || state.activeAbort || workspaceRoot !== state.workspaceRoot) return;
        cancelTurnSelection();
        phase = streamReply("/api/v2/chat/resume", {
          runId: payload.runId, conversationId, optionId, expectedRoot: state.workspaceRoot,
        }, { card, message, actions });
        await phase;
      }

      for (const option of payload.options || []) {
        const count = Number.isInteger(option.count) && option.id !== "cancel" ? ` (${option.count}건)` : "";
        actions.append(actionButton(option.label + count, () => choose(option.id)));
      }
      assistantUi.box.append(card);
      return card;
    }

    async function streamReply(url, body, resumed = null) {
      const controller = new AbortController();
      state.activeAbort = controller;
      state.activeScanPaths.clear();
      state.isStreaming = true;
      if (!resumed) assistantUi.selectAnswer();
      statusBar.classList.remove("hidden");
      $("send-chat-btn").disabled = true;
      $("stop-chat-btn").classList.remove("hidden");
      updatePromoteButtonVisibility();

      let completed = false;
      let interruptCard = null;
      let resumeExpired = false;
      try {
        const resp = await fetch(url, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Studio-Token": state.token,
          },
          body: JSON.stringify(body),
          signal: controller.signal,
        });
        if (request !== chatRequest) return;
        if (!resp.ok || (body.optionId !== "cancel" && !resp.body)) {
          resumeExpired = resp.status === 404 || resp.status === 409;
          const errBody = await resp.json().catch(() => ({}));
          throw new Error(errBody.error || `HTTP ${resp.status}`);
        }
        if (body.optionId === "cancel") {
          resumed.card.dataset.state = "cancelled";
          resumed.message.textContent = "분석을 취소했습니다.";
          trace.cancel();
          return;
        }
        if (resumed) {
          trace.resume();
          resumed.card.hidden = true;
        }

        for await (const { eventType, payload } of readEvents(resp)) {
          if (request !== chatRequest) return;
          if (interruptCard) continue;
          if (eventType === "node_start" && payload.node) {
            updateNodePill(payload.node, "running");
            trace.nodeStart(payload.node, payload);
          } else if (eventType === "node_end" && payload.node) {
            updateNodePill(payload.node, "done");
            trace.nodeEnd(payload.node, payload);
          } else if (eventType === "llm_status") {
            const follow = nearChatBottom(chat);
            trace.llmStatus(payload);
            if (follow) jumpChat(true);
          } else if (eventType === "token" && payload.text) {
            if (!sawVisibleToken && payload.text.trim()) {
              sawVisibleToken = true;
              trace.firstToken();
              assistantUi.bodyEl.classList.add("is-streaming");
            }
            accumulated += payload.text;
            assistantUi.evidence.content = accumulated;
            schedulePaint();
          } else if (eventType === "tool_call" && state.isStreaming) {
            const follow = nearChatBottom(chat);
            if (payload.tool === "hybrid_retrieve") {
              trace.retrieved(payload);
              for (const candidate of payload.candidates || []) {
                const path = typeof candidate === "string" ? candidate : candidate?.path;
                if (path) state.activeScanPaths.add(path);
              }
            } else if (payload.tool === "read_document" && payload.path) {
              state.activeScanPaths.add(payload.path);
              const paths = assistantUi.evidence.readPaths;
              if (!paths.includes(payload.path)) paths.push(payload.path);
              trace.read(payload);
            } else {
              trace.tool(payload);
            }
            renderGraphPanel();
            if (follow) jumpChat(true);
          } else if (eventType === "notebook_update") {
            trace.notebook(payload);
          } else if (eventType === "map_progress") {
            trace.mapProgress(payload);
          } else if (eventType === "interrupted") {
            const follow = nearChatBottom(chat);
            state.activeConversationId = payload.conversationId || state.activeConversationId;
            trace.interrupt();
            resumed?.card.remove();
            interruptCard = renderInterrupt(payload);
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
            if (payload.userMessageId) userUi.box.dataset.messageId = payload.userMessageId;
            if (payload.assistantMessageId) assistantUi.box.dataset.messageId = payload.assistantMessageId;
            verifiedReceipts = payload.verifiedCitations || verifiedReceipts;
            if (Array.isArray(payload.readPaths)) {
              const paths = payload.readPaths.filter(path => typeof path === "string" && path);
              assistantUi.evidence.readPaths = [...new Set([...assistantUi.evidence.readPaths, ...paths])];
            }
            finishScan();
            retrievalUsage = payload.retrievalUsage || null;
            assistantUi.evidence.retrievalUsage = retrievalUsage;
            warnings = payload.warnings || warnings;
            break;
          }
        }
        if (interruptCard) return;
        if (!completed) throw new Error("답변 연결이 완료 전에 종료되었습니다.");
        resumed?.card.remove();

        const follow = nearChatBottom(chat);
        cancelPaint();
        assistantUi.bodyEl.classList.remove("is-streaming");
        assistantUi.bodyEl.replaceChildren(answerMarkdown(accumulated || "(응답이 비어 있습니다.)", verifiedReceipts));
        trace.finish({
          readPaths: assistantUi.evidence.readPaths,
          receipts: verifiedReceipts,
          usage: retrievalUsage,
        });
        if (verifiedReceipts.length) {
          assistantUi.box.append(citationRow(verifiedReceipts));
        }

        appendDrillDowns(assistantUi.box, retrievalUsage);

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
        assistantUi.copy.hidden = !accumulated;
        assistantUi.actions.hidden = !accumulated && !assistantUi.box.dataset.messageId;
        if (follow) jumpChat(true);
        await refreshConversations().catch(reportError);
        updatePromoteButtonVisibility();
      } catch (err) {
        if (request !== chatRequest) return;
        const stopped = err.name === "AbortError";
        if (resumed && !completed) {
          resumed.card.hidden = false;
          if (resumeExpired) {
            resumed.card.dataset.state = "expired";
            resumed.message.textContent = "이 분석은 만료되었거나 이미 처리되었습니다.";
          } else {
            resumed.card.dataset.state = "interrupted";
            resumed.message.textContent = "분석 요청을 완료하지 못했습니다. 다시 선택해 주세요.";
            for (const button of resumed.actions.children) button.disabled = false;
            trace.interrupt();
            interruptCard = resumed.card;
          }
        }
        if (interruptCard) {
          if (!stopped) showToast(err.message, "error");
          return;
        }
        trace.fail(err.message, { stopped });
        assistantUi.bodyEl.replaceChildren(answerMarkdown(accumulated || (stopped ? "사용자가 생성을 중지했습니다." : err.message), verifiedReceipts));
        assistantUi.copy.hidden = !accumulated;
        assistantUi.actions.hidden = !accumulated && !assistantUi.box.dataset.messageId;
        if (!stopped) showToast(err.message, "error");
      } finally {
        if (!interruptCard) trace.dispose();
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

    phase = streamReply("/api/v2/chat/stream", {
      query,
      conversationId: state.activeConversationId || undefined,
      model: $("model-input").value.trim(),
      reasoningEffort: state.reasoningEffort,
      searchMode: selectedSearchMode,
      allowInterrupt: true,
      ...(isDrillDown ? { continueFromRunId: options.continueFromRunId, drillDownId: options.drillDownId } : {}),
      sourceScope: state.mode === "wiki" ? { ...state.sourceScope } : undefined,
      expectedRoot: state.workspaceRoot,
    });
    await phase;
  }

  function newConversation() {
    cancelTurnSelection();
    destroyMiniLooms();
    disposeActiveTraceFn?.(true);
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
    requestConversationPromotion,
    submitTurnSelection,
    setTurnSelection,
    cancelTurnSelection,
    syncPromotionControls,
    markSelectionTitleEdited,
  };
}
