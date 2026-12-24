/** Weekly Outlook reports and their action items. All saved data goes through Studio's API. */

const API = "/api/v2/tracker";
const SVG = "http://www.w3.org/2000/svg";
const STATUS = {
  active: "진행",
  done: "완료",
  archived: "보류",
  silent_drop: "완전 침묵",
  overdue: "기한 초과",
  copy_paste_stalled: "복붙 헛바퀴",
  due_date_slipped: "기한 연기",
  stalled: "정체",
  not_analyzed: "미분석",
  in_progress: "진행",
  blocked: "차단",
};
const KPI = [
  ["all", "전체"],
  ["silent_drop", "완전 침묵"],
  ["attention", "이슈"],
  ["done", "완료"],
];
const RADAR_BUCKETS = [
  ["silent_drop", "완전 침묵"],
  ["overdue", "기한 초과"],
  ["copy_paste_stalled", "복붙 헛바퀴"],
  ["due_date_slipped", "기한 연기"],
  ["not_analyzed", "미분석"],
  ["stalled", "정체"],
];
const SOURCE_STATUS = {
  unprocessed: "미동기화",
  changed: "변경됨",
  processed: "처리됨",
  excluded: "제외됨",
  unavailable: "파일 없음",
};

function isAttention(status) {
  return RADAR_BUCKETS.some(([key]) => key === status);
}

export function trackerView(data, filters) {
  const items = data.items.filter(item => (
    (filters.departments === null || filters.departments.includes(item.department)) &&
    Boolean(item.deletedAt) === filters.deleted &&
    (!filters.pinned || item.pinned) &&
    (filters.mode !== "radar" || isAttention(item.status))
  ));
  const kpi = { all: items.length, attention: 0, done: 0 };
  for (const item of items) {
    kpi[item.status] = (kpi[item.status] || 0) + 1;
    if (isAttention(item.status)) kpi.attention += 1;
  }
  const visible = items.filter(item => (
    filters.kpi === "all" || item.status === filters.kpi ||
    (filters.kpi === "attention" && isAttention(item.status))
  ));
  const groups = new Map();
  for (const item of visible) {
    if (!groups.has(item.department)) groups.set(item.department, []);
    groups.get(item.department).push(item);
  }
  return { kpi, groups, visible };
}

function svgNode(tag, attrs) {
  const node = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, String(value));
  return node;
}

function isoMonday(week) {
  if (!/^\d{4}-W\d{2}$/.test(week)) return "";
  const date = new Date(`${week.slice(0, 4)}-01-04T00:00:00Z`);
  const januaryOffset = (date.getUTCDay() + 6) % 7;
  date.setUTCDate(4 - januaryOffset + (Number(week.slice(-2)) - 1) * 7);
  return date.toISOString().slice(0, 10);
}

function timelineAxis(data) {
  const monthly = data.range.density === "month" || data.weeks.length > 12;
  const cellWidth = monthly ? 80 : 64;
  const cells = monthly ? [] : data.weeks;
  if (monthly) {
    const first = new Date(`${data.range.from.slice(0, 7)}-01T00:00:00Z`);
    const end = data.range.to.slice(0, 7);
    while (true) {
      const key = first.toISOString().slice(0, 7);
      cells.push({ week: key, start: `${key}-01`, end: "" });
      first.setUTCMonth(first.getUTCMonth() + 1);
      cells.at(-1).end = new Date(first.getTime() - 86400000).toISOString().slice(0, 10);
      if (key === end) break;
    }
  }
  const index = new Map(cells.map((cell, i) => [cell.week, i]));
  const key = (week, day) => monthly ? (day || isoMonday(week)).slice(0, 7) : week;
  return { index, cells, key, cellWidth, monthly, from: data.range.from, to: data.range.to };
}

function timeline(item, axis, latestKey, openMention) {
  const { index: weekIndex, key, cellWidth } = axis;
  const width = weekIndex.size * cellWidth;
  const svg = svgNode("svg", { width, height: 44, class: "tracker-timeline", "aria-label": "주차별 원문" });
  const position = week => weekIndex.get(week) * cellWidth + cellWidth / 2;
  for (const [week, index] of weekIndex) {
    const x = index * cellWidth;
    svg.append(svgNode("line", { x1: x, x2: x, y1: 0, y2: 44, class: "tracker-gridline" }));
    if (week === latestKey) {
      const current = position(week);
      svg.append(svgNode("line", { x1: current, x2: current, y1: 0, y2: 44, class: "tracker-reference" }));
    }
  }

  const lastVisibleWeek = [...weekIndex.keys()].at(-1);
  const firstWeek = key(item.firstSeenWeek, item.firstSeenDate);
  const lastWeek = key(item.lastSeenWeek, item.lastSeenDate);
  const firstVisibleWeek = weekIndex.keys().next().value;
  const first = item.startedBeforeRange ? 5 : position(firstWeek);
  const last = lastWeek > lastVisibleWeek ? width - 5 : lastWeek < firstVisibleWeek ? 5 : position(lastWeek);
  if (Number.isFinite(first) && Number.isFinite(last) && last >= first) {
    svg.append(svgNode("rect", {
      x: first - 4, y: 17, width: last - first + 8, height: 10, rx: 5,
      class: `tracker-bar tracker-tone-${item.status}`,
    }));
    const tailWeek = key(item.tailWeek, item.tailDate);
    let tail = tailWeek > lastVisibleWeek ? width - 5 : position(tailWeek);
    // A later date in the same month shares the bar's cell center.
    if (axis.monthly && tailWeek === lastWeek && weekIndex.has(tailWeek) && item.tailDate > item.lastSeenDate) {
      tail += cellWidth / 4;
    }
    if ((item.status === "silent_drop" || item.status === "overdue") && tail > last) {
      svg.append(svgNode("line", { x1: last, x2: tail, y1: 22, y2: 22, class: "tracker-tail" }));
    }
    if (item.startedBeforeRange) {
      const cap = svgNode("text", { x: 4, y: 12, class: "tracker-cap" });
      cap.textContent = "← 이전 시작";
      svg.append(cap);
    }
  }

  const reports = new Map();
  for (const mention of item.mentions) {
    const bucket = key(mention.reportWeek, mention.reportDate);
    if (!weekIndex.has(bucket) || mention.reportDate < axis.from || mention.reportDate > axis.to) continue;
    if (!reports.has(bucket)) reports.set(bucket, new Map());
    const sources = reports.get(bucket);
    if (!sources.has(mention.sourcePath)) sources.set(mention.sourcePath, mention);
  }
  for (const [week, sources] of reports) {
    let index = 0;
    for (const mention of sources.values()) {
      const x = position(week) - cellWidth / 2 + cellWidth * (++index / (sources.size + 1));
      const label = `${mention.reportDate} 원문 열기 · ${mention.sourcePath}`;
      const link = svgNode("a", { href: "#tracker-board", "aria-label": label, class: "tracker-pulse" });
      const title = svgNode("title", {});
      title.textContent = label;
      link.append(title, svgNode("circle", { cx: x, cy: 22, r: 6, class: `tracker-tone-${mention.analysisStatus}` }));
      link.addEventListener("click", event => {
        event.preventDefault();
        openMention(mention);
      });
      svg.append(link);
    }
  }
  return svg;
}

function sparkline(item, recentWeeks) {
  const svg = svgNode("svg", {
    width: 118, height: 24, viewBox: "0 0 118 24", class: "tracker-sparkline",
    role: "img", "aria-label": "최근 주차별 보고 현황",
  });
  const mentions = new Map(item.mentions.map(mention => [mention.reportWeek, mention]));
  if (recentWeeks.length > 1) {
    svg.append(svgNode("line", { x1: 10, x2: 10 + (recentWeeks.length - 1) * 14, y1: 12, y2: 12, class: "tracker-gridline" }));
  }
  for (const [index, { week }] of recentWeeks.entries()) {
    const x = 10 + index * 14;
    const mention = mentions.get(week);
    const missing = item.missedWeeks?.includes(week);
    const mark = missing
      ? svgNode("path", { d: `M${x - 3} 9l6 6m0 -6l-6 6`, class: "tracker-spark-miss" })
      : svgNode("circle", { cx: x, cy: 12, r: 3.5, class: mention
        ? `tracker-spark-dot tracker-tone-${mention.analysisStatus}` : "tracker-spark-empty" });
    const title = svgNode("title", {});
    title.textContent = `${week} · ${missing ? "누락" : mention ? "보고됨" : "언급 없음"}`;
    mark.append(title);
    svg.append(mark);
  }
  return svg;
}

export function createTrackerController({
  $, state, element, actionButton, apiGet, apiPost, readEvents, showToast, openDocument, copyText, onChat, trackerDeck,
}) {
  let data = null;
  let filters;
  let request = 0;
  let sync = null;
  let configBusy = false;
  let foldersLoaded = false;
  let sourceLimit = 100;
  let detailId = null;
  let mergeTarget = "";
  let workspace = "";
  let lastMode = "";
  const selected = new Set();
  const collapsed = new Map();
  const storageKey = () => `doctology.v2.tracker.${state.workspaceRoot}`;

  function loadFilters() {
    const initial = { mode: "radar", preset: "8w", from: "", to: "", kpi: "all", pinned: false, deleted: false, agendaIds: [] };
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey()));
      return { ...initial, ...saved, mode: saved?.mode === "timeline" ? "timeline" : "radar",
        agendaIds: Array.isArray(saved?.agendaIds) ? saved.agendaIds : [] };
    } catch {
      return initial;
    }
  }

  function rememberFilters() {
    try { localStorage.setItem(storageKey(), JSON.stringify(filters)); } catch { /* Optional storage. */ }
  }

  function setAvailable(available) {
    $("tab-tracker").hidden = $("view-tracker").hidden = !available;
    request += 1;
    if (!available || workspace !== state.workspaceRoot || !filters) {
      workspace = state.workspaceRoot;
      data = null;
      lastMode = "";
      filters = loadFilters();
      selected.clear();
      collapsed.clear();
    }
    if (available) renderMode();
  }

  async function post(path, payload) {
    const result = await apiPost(API + path, payload);
    if (!result.ok) throw new Error(result.body.error || `HTTP ${result.status}`);
    return result.body;
  }

  function get(path, params = new URLSearchParams()) {
    params.set("expectedRoot", state.workspaceRoot);
    return apiGet(`${API}${path}?${params}`, 0, { "X-Studio-Token": state.token });
  }

  function notice(message, tone = "") {
    const host = $("tracker-notice");
    host.hidden = !message;
    host.textContent = message;
    host.dataset.tone = tone;
  }

  function showFailure(error) {
    showToast(error.message, "error");
  }

  function controlsButton(label, run, className = "btn-sm") {
    const button = actionButton(label, async () => {
      button.disabled = true;
      try { await run(); } catch (error) { showFailure(error); }
      finally { button.disabled = false; }
    }, className);
    return button;
  }

  async function loadAlibis(version, itemIds) {
    if (!itemIds.length) return;
    try {
      const params = new URLSearchParams({ ids: itemIds.join(",") });
      const result = await get("/alibis", params);
      if (version !== request || !data || !result?.alibis) return;
      let changed = false;
      for (const item of data.items) {
        if (Object.prototype.hasOwnProperty.call(result.alibis, item.id)) {
          item.alibi = result.alibis[item.id];
          changed = true;
        }
      }
      if (changed) {
        renderBoard();
        if ($("tracker-detail-dialog").open) reopenDetail();
      }
    } catch {
      // Progressive alibi lookup is best-effort and must not disrupt the loaded board.
    }
  }

  async function refresh() {
    if ($("tab-tracker").hidden) return;
    const version = ++request;
    const timeline = filters.mode === "timeline";
    const params = new URLSearchParams({
      includeDeleted: "true",
      includeAlibi: "false",
      preset: timeline ? filters.preset : "all",
    });
    if (timeline && filters.from) params.set("from", filters.from);
    if (timeline && filters.to) params.set("to", filters.to);
    try {
      const next = await get("/state", params);
      if (version !== request) return;
      if (filters.departments === undefined) filters.departments = next.config.visibleDepartments ?? null;
      data = next;
      if (filters.agendaIds.length) {
        const itemIds = new Set(data.items.map(item => item.id));
        const agendaIds = filters.agendaIds.filter(id => itemIds.has(id));
        if (agendaIds.length !== filters.agendaIds.length) {
          filters.agendaIds = agendaIds;
          rememberFilters();
        }
      }
      lastMode = filters.mode;
      notice("");
      render();
      if ($("tracker-management-dialog").open) renderSources();
      const missingAlibis = data.items
        .filter(item => item.status === "silent_drop" && !item.deletedAt && item.alibi === undefined)
        .map(item => item.id);
      if (missingAlibis.length) void loadAlibis(version, missingAlibis);
    } catch (error) {
      if (version !== request) return;
      notice(`트래커를 불러오지 못했습니다. ${error.message}`, "error");
      if (!data || filters.mode !== lastMode) {
        $("tracker-board").replaceChildren(controlsButton("다시 불러오기", refresh, "btn-secondary"));
      }
    }
  }

  function renderMode() {
    const timeline = filters.mode === "timeline";
    $("tracker-date-filters").hidden = !timeline;
    $("tracker-board").setAttribute("aria-label", timeline ? "부서별 주간 타임라인" : "액션 레이더");
    for (const button of $("tracker-modes").children) {
      button.setAttribute("aria-pressed", String(button.dataset.mode === filters.mode));
    }
  }

  function renderDateControls() {
    for (const button of $("tracker-presets").children) {
      const matching = !filters.from && !filters.to && button.dataset.preset === filters.preset;
      button.setAttribute("aria-pressed", String(matching));
    }
    $("tracker-from").value = filters.from || data.range.from || "";
    $("tracker-to").value = filters.to || data.range.to || "";
    $("tracker-density").textContent = data.range.density === "month" || data.weeks.length > 12 ? "월 단위" : "주 단위";
  }

  function renderBadge() {
    const count = data.unprocessedSources;
    $("tracker-tab-count").textContent = count ? `(${count})` : "";
    $("tracker-tab-count").hidden = !count;
    $("tracker-sync-label").textContent = count ? `동기화 (+${count})` : "동기화";
  }

  function departmentCounts(department) {
    const counts = department.counts;
    return {
      drops: counts.silent_drop || 0,
      stalls: (counts.copy_paste_stalled || 0) + (counts.stalled || 0),
      issues: Object.entries(counts).some(([status, count]) => count > 0 && isAttention(status)),
    };
  }

  function checkRow(text, checked, className = "tracker-check") {
    const label = element("label", null, className);
    const input = element("input");
    input.type = "checkbox";
    input.checked = checked;
    label.append(input, element("span", text));
    return { label, input };
  }

  function renderDepartments(focusDepartment) {
    const summaries = data.departments;
    const selectedCount = summaries.filter(row => (
      filters.departments === null || filters.departments.includes(row.department)
    )).length;
    $("tracker-department-label").textContent = `부서 · ${selectedCount}/${summaries.length}`;
    const query = $("tracker-department-search").value.trim().toLocaleLowerCase("ko");
    const host = $("tracker-department-list");
    host.replaceChildren();
    let focusInput;
    for (const row of summaries) {
      const name = row.department;
      if (!name.toLocaleLowerCase("ko").includes(query)) continue;
      const { drops, stalls } = departmentCounts(row);
      const { label, input } = checkRow(name, filters.departments === null || filters.departments.includes(name));
      const counts = element("span", null, "tracker-department-counts");
      counts.append(
        element("span", `침묵 ${drops}`, `tracker-dept-metric tracker-tone-silent_drop${drops ? "" : " is-zero"}`),
        element("span", `정체 ${stalls}`, `tracker-dept-metric tracker-tone-stalled${stalls ? "" : " is-zero"}`),
      );
      counts.setAttribute("aria-label", `침묵 ${drops}건, 정체 ${stalls}건`);
      label.append(counts);
      input.addEventListener("change", () => {
        const picked = new Set(filters.departments ?? summaries.map(dept => dept.department));
        if (input.checked) picked.add(name);
        else picked.delete(name);
        chooseDepartments([...picked], name);
      });
      host.append(label);
      if (name === focusDepartment) focusInput = input;
    }
    if (!host.childElementCount) host.append(element("p", "검색 결과가 없습니다.", "doc-meta"));
    focusInput?.focus();
  }

  function renderDepartmentPresets() {
    const select = $("tracker-department-presets");
    const prior = select.value;
    const placeholder = element("option", "저장한 프리셋");
    placeholder.value = "";
    select.replaceChildren(placeholder);
    for (const preset of data.config.departmentPresets) {
      const option = element("option", preset.name);
      option.value = preset.name;
      select.append(option);
    }
    select.value = data.config.departmentPresets.some(preset => preset.name === prior) ? prior : "";
    updatePresetButtons();
  }

  function updatePresetButtons() {
    const disabled = !$("tracker-department-presets").value || configBusy;
    $("tracker-preset-load").disabled = $("tracker-preset-delete").disabled = disabled;
  }

  function chooseDepartments(departments, focusDepartment) {
    filters.departments = departments;
    rememberFilters();
    renderDepartments(focusDepartment);
    renderBoard();
  }

  async function saveConfig(fields) {
    if (configBusy) return;
    configBusy = true;
    updatePresetButtons();
    try {
      const result = await post("/config", fields);
      data.config = result.config;
      renderDepartmentPresets();
      await refresh();
    } finally {
      configBusy = false;
      updatePresetButtons();
    }
  }

  function renderMissing() {
    const names = data.departments.filter(row => row.missingCurrentWeek).map(row => row.department);
    const strip = $("tracker-missing");
    strip.hidden = !names.length;
    strip.textContent = names.length ? `${data.globalLatestWeek} 미수신 부서 · ${names.join(", ")}` : "";
  }

  function statusBadge(status) {
    return element("span", STATUS[status] || status, `tracker-status tracker-tone-${status}`);
  }

  function renderKpis(values) {
    const choices = filters.mode === "radar" ? [KPI[0], ...RADAR_BUCKETS] : KPI;
    $("tracker-kpis").replaceChildren(...choices.map(([name, label]) => {
      const button = actionButton(`${label} ${values[name] || 0}`, () => {
        filters.kpi = name;
        rememberFilters();
        renderBoard();
        $("tracker-kpis").querySelector(`[data-kpi="${name}"]`)?.focus();
      }, `tracker-kpi tracker-tone-${name}`);
      button.dataset.kpi = name;
      button.setAttribute("aria-pressed", String(filters.kpi === name));
      return button;
    }));
  }

  async function updateItem(item, fields) {
    await post(`/items/${encodeURIComponent(item.id)}`, fields);
    await refresh();
  }

  async function deleteItem(item, fields = {}) {
    await post(`/items/${encodeURIComponent(item.id)}/delete`, fields);
    if (!fields.restore && filters.agendaIds.includes(item.id)) {
      filters.agendaIds = filters.agendaIds.filter(id => id !== item.id);
      rememberFilters();
    }
  }

  async function copyFollowup(items) {
    return copyFollowupIds(items.map(item => item.id));
  }

  async function copyFollowupIds(itemIds) {
    const { markdown } = await post("/followup-draft", { itemIds });
    await copyText(markdown);
  }

  function renderAgenda() {
    const host = $("tracker-agenda");
    host.hidden = !filters.agendaIds.length;
    host.replaceChildren();
    if (!host.hidden) {
      host.append(
        element("strong", `팔로업 안건 ${filters.agendaIds.length}건`),
        controlsButton("안건 복사", () => copyFollowupIds(filters.agendaIds)),
        actionButton("안건 비우기", () => {
          filters.agendaIds = [];
          rememberFilters();
          renderBoard();
        }),
      );
    }
  }

  function agendaButton(item) {
    const updateLabel = () => {
      const included = filters.agendaIds.includes(item.id);
      button.textContent = included ? "안건 빼기" : "안건 담기";
      button.setAttribute("aria-pressed", String(included));
    };
    const button = actionButton(null, () => {
      filters.agendaIds = filters.agendaIds.includes(item.id)
        ? filters.agendaIds.filter(id => id !== item.id) : [...filters.agendaIds, item.id];
      rememberFilters();
      updateLabel();
      renderAgenda();
    });
    updateLabel();
    return button;
  }

  function renderSelection(items) {
    const chosen = items.filter(item => selected.has(item.id));
    const host = $("tracker-selection");
    host.hidden = !chosen.length;
    host.replaceChildren();
    if (!chosen.length) return;
    const caption = element("strong", `${chosen.length}건 선택`);
    const clear = actionButton("선택 해제", () => {
      selected.clear();
      renderBoard();
    });
    host.append(caption, clear, controlsButton("팔로업 안건 복사", () => copyFollowup(chosen)));
    if (filters.deleted) return;
    if (chosen.length > 1) {
      const target = element("select");
      target.setAttribute("aria-label", "병합 후 남길 과제");
      for (const item of chosen) {
        const option = element("option", item.title);
        option.value = item.id;
        target.append(option);
      }
      if (chosen.some(item => item.id === mergeTarget)) target.value = mergeTarget;
      target.addEventListener("change", () => { mergeTarget = target.value; });
      const merge = controlsButton("선택 병합", async () => {
        const sourceIds = chosen.filter(item => item.id !== target.value).map(item => item.id);
        await post("/items/merge", {
          targetId: target.value,
          sourceIds,
        });
        filters.agendaIds = [...new Set(filters.agendaIds.map(id => sourceIds.includes(id) ? target.value : id))];
        rememberFilters();
        selected.clear();
        await refresh();
      }, "btn-secondary");
      host.append(target, merge);
    }
    host.append(controlsButton("선택 삭제", async () => {
      if (!window.confirm(`선택한 과제 ${chosen.length}건을 삭제할까요?`)) return;
      try {
        for (const item of chosen) {
          await deleteItem(item);
          selected.delete(item.id);
        }
      } finally {
        await refresh();
      }
    }));
  }

  function openMention(mention) {
    if (!mention) return;
    return openDocument(mention.sourcePath, "", mention.sourceSha256 || "", mention.evidenceQuote || "", false,
      { line: mention.lineStart });
  }

  function chatHandoff(item) {
    $("tracker-detail-dialog").close();
    const reports = item.mentions.map(mention => mention.sourcePath);
    const activity = (item.alibi?.hits || []).map(hit => hit.path);
    const paths = [...new Set([...reports, ...activity])].slice(-6);
    onChat(`${item.department}의 ‘${item.title}’ 과제를 심층 추적해 주세요. 주차별 진행, 마지막 약속, 후속 활동과 미확인 사항을 원문 근거와 함께 정리해 주세요.${paths.length ? ` 참고 문서 · ${paths.join(", ")}` : ""}`);
  }

  function departmentBadge(item) {
    const chain = item.handoffHistory || [];
    const label = chain.length > 1 ? chain.join(" → ") : item.department;
    const badge = element("span", label, "tracker-department-badge");
    if (chain.length > 1) badge.title = `부서 인계 · ${label}`;
    return badge;
  }

  function appendRiskDetails(host, item) {
    if (item.alibi?.status === "activity_detected") {
      const alibi = element("details", null, "tracker-alibi");
      alibi.append(element("summary", `일반 메일 활동 감지 ${item.alibi.count}건`));
      const hits = element("ul", null, "tracker-alibi-hits");
      for (const hit of item.alibi.hits) {
        const li = element("li");
        li.append(actionButton(`${hit.date} · ${hit.title || hit.path} ↗`, () => {
          openDocument(hit.path, "", "", hit.snippet);
        }, "tracker-link"));
        if (hit.snippet) li.append(element("p", hit.snippet, "doc-meta"));
        hits.append(li);
      }
      alibi.append(hits);
      host.append(alibi);
    } else if (item.alibi?.status === "silent") {
      host.append(statusBadge("silent_drop"));
    }
    if (item.copyPasteDiff) {
      const diff = item.copyPasteDiff;
      const snippet = element("div", null, "tracker-copy-diff");
      function line(week, text) {
        const row = element("div", null, "tracker-diff-row");
        row.append(element("strong", week), element("span", text, "tracker-diff-text"));
        row.title = text;
        return row;
      }
      snippet.append(line(diff.prevWeek, diff.prevText), line(diff.currWeek, diff.currText));
      snippet.setAttribute("aria-label", `이전 보고와 이번 보고 비교 · 유사도 ${Math.round(diff.similarity * 100)}%`);
      host.append(snippet);
    }
    if (item.dueSlipCount > 0) {
      const slip = element("span", `연기 ${item.dueSlipCount}회 (+${item.dueSlipDays}일)`, "tracker-slip");
      slip.title = (item.dueHistory || []).join(" → ");
      host.append(slip);
    }
  }

  function radarRow(item, weeks) {
    const row = element("article", null, "tracker-radar-row");
    const header = element("div", null, "tracker-radar-heading");
    header.append(actionButton(item.title, () => showDetail(item), "tracker-task-title"), sparkline(item, weeks));
    const meta = element("div", null, "tracker-radar-meta");
    meta.append(departmentBadge(item));
    if (item.owner) meta.append(element("span", item.owner));
    if (item.dueDate) meta.append(element("span", `기한 ${item.dueDate}`));
    const actions = element("div", null, "tracker-controls tracker-radar-actions");
    const mention = item.mentions.at(-1);
    actions.append(controlsButton("종결", () => updateItem(item, { manualStatus: "done" })),
      actionButton("원문 ↗", () => openMention(mention)), agendaButton(item),
      actionButton("문서 대화로 심층 추적 ↗", () => chatHandoff(item)));
    row.append(header, meta);
    appendRiskDetails(row, item);
    row.append(actions);
    return row;
  }

  function renderRadar(host, items) {
    const radar = element("div", null, "tracker-radar");
    const weeks = data.weeks.filter(week => !data.globalLatestWeek || week.week <= data.globalLatestWeek).slice(-8);
    for (const [status, label] of RADAR_BUCKETS) {
      if (filters.kpi !== "all" && filters.kpi !== status) continue;
      const rows = items.filter(item => item.status === status).sort((a, b) => Number(b.pinned) - Number(a.pinned));
      const bucket = element("section", null, "tracker-risk-bucket");
      bucket.dataset.status = status;
      const heading = element("h3", `${label} · ${rows.length}건`);
      bucket.append(heading);
      for (const item of rows) bucket.append(radarRow(item, weeks));
      if (!rows.length) bucket.append(element("p", "해당 과제가 없습니다.", "tracker-bucket-empty"));
      radar.append(bucket);
    }
    host.replaceChildren(radar);
  }

  function taskRow(item, axis, latestKey, visible) {
    const row = element("div", null, "tracker-row");
    const label = element("div", null, "tracker-task-label");
    const select = element("input");
    select.type = "checkbox";
    select.checked = selected.has(item.id);
    select.setAttribute("aria-label", `${item.title} 선택`);
    select.addEventListener("change", () => {
      if (select.checked) selected.add(item.id);
      else selected.delete(item.id);
      renderSelection(visible);
    });
    const pin = controlsButton(item.pinned ? "★" : "☆", () => updateItem(item, { pinned: !item.pinned }), "tracker-pin");
    pin.setAttribute("aria-label", `${item.title} 핀`);
    pin.setAttribute("aria-pressed", String(Boolean(item.pinned)));
    pin.disabled = Boolean(item.deletedAt);
    const title = actionButton(item.title, () => showDetail(item), "tracker-task-title");
    if (item.startedBeforeRange) title.title = "← 이전 시작";
    label.append(select, pin, title, statusBadge(item.status));
    if (item.handoffHistory?.length > 1) label.append(departmentBadge(item));
    if (!item.deletedAt) {
      if (item.status !== "done") label.append(controlsButton("완료", () => updateItem(item, { manualStatus: "done" })));
      label.append(controlsButton("삭제", async () => {
        await deleteItem(item);
        await refresh();
      }));
    }
    row.append(label, timeline(item, axis, latestKey, openMention));
    return row;
  }

  function renderBoard() {
    if (!data || lastMode !== filters.mode) return;
    const radar = filters.mode === "radar";
    const { kpi, groups, visible } = trackerView(data, { ...filters, deleted: !radar && filters.deleted });
    const visibleIds = new Set(visible.map(item => item.id));
    for (const id of selected) if (!visibleIds.has(id)) selected.delete(id);
    renderKpis(kpi);
    renderSelection(radar ? [] : visible);
    renderAgenda();
    const host = $("tracker-board");
    if (radar && data.config.sourceFolders.length) {
      renderRadar(host, visible);
      return;
    }
    if (!visible.length) {
      const message = data.config.sourceFolders.length
        ? "이 기간과 필터에 해당하는 과제가 없습니다."
        : "폴더 · 보고서 관리에서 주간 보고서 폴더를 선택하세요.";
      host.replaceChildren(element("p", message, "tracker-empty"));
      return;
    }

    const timeAxis = timelineAxis(data);
    const table = element("div", null, "tracker-table");
    table.dataset.density = timeAxis.monthly ? "month" : "week";
    const axis = element("div", null, "tracker-row tracker-axis");
    const dateHead = element("div", null, "tracker-axis-weeks");
    const globalLatestKey = timeAxis.key(data.globalLatestWeek, data.globalLatestDate);
    for (const week of timeAxis.cells) {
      const cell = element("span", week.week.replace("-", timeAxis.monthly ? "." : " "), "tracker-week");
      if (week.week === globalLatestKey) cell.classList.add("tracker-week-latest");
      cell.title = `${week.start} – ${week.end}`;
      dateHead.append(cell);
    }
    axis.append(element("strong", "과제", "tracker-task-label"), dateHead);
    table.append(axis);
    for (const [department, items] of groups) {
      const summary = data.departments.find(row => row.department === department);
      const latestWeek = summary?.latestWeek;
      const drops = items.filter(item => item.status === "silent_drop").length;
      const issues = items.filter(item => item.status !== "silent_drop" && isAttention(item.status)).length;
      const done = items.filter(item => item.status === "done").length;
      const autoCollapsed = !(drops || issues || summary?.missingCurrentWeek || filters.deleted);
      const isCollapsed = collapsed.get(department) ?? autoCollapsed;
      const group = element("section", null, "tracker-group");
      const heading = actionButton(null, () => {
        collapsed.set(department, !isCollapsed);
        renderBoard();
        const toggles = $("tracker-board").querySelectorAll(".tracker-department-toggle");
        [...toggles].find(toggle => toggle.dataset.department === department)?.focus();
      }, "tracker-department-toggle");
      heading.dataset.department = department;
      heading.setAttribute("aria-expanded", String(!isCollapsed));
      heading.append(element("span", isCollapsed ? "▸" : "▾"), element("strong", department));
      const inProgress = items.length - done - drops - issues - items.filter(item => item.status === "archived").length;
      if (inProgress) heading.append(element("span", `진행 ${inProgress}`, "tracker-group-pill tracker-tone-active"));
      if (done) heading.append(element("span", `완료 ${done}`, "tracker-group-pill tracker-tone-done"));
      if (drops) heading.append(element("span", `침묵 ${drops}`, "tracker-group-pill tracker-tone-silent_drop"));
      if (issues) heading.append(element("span", `이슈 ${issues}`, "tracker-group-pill tracker-tone-attention"));
      if (latestWeek) heading.append(element("small", latestWeek));
      group.append(heading);
      if (!isCollapsed) {
        const latestKey = timeAxis.key(latestWeek, summary?.latestDate);
        const rows = element("div");
        for (const item of items) rows.append(taskRow(item, timeAxis, latestKey, visible));
        group.append(rows);
      }
      table.append(group);
    }
    host.replaceChildren(table);
  }

  function render() {
    renderBadge();
    renderMode();
    renderDateControls();
    renderDepartments();
    renderDepartmentPresets();
    $("tracker-pinned").checked = filters.pinned;
    $("tracker-deleted").checked = filters.deleted;
    $("tracker-deleted").parentElement.hidden = filters.mode !== "timeline";
    renderMissing();
    renderBoard();
  }

  function formField(form, caption, kind, value) {
    const label = element("label", caption);
    const input = element(kind === "textarea" ? "textarea" : kind === "select" ? "select" : "input");
    if (kind === "select") {
      for (const [key, text] of [["", "자동 판정"], ["active", "진행"], ["done", "완료"], ["archived", "보류"]]) {
        const option = element("option", text);
        option.value = key;
        input.append(option);
      }
    } else if (kind !== "textarea") {
      input.type = kind;
    }
    input.value = value || "";
    label.append(input);
    form.append(label);
    return input;
  }

  function showDetail(item, open = true) {
    detailId = item.id;
    const dialog = $("tracker-detail-dialog");
    const host = $("tracker-detail-content");
    host.replaceChildren();
    $("tracker-detail-heading").textContent = item.title;
    const commands = element("div", null, "tracker-controls tracker-drawer-section");
    commands.append(statusBadge(item.status));
    commands.append(departmentBadge(item), actionButton("문서 대화로 심층 추적 ↗", () => chatHandoff(item)));
    host.append(commands);
    const risks = element("div", null, "tracker-detail-risks");
    appendRiskDetails(risks, item);
    if (risks.childElementCount) host.append(risks);

    if (item.deletedAt) {
      commands.append(controlsButton("복구", async () => {
        await deleteItem(item, { restore: true });
        dialog.close();
        await refresh();
      }));
      commands.append(controlsButton("영구 삭제", async () => {
        if (!window.confirm(`‘${item.title}’의 추출 기록을 영구 삭제할까요?`)) return;
        await deleteItem(item, { hard: true });
        dialog.close();
        await refresh();
      }));
    } else {
      const pin = controlsButton(item.pinned ? "★ 핀 해제" : "☆ 핀", async () => {
        await updateItem(item, { pinned: !item.pinned });
        reopenDetail();
      });
      pin.setAttribute("aria-pressed", String(Boolean(item.pinned)));
      commands.append(pin, agendaButton(item), controlsButton("팔로업 안건 복사", () => copyFollowup([item])));
      if (item.status !== "done") commands.append(controlsButton("종결", async () => {
        await updateItem(item, { manualStatus: "done" });
        reopenDetail();
      }));
      commands.append(controlsButton("보류", async () => {
        await updateItem(item, { manualStatus: "archived" });
        reopenDetail();
      }));
      commands.append(controlsButton("삭제", async () => {
        await deleteItem(item);
        dialog.close();
        await refresh();
      }));
      const form = element("form", null, "tracker-detail-form tracker-drawer-section");
      const title = formField(form, "제목", "text", item.title);
      const department = formField(form, "부서", "text", item.department);
      const owner = formField(form, "담당자", "text", item.owner);
      const due = formField(form, "기한", "date", item.dueDate);
      const note = formField(form, "메모", "textarea", item.note);
      const status = formField(form, "상태", "select", item.manualStatus);
      title.required = department.required = true;
      const submit = element("button", "변경 저장");
      submit.type = "submit";
      form.append(submit);
      form.addEventListener("submit", async event => {
        event.preventDefault();
        submit.disabled = true;
        try {
          const values = {
            title: title.value.trim(), department: department.value.trim(), owner: owner.value.trim(),
            dueDate: due.value, note: note.value, manualStatus: status.value || null,
          };
          const changes = Object.fromEntries(Object.entries(values).filter(([key, value]) => (
            value !== (item[key] ?? (key === "manualStatus" ? null : ""))
          )));
          if (!Object.keys(changes).length) return;
          await updateItem(item, changes);
          showToast("과제를 저장했습니다.");
          reopenDetail();
        } catch (error) { showFailure(error); }
        finally { submit.disabled = false; }
      });
      host.append(form);
    }

    const history = element("section", null, "tracker-drawer-section");
    history.append(element("h3", "주간 변천사"));
    if (!item.mentions.length) history.append(element("p", "표시할 보고서가 없습니다.", "doc-meta"));
    const entries = [...item.mentions].sort((a, b) => b.reportDate.localeCompare(a.reportDate));
    for (const mention of entries) {
      const entry = element("article", null, "tracker-history-entry");
      const header = element("div", null, "tracker-controls");
      header.append(element("strong", `${mention.reportWeek} · ${mention.reportDate}`), statusBadge(mention.analysisStatus));
      if (mention.department) header.append(element("span", mention.department, "tracker-department-badge"));
      entry.append(header, element("p", mention.summary));
      if (mention.nextAction) entry.append(element("p", `다음 약속 · ${mention.nextAction}`, "doc-meta"));
      if (mention.evidenceQuote) entry.append(element("blockquote", mention.evidenceQuote));
      const actions = element("div", null, "tracker-controls");
      actions.append(actionButton(mention.lineStart ? `원문 ${mention.lineStart}행 ↗` : "원문 열기 ↗", () => openMention(mention)));
      actions.append(controlsButton("보고서 제외", async () => {
        await post("/sources/exclude", { sourcePath: mention.sourcePath, excluded: true });
        await refresh();
        reopenDetail();
      }));
      entry.append(actions);
      history.append(entry);
    }
    host.append(history);
    if (open && !dialog.open) dialog.showModal();
  }

  function reopenDetail() {
    const item = data.items.find(row => row.id === detailId);
    if (item) showDetail(item, false);
    else $("tracker-detail-dialog").close();
  }

  function renderSources() {
    if (!data) return;
    const query = $("tracker-source-search").value.trim().toLocaleLowerCase("ko");
    const visible = data.sources.filter(source => (
      [source.sourcePath, source.subject, source.department].join(" ").toLocaleLowerCase("ko").includes(query)
    ));
    const host = $("tracker-source-list");
    host.replaceChildren();
    if (!visible.length) host.append(element("p", "표시할 보고서가 없습니다.", "doc-meta"));
    for (const source of visible.slice(0, sourceLimit)) {
      const entry = element("article", null, "tracker-source");
      entry.append(element("strong", source.subject || source.sourcePath));
      entry.append(element("p", [source.reportDate, source.department, SOURCE_STATUS[source.status]].filter(Boolean).join(" · "), "doc-meta"));
      entry.append(element("p", source.sourcePath, "doc-meta"));
      if (source.skippedCount) {
        const warning = element("details", null, "tracker-warning");
        warning.append(element("summary", `항목 ${source.skippedCount}건 격리`));
        const list = element("ul");
        for (const item of source.warnings || []) {
          list.append(element("li", typeof item === "string" ? item : item.message || item.reason));
        }
        warning.append(list);
        entry.append(warning);
      }
      const actions = element("div", null, "tracker-controls");
      const original = actionButton("원문 열기 ↗", () => openDocument(source.sourcePath));
      const reprocess = controlsButton("재추출", async () => {
        $("tracker-management-dialog").close();
        await startSync({ sourcePath: source.sourcePath });
      });
      original.disabled = source.status === "unavailable";
      reprocess.disabled = source.excluded || source.status === "unavailable" || Boolean(sync);
      actions.append(original, reprocess, controlsButton(source.excluded ? "제외 해제" : "제외", async () => {
        await post("/sources/exclude", { sourcePath: source.sourcePath, excluded: !source.excluded });
        await refresh();
      }));
      if (source.status !== "unprocessed") actions.append(controlsButton("추출 기록 제거", () => purge({ sourcePath: source.sourcePath })));
      entry.append(actions);
      host.append(entry);
    }
    if (visible.length > sourceLimit) {
      host.append(actionButton(`보고서 더 보기 · ${visible.length - sourceLimit}건`, () => {
        sourceLimit += 100;
        renderSources();
      }));
    }
  }

  function populateRulesForm() {
    if (!data?.config) return;
    $("tracker-subject-keywords").value = (data.config.subjectKeywords || []).join(", ");
    $("tracker-department-aliases").value = Object.entries(data.config.departmentAliases || {})
      .map(([alias, target]) => `${alias} = ${target}`)
      .join("\n");
    $("tracker-drop-weeks").value = String(data.config.dropWeeks ?? 1);
    $("tracker-stalled-weeks").value = String(data.config.stalledWeeks ?? 2);
  }

  async function openManagement() {
    const dialog = $("tracker-management-dialog");
    const folders = $("tracker-folder-list");
    const saveButton = $("tracker-folder-form").querySelector('button[type="submit"]');
    foldersLoaded = false;
    if (saveButton) saveButton.disabled = true;
    folders.replaceChildren(element("p", "폴더를 불러오는 중입니다.", "doc-meta"));
    if (!dialog.open) dialog.showModal();
    const root = state.workspaceRoot;
    const foldersPromise = get("/folders");
    if (!data) await refresh();
    if (!data) { foldersPromise.catch(() => {}); return; }
    populateRulesForm();
    renderSources();
    const result = await foldersPromise;
    if (root !== state.workspaceRoot || !dialog.open) return;
    const available = new Map(result.folders.map(folder => [folder.path, folder.fileCount]));
    for (const path of data.config.sourceFolders) if (!available.has(path)) available.set(path, null);
    folders.replaceChildren();
    if (!available.size) folders.append(element("p", "Outlook 폴더가 없습니다.", "doc-meta"));
    for (const [path, count] of available) {
      const { label, input } = checkRow(`${path} · ${count == null ? "폴더 없음" : `${count}건`}`, data.config.sourceFolders.includes(path));
      input.value = path;
      folders.append(label);
    }
    foldersLoaded = true;
    if (saveButton) saveButton.disabled = false;
  }

  async function startSync(payload) {
    if (sync) return;
    const run = { id: "", cancelling: false };
    sync = run;
    const host = $("tracker-progress");
    const bar = $("tracker-progress-bar");
    const label = $("tracker-progress-text");
    const cancel = $("tracker-cancel");
    const deckPanel = $("tracker-deck-panel");
    const deckSummary = $("tracker-deck-summary");
    $("tracker-sync-options").open = false;
    bar.removeAttribute("value");
    label.textContent = "보고서를 스캔하는 중입니다.";
    host.hidden = false;
    cancel.disabled = true;
    if (trackerDeck) {
      trackerDeck.beginRun({ parallelism: payload.parallelism || 4 });
      if (deckPanel) {
        deckPanel.hidden = false;
        deckPanel.open = true;
      }
      if (deckSummary) deckSummary.textContent = "추출 관제데크 · LangGraph DAG 실행 중…";
    }
    renderSources();
    try {
      const response = await fetch(API + "/sync/stream", {
        method: "POST",
        headers: {
          Accept: "text/event-stream",
          "Content-Type": "application/json",
          "X-Studio-Token": state.token,
        },
        body: JSON.stringify({ ...payload, expectedRoot: state.workspaceRoot }),
      });
      if (!response.ok || !response.body) {
        const error = await response.json().catch(() => ({}));
        throw new Error(error.error || `HTTP ${response.status}`);
      }
      let final;
      const stageNames = {
        scan_and_batch: "스캔·분류",
        verify_and_store: "근거 검증·원장 저장",
        embed_and_cluster: "임베딩·클러스터링",
        tie_break_links: "경계 유사도 판정",
        project_radar: "레이더 투영",
      };
      for await (const { eventType, payload: event } of readEvents(response)) {
        if (trackerDeck && ["start", "node_start", "node_end", "unit_started", "unit_done", "unit_failed", "done", "error"].includes(eventType)) {
          trackerDeck.handleEvent(eventType, event);
        }
        if (eventType === "start") {
          run.id = event.runId;
          cancel.disabled = !run.id;
        } else if (eventType === "node_start") {
          if (!run.cancelling && stageNames[event.node]) label.textContent = `${stageNames[event.node]} 중…`;
        } else if (eventType === "progress") {
          bar.max = Math.max(1, event.total);
          bar.value = event.completed;
          const path = event.sourcePath?.split("/").at(-1);
          const warnings = [event.failed && `실패 ${event.failed}`, event.skippedCount && `격리 ${event.skippedCount}`].filter(Boolean);
          if (!run.cancelling) label.textContent = [`${event.completed}/${event.total}건`, path, ...warnings].filter(Boolean).join(" · ");
        } else if (eventType === "done") {
          final = event;
        } else if (eventType === "error") {
          throw new Error(event.error || event.message || "보고서 동기화가 실패했습니다.");
        }
      }
      if (!final) throw new Error("동기화가 끝나기 전에 연결이 종료됐습니다.");
      const failures = final.failures?.length || 0;
      const usage = final.llmUsage;
      const cacheNote = usage?.promptTokens > 0 && usage.cachedTokens > 0
        ? ` · 캐시 히트 ${Math.round((usage.cacheHitRate || 0) * 100)}%` : "";
      const summaryParts = [
        `동기화 ${final.cancelled ? "취소" : "완료"}`,
        `${final.completed}건 처리`,
        final.batches ? `${final.batches}배치` : "",
        final.emptySkipped ? `빈 스킵 ${final.emptySkipped}건` : "",
        failures ? `실패 ${failures}건` : "",
      ].filter(Boolean).join(" · ") + cacheNote;
      if (deckSummary) deckSummary.textContent = `추출 관제데크 · ${summaryParts}`;
      showToast(summaryParts);
      run.failures = final.failures;
    } finally {
      sync = null;
      host.hidden = true;
      cancel.disabled = true;
      await refresh();
      if (run.failures?.length) notice(run.failures.slice(0, 5).map(failure => `${failure.sourcePath} · ${failure.error}`).join("\n"), "error");
    }
  }

  async function cancelSync() {
    const run = sync;
    if (!run?.id || run.cancelling) return;
    run.cancelling = true;
    $("tracker-cancel").disabled = true;
    $("tracker-progress-text").textContent = "현재 보고서 작업을 취소하는 중입니다.";
    try {
      await post("/sync/cancel", { runId: run.id });
    } catch (error) {
      if (sync === run) {
        run.cancelling = false;
        $("tracker-cancel").disabled = false;
        throw error;
      }
    }
  }

  function fieldsForDates(fromId, toId) {
    const dateFrom = $(fromId).value;
    const dateTo = $(toId).value;
    if (dateFrom && dateTo && dateFrom > dateTo) throw new Error("시작일은 종료일보다 늦을 수 없습니다.");
    return { ...(dateFrom ? { dateFrom } : {}), ...(dateTo ? { dateTo } : {}) };
  }

  async function purge(payload) {
    const message = payload.sourcePath ? "이 보고서의 추출 기록을 제거할까요?" :
      payload.resetAll ? "트래커의 전체 기록을 초기화할까요?" : "선택 기간의 추출 기록을 초기화할까요?";
    if (!window.confirm(message)) return;
    await post("/purge", payload);
    selected.clear();
    if (payload.resetAll) {
      filters.agendaIds = [];
      rememberFilters();
    }
    await refresh();
    showToast("추출 기록을 초기화했습니다.");
  }

  async function refreshDepartments() {
    const button = $("tracker-departments-refresh");
    if (button.disabled) return;
    button.disabled = true;
    try {
      const result = await post("/departments/refresh", {});
      await refresh();
      const updated = Number(result?.updatedSources) || 0;
      const checked = Number(result?.checkedSources) || 0;
      showToast(
        updated > 0
          ? `부서 재판별 완료 · ${updated}/${checked}건 갱신`
          : `부서 재판별 완료 · 변경 없음 (${checked}건 확인)`,
      );
    } finally {
      button.disabled = false;
    }
  }

  function bindEvents() {
    const bind = (id, event, handler) => $(id).addEventListener(event, listener => {
      if (event === "submit") listener.preventDefault();
      Promise.resolve().then(() => handler(listener)).catch(showFailure);
    });

    for (const button of $("tracker-modes").children) {
      button.addEventListener("click", () => {
        if (!filters || filters.mode === button.dataset.mode) return;
        filters.mode = button.dataset.mode;
        filters.kpi = "all";
        rememberFilters();
        renderMode();
        $("tracker-selection").hidden = true;
        $("tracker-board").replaceChildren(element("p", "보고서를 불러오는 중입니다.", "tracker-empty"));
        void refresh();
      });
    }

    for (const button of $("tracker-presets").children) {
      button.addEventListener("click", () => {
        Object.assign(filters, { preset: button.dataset.preset, from: "", to: "" });
        rememberFilters();
        void refresh();
      });
    }

    bind("tracker-range-form", "submit", () => {
      const range = fieldsForDates("tracker-from", "tracker-to");
      filters.from = range.dateFrom || "";
      filters.to = range.dateTo || "";
      rememberFilters();
      return refresh();
    });
    for (const [id, field] of [["tracker-pinned", "pinned"], ["tracker-deleted", "deleted"]]) {
      bind(id, "change", () => {
        filters[field] = $(id).checked;
        rememberFilters();
        if (data) renderBoard();
      });
    }
    bind("tracker-department-search", "input", () => data && renderDepartments());
    bind("tracker-department-all", "click", () => data && chooseDepartments(null));
    bind("tracker-department-none", "click", () => data && chooseDepartments([]));
    bind("tracker-department-issues", "click", () => data && chooseDepartments(data.departments.filter(row => {
      return departmentCounts(row).issues;
    }).map(row => row.department)));
    bind("tracker-department-presets", "change", updatePresetButtons);
    bind("tracker-preset-load", "click", () => {
      const preset = data.config.departmentPresets.find(row => row.name === $("tracker-department-presets").value);
      if (preset) chooseDepartments(preset.departments);
    });
    bind("tracker-preset-delete", "click", () => saveConfig({
      departmentPresets: data.config.departmentPresets.filter(row => row.name !== $("tracker-department-presets").value),
    }));
    bind("tracker-preset-form", "submit", async () => {
      if (!data) return;
      const input = $("tracker-preset-name");
      const name = input.value.trim();
      if (!name) return;
      const previous = data.config.departmentPresets.filter(row => row.name !== name);
      const departments = filters.departments ?? data.departments.map(row => row.department);
      await saveConfig({ departmentPresets: [...previous, { name, departments }], visibleDepartments: filters.departments });
      input.value = "";
      $("tracker-department-presets").value = name;
      updatePresetButtons();
    });
    bind("tracker-manage", "click", openManagement);
    bind("tracker-management-close", "click", () => $("tracker-management-dialog").close());
    bind("tracker-detail-close", "click", () => $("tracker-detail-dialog").close());
    bind("tracker-folder-form", "submit", () => {
      if (!data || !foldersLoaded) return;
      const folders = [...$("tracker-folder-list").querySelectorAll("input:checked")].map(input => input.value);
      return saveConfig({ sourceFolders: folders });
    });
    bind("tracker-rules-form", "submit", async () => {
      if (!data) return;
      const subjectKeywords = [...new Set(
        $("tracker-subject-keywords").value.split(/[\n,]+/).map(part => part.trim()).filter(Boolean),
      )];
      const departmentAliases = {};
      for (const rawLine of $("tracker-department-aliases").value.split(/\r?\n/)) {
        const line = rawLine.trim();
        if (!line) continue;
        const match = line.match(/^(.+?)\s*(?:=|->|→)\s*(.+)$/);
        if (!match) {
          throw new Error(`부서 별칭 형식이 올바르지 않습니다: "${line}" (예: 생산기술 = 공정기술팀)`);
        }
        const alias = match[1].trim();
        const target = match[2].trim();
        if (!alias || !target) {
          throw new Error(`부서 별칭과 정규 부서명을 모두 입력하세요: "${line}"`);
        }
        departmentAliases[alias] = target;
      }
      const dropWeeks = Number($("tracker-drop-weeks").value);
      const stalledWeeks = Number($("tracker-stalled-weeks").value);
      if (!Number.isInteger(dropWeeks) || dropWeeks < 1 || dropWeeks > 12) {
        throw new Error("완전 침묵 기준(주)은 1~12 사이의 정수여야 합니다.");
      }
      if (!Number.isInteger(stalledWeeks) || stalledWeeks < 2 || stalledWeeks > 12) {
        throw new Error("정체·복붙 기준(주)은 2~12 사이의 정수여야 합니다.");
      }
      await saveConfig({ subjectKeywords, departmentAliases, dropWeeks, stalledWeeks });
      populateRulesForm();
      showToast("추적 규칙을 저장했습니다.");
    });
    bind("tracker-departments-refresh", "click", refreshDepartments);
    bind("tracker-source-search", "input", () => {
      sourceLimit = 100;
      if (data) renderSources();
    });
    bind("tracker-sync-form", "submit", () => {
      if (!data?.config.sourceFolders.length) throw new Error("수집 폴더를 먼저 지정하세요.");
      const parallelEl = $("tracker-parallelism");
      const parallelism = parallelEl ? Number(parallelEl.value) || 4 : 4;
      return startSync({
        ...fieldsForDates("tracker-sync-from", "tracker-sync-to"),
        forceReprocess: $("tracker-force").checked,
        parallelism,
      });
    });
    bind("tracker-cancel", "click", cancelSync);
    bind("tracker-purge-form", "submit", () => {
      const dates = fieldsForDates("tracker-purge-from", "tracker-purge-to");
      if (!dates.dateFrom && !dates.dateTo) throw new Error("초기화할 기간을 입력하세요.");
      return purge(dates);
    });
    bind("tracker-reset", "click", () => purge({ resetAll: true }));
    for (const id of ["tracker-department-options", "tracker-sync-options"]) {
      $(id).addEventListener("keydown", event => {
        if (event.key === "Escape" && $(id).open) {
          $(id).open = false;
          $(id).firstElementChild.focus();
        }
      });
    }
  }

  return { bindEvents, refresh, setAvailable };
}
