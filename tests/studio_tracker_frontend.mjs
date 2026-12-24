import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { createTrackerController } from "../studio/web/tracker.js";

const web = new URL("../studio/web/", import.meta.url);
const html = await readFile(new URL("index.html", web), "utf8");
const forbidden = /\b(?:innerHTML|outerHTML)\b|\.style\s*\.|\bstyle\s*=|setAttribute\s*\(\s*["'`]style["'`]/i;
for (const file of ["index.html", ...(await readdir(web)).filter(name => name.endsWith(".js"))]) {
  assert.doesNotMatch(await readFile(new URL(file, web), "utf8"), forbidden, file);
}
assert.doesNotMatch(html, /<script\b(?![^>]*\bsrc=)[^>]*>/i);
assert.doesNotMatch(html, /<style\b|\son[a-z]+\s*=/i);

class Node {
  constructor(tag, textContent = "", className = "") {
    Object.assign(this, {
      tag, textContent: textContent ?? "", className, children: [], attributes: new Map(),
      handlers: new Map(), dataset: {}, value: "", checked: false, hidden: false, open: false,
    });
    this.classList = {
      add: (...tokens) => { this.className = [...new Set([...this.classes, ...tokens])].join(" "); },
      remove: (...tokens) => { this.className = this.classes.filter(token => !tokens.includes(token)).join(" "); },
      contains: token => this.classes.includes(token),
      toggle: (token, add = !this.classes.includes(token)) => {
        this.classList[add ? "add" : "remove"](token);
        return add;
      },
    };
  }

  get classes() { return this.className.split(/\s+/).filter(Boolean); }
  get childElementCount() { return this.children.length; }
  get firstElementChild() { return this.children[0]; }
  get nextSibling() {
    if (!this.parentElement) return null;
    const i = this.parentElement.children.indexOf(this);
    return i >= 0 ? this.parentElement.children[i + 1] ?? null : null;
  }
  remove() {
    if (!this.parentElement) return;
    const i = this.parentElement.children.indexOf(this);
    if (i >= 0) this.parentElement.children.splice(i, 1);
    this.parentElement = null;
  }
  insertBefore(node, ref) {
    node.remove?.();
    node.parentElement = this;
    const i = ref ? this.children.indexOf(ref) : -1;
    if (i >= 0) this.children.splice(i, 0, node);
    else this.children.push(node);
    return node;
  }
  append(...nodes) {
    for (const node of nodes.flatMap(node => node.tag === "fragment" ? node.children : [node])) {
      node.parentElement = this;
      this.children.push(node);
      if (this.tag === "select" && this.children.length === 1) this.value = node.value;
    }
  }
  replaceChildren(...nodes) {
    this.children = [];
    this.textContent = "";
    this.append(...nodes);
  }
  setAttribute(key, value) {
    this.attributes.set(key, String(value));
    if (key === "class") this.className = String(value);
    if (key.startsWith("data-")) this.dataset[key.slice(5)] = String(value);
  }
  getAttribute(key) { return this.attributes.get(key) ?? null; }
  removeAttribute(key) { this.attributes.delete(key); }
  addEventListener(type, callback) {
    if (!this.handlers.has(type)) this.handlers.set(type, []);
    this.handlers.get(type).push(callback);
  }
  async fire(type, extras = {}) {
    for (const handler of this.handlers.get(type) || []) {
      await handler({ target: this, currentTarget: this, preventDefault() {}, ...extras });
    }
    await new Promise(resolve => setImmediate(resolve));
  }
  click() { return this.fire("click"); }
  focus() { document.activeElement = this; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  matches(selector) {
    if (selector.includes(",")) return selector.split(",").some(part => this.matches(part.trim()));
    const attrMatch = selector.match(/\[([a-z-]+)(?:="([^"]*)")?\]/i);
    if (attrMatch) {
      const [, name, value] = attrMatch;
      const actual = name.startsWith("data-") ? this.dataset[name.slice(5)] : this.getAttribute(name);
      if (actual == null || (value !== undefined && value !== actual)) return false;
      selector = selector.replace(attrMatch[0], "");
    }
    if (selector.endsWith(":checked")) return this.checked && this.matches(selector.slice(0, -8));
    if (selector.startsWith(".")) return this.classes.includes(selector.slice(1));
    return !selector || this.tag === selector;
  }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
}

const element = (...args) => new Node(...args);
globalThis.document = {
  createElement: element,
  createDocumentFragment: () => element("fragment"),
  createElementNS: (namespaceURI, tag) => Object.assign(element(tag), { namespaceURI }),
};
const byId = new Map();
for (const [, tag, id, attrs] of html.matchAll(/<([a-z]+)\b[^<>]*\bid="((?:view-|tab-)?tracker[^"]*)"([^<>]*)>/gi)) {
  const node = element(tag);
  node.hidden = /\bhidden\b/.test(attrs);
  node.type = attrs.match(/\btype="([^"]+)"/)?.[1];
  byId.set(id, node);
}
const $ = id => {
  assert.ok(byId.has(id), `Missing tracker element #${id}`);
  return byId.get(id);
};
for (const [parent, key] of [["tracker-modes", "mode"], ["tracker-presets", "preset"]]) {
  const markup = html.split(`id="${parent}"`)[1].split("</div>")[0];
  for (const [, value, label] of markup.matchAll(new RegExp(`<button[^>]*data-${key}="([^"]+)"[^>]*>([^<]+)</button>`, "g"))) {
    const button = element("button", label);
    button.dataset[key] = value;
    $(parent).append(button);
  }
}
element("label").append($("tracker-deleted"));
$("tracker-department-options").append($("tracker-department-label"));
$("tracker-sync-options").append($("tracker-sync-label"));
const local = new Map();
globalThis.localStorage = {
  getItem: key => local.get(key) ?? null,
  setItem: (key, value) => local.set(key, value),
};
globalThis.window = { confirm: () => true };

const reports = [
  { reportWeek: "2026-W48", reportDate: "2026-11-26", sourcePath: "raw/outlook/weekly/old.md",
    lineStart: 9, analysisStatus: "in_progress", summary: "부품 준비 중", nextAction: "재고 확인", evidenceQuote: "부품 준비 중" },
  { reportWeek: "2026-W50", reportDate: "2026-12-10", sourcePath: "raw/outlook/weekly/recent.md",
    lineStart: 21, analysisStatus: "blocked", summary: "부품 준비 중", nextAction: "재고 재확인", evidenceQuote: "부품 준비 중" },
];
function item(id, title, department, status, patch = {}) {
  return {
    id, title, department, status, note: "", owner: "담당자", pinned: false, dueDate: "", manualStatus: null,
    deletedAt: null, firstSeenWeek: "2026-W48", firstSeenDate: "2026-11-26", lastSeenWeek: "2026-W50",
    lastSeenDate: "2026-12-10", tailWeek: "2026-W51", mentions: reports, ...patch,
  };
}
const email = "raw/outlook/inbox/alibi.md";
const dropTitle = "패키지 수율 <검토>";
let items = [
  item("s", dropTitle, "품질", "silent_drop", {
    handoffHistory: ["검증", "품질"], missedWeeks: ["2026-W51"],
    alibi: { status: "activity_detected", count: 1, hits: [
      { path: email, date: "2026-12-14", title: "수율 회신", snippet: "별도 메일 회신" },
    ] },
  }),
  item("c", "복붙 사례", "품질", "copy_paste_stalled", {
    copyPasteDiff: { prevWeek: "2026-W49", currWeek: "2026-W50", prevText: "부품 준비 중", currText: "부품 준비 중 / 확인", similarity: .94 },
  }),
  item("d", "연기 사례", "설비", "due_date_slipped", { dueSlipCount: 2, dueSlipDays: 14, dueHistory: ["2026-12-04", "2026-12-11", "2026-12-18"] }),
  item("n", "분석 예정", "설비", "not_analyzed"),
  item("t", "정체 사례", "설비", "stalled"),
  item("a", "정상 진행", "연구", "active"),
  item("f", "완료 사례", "연구", "done"),
  item("b", "보류 사례", "연구", "archived"),
];
const departments = [
  { department: "품질", latestWeek: "2026-W51", missingCurrentWeek: false, counts: { silent_drop: 1, copy_paste_stalled: 1 } },
  { department: "설비", latestWeek: "2026-W51", missingCurrentWeek: false, counts: { due_date_slipped: 1, not_analyzed: 1, stalled: 1 } },
  { department: "연구", latestWeek: "2026-W51", missingCurrentWeek: false, counts: { active: 1, done: 1, archived: 1 } },
  { department: "법무", latestWeek: "2026-W50", missingCurrentWeek: true, counts: {} },
];
const latest = { globalLatestWeek: "2026-W51", globalLatestDate: "2026-12-17" };
let config = {
  sourceFolders: ["raw/outlook/weekly"],
  visibleDepartments: null,
  departmentPresets: [{ name: "설비 프리셋", departments: ["설비"] }],
};
const source = {
  sourcePath: reports[1].sourcePath, subject: "품질 주간 보고", department: "품질", status: "processed",
  reportDate: "2026-12-10", skippedCount: 1, warnings: ["원문에서 근거를 찾을 수 없음"],
};
const requests = [];
const posts = [];
const opened = [];
const chats = [];
const copied = [];
const errors = [];
const streamCalls = [];
const state = { workspaceRoot: "/workspace/tracker", token: "test-token" };

const controller = createTrackerController({
  $, state, element,
  actionButton: (label, callback, classes) => {
    const button = element("button", label, classes);
    button.addEventListener("click", callback);
    return button;
  },
  apiGet: async (path, _timeout, headers) => {
    const url = new URL(path, "https://studio.invalid");
    assert.equal(url.searchParams.get("expectedRoot"), state.workspaceRoot);
    assert.equal(headers["X-Studio-Token"], state.token);
    if (url.pathname.endsWith("/folders")) return { folders: [{ path: config.sourceFolders[0], fileCount: 2 }] };
    if (url.pathname.endsWith("/alibis")) {
      const requested = (url.searchParams.get("ids") || "").split(",").filter(Boolean);
      return {
        revision: 1,
        alibis: Object.fromEntries(requested.map(id => [id, { status: "silent", count: 0, hits: [] }])),
      };
    }
    assert.equal(url.pathname, "/api/v2/tracker/state");
    assert.equal(url.searchParams.get("includeAlibi"), "false");
    const params = url.searchParams;
    requests.push(params);
    const from = params.get("from") || (params.get("preset") === "all" ? "2026-07-01" : "2026-11-23");
    const to = params.get("to") || "2026-12-17";
    const weeks = [
      { week: "2026-W48", start: "2026-11-23", end: "2026-11-29" },
      { week: "2026-W49", start: "2026-11-30", end: "2026-12-06" },
      { week: "2026-W50", start: "2026-12-07", end: "2026-12-13" },
      { week: "2026-W51", start: "2026-12-14", end: "2026-12-20" },
    ].filter(week => week.end >= from && week.start <= to);
    return {
      config, items: items.map(row => ({ ...row, startedBeforeRange: row.firstSeenDate < from })),
      departments, sources: [source], unprocessedSources: 1, range: {
        from, to, density: params.get("preset") === "all" && !params.get("from") ? "month" : "week",
      }, weeks, ...latest,
    };
  },
  apiPost: async (path, body) => {
    posts.push({ path, body });
    if (path.endsWith("/config")) {
      config = { ...config, ...body };
      return { ok: true, body: { config } };
    }
    if (path.endsWith("/followup-draft")) {
      return { ok: true, body: { markdown: "# 주간 팔로업 안건\n- [ ] 패키지 수율" } };
    }
    if (path.endsWith("/departments/refresh")) {
      return { ok: true, body: { ok: true, checkedSources: 3, updatedSources: 1, updatedPaths: [source.sourcePath] } };
    }
    if (path.endsWith("/sources/exclude")) {
      source.excluded = body.excluded;
      source.status = body.excluded ? "excluded" : "processed";
    }
    if (path === "/api/v2/tracker/items/s") {
      items = items.map(row => row.id === "s" ? { ...row, ...body,
        status: body.manualStatus === "done" ? "done" : row.status } : row);
    }
    if (path.endsWith("/purge") && !body.resetAll) items = items.filter(row => row.id !== "s");
    return { ok: true, body: {} };
  },
  readEvents: async function* () {
    yield { eventType: "start", payload: { runId: "run-1" } };
    yield { eventType: "progress", payload: { completed: 1, total: 2, sourcePath: source.sourcePath } };
    assert.equal($("tracker-progress-bar").value, 1);
    await $("tracker-cancel").click();
    yield { eventType: "done", payload: { completed: 1, cancelled: true } };
  },
  showToast: (message, mode) => { if (mode === "error") errors.push(message); },
  openDocument: (path, ...args) => opened.push({ path, args }),
  copyText: markdown => copied.push(markdown),
  onChat: query => chats.push(query),
});
globalThis.fetch = async (path, options) => {
  streamCalls.push({ path, options });
  return { ok: true, body: {} };
};

const contents = node => [node.textContent, ...node.children.map(contents)].join(" ");
const buttons = (host, pattern) => host.querySelectorAll("button").filter(node => pattern.test(contents(node).trim()));
const findButton = (host, pattern) => {
  const button = buttons(host, pattern)[0];
  assert.ok(button, `Missing ${pattern} in ${contents(host)}`);
  return button;
};
const change = async (id, value, event = "change") => {
  $(id).value = value;
  await $(id).fire(event);
};
const board = $("tracker-board");
const timelineToggle = $("tracker-modes").children.find(node => node.dataset.mode === "timeline");
const radarToggle = $("tracker-modes").children.find(node => node.dataset.mode === "radar");

controller.bindEvents();
controller.setAvailable(false);
await controller.refresh();
assert.equal(requests.length, 0);
assert.equal($("tab-tracker").hidden, true);
controller.setAvailable(true);
await controller.refresh();
assert.deepEqual(errors, []);
assert.equal($("tracker-notice").textContent, "");
assert.equal(requests[0].get("preset"), "all");
assert.equal(radarToggle.getAttribute("aria-pressed"), "true");
assert.equal($("tracker-date-filters").hidden, true);
assert.match(contents($("tracker-missing")), /2026-W51 미수신 부서.*법무/);
const kpis = $("tracker-kpis");
const allKpi = () => kpis.querySelector('[data-kpi="all"]');
assert.equal(allKpi().textContent, "전체 5");
assert.equal(board.querySelectorAll(".tracker-radar").length, 1);
assert.equal(board.querySelectorAll(".tracker-table").length, 0);
const buckets = board.querySelectorAll(".tracker-risk-bucket");
assert.deepEqual(buckets.map(node => node.dataset.status), ["silent_drop", "overdue", "copy_paste_stalled", "due_date_slipped", "not_analyzed", "stalled"]);
assert.equal(allKpi().textContent, `전체 ${board.querySelectorAll(".tracker-radar-row").length}`);
for (const [node, label] of buckets.map((node, index) => [node, ["완전 침묵", "기한 초과", "복붙 헛바퀴", "기한 연기", "미분석", "정체"][index]])) {
  assert.ok(contents(node).includes(label));
  if (node.dataset.status === "overdue") continue;
  const sparkline = node.querySelector(".tracker-sparkline");
  assert.equal(sparkline.namespaceURI, "http://www.w3.org/2000/svg");
  assert.ok(sparkline.querySelectorAll("circle").length);
}
const drop = buckets[0].querySelector(".tracker-radar-row");
assert.ok(contents(drop).includes(dropTitle));
assert.match(contents(drop), /검증\s*→\s*품질/);
assert.ok(drop.querySelector(".tracker-spark-miss"));
assert.ok(drop.querySelector(".tracker-spark-empty"));
assert.match(contents(drop), /일반 메일 활동 감지\s*1건/);
await findButton(drop, /수율 회신/).click();
assert.equal(opened.at(-1).path, email);
await findButton(drop, /^원문/).click();
assert.equal(opened.at(-1).path, reports[1].sourcePath);
assert.deepEqual(opened.at(-1).args.at(-1), { line: 21 });
await findButton(drop, /문서 대화로 심층 추적/).click();
assert.match(chats.at(-1), /패키지 수율.*심층 추적/);
assert.ok(chats.at(-1).includes(email));
assert.ok(chats.at(-1).includes(reports[1].sourcePath));
await findButton(drop, /안건 담기/).click();
await findButton($("tracker-agenda"), /복사/).click();
assert.deepEqual(posts.at(-1), { path: "/api/v2/tracker/followup-draft", body: { itemIds: ["s"] } });
assert.match(copied.at(-1), /팔로업 안건/);
assert.match(contents(buckets[2].querySelector(".tracker-copy-diff")), /W49.*부품 준비 중.*W50.*부품 준비 중/);
assert.match(contents(buckets[3].querySelector(".tracker-slip")), /연기 2회 \(\+14(?:일|d)\)/);
await kpis.querySelector('[data-kpi="stalled"]').click();
assert.deepEqual(board.querySelectorAll(".tracker-risk-bucket").map(node => node.dataset.status), ["stalled"]);
assert.match(contents(board), /정체 사례/);
await allKpi().click();
assert.equal(board.querySelectorAll(".tracker-radar-row").length, 5);

await timelineToggle.click();
assert.deepEqual(errors, []);
assert.equal(timelineToggle.getAttribute("aria-pressed"), "true");
assert.equal(allKpi().textContent, "전체 8");
assert.equal($("tracker-date-filters").hidden, false);
assert.equal(requests.at(-1).get("preset"), "8w");
assert.ok(board.querySelector(".tracker-table"));
assert.equal(board.querySelector(".tracker-radar"), null);
assert.match($("tracker-density").textContent, /주 단위/);
const departmentToggle = name => board.querySelectorAll(".tracker-department-toggle").find(node => node.dataset.department === name);
assert.equal(departmentToggle("연구").getAttribute("aria-expanded"), "false");
assert.equal(departmentToggle("품질").getAttribute("aria-expanded"), "true");
assert.equal(departmentToggle("설비").getAttribute("aria-expanded"), "true");
await departmentToggle("연구").click();
assert.equal(departmentToggle("연구").getAttribute("aria-expanded"), "true");
assert.match(contents(board), /정상 진행/);
await board.querySelector(".tracker-pulse").click();
assert.equal(opened.at(-1).path, reports[0].sourcePath);

await $("tracker-presets").children.find(node => node.dataset.preset === "all").click();
assert.equal(requests.at(-1).get("preset"), "all");
assert.match($("tracker-density").textContent, /월 단위/);
assert.ok(board.querySelectorAll(".tracker-week").some(node => contents(node).includes("2026.11")));
assert.equal($("tracker-from").type, "date");
assert.equal($("tracker-to").type, "date");
$("tracker-from").value = "2026-12-07";
$("tracker-to").value = "2026-12-17";
await $("tracker-range-form").fire("submit");
assert.equal(requests.at(-1).get("from"), "2026-12-07");
assert.equal(requests.at(-1).get("to"), "2026-12-17");
assert.match(contents(board.querySelector(".tracker-cap")), /← 이전 시작/);

const depList = $("tracker-department-list");
const selected = () => depList.children.filter(node => node.children[0].checked)
  .map(node => node.children[1].textContent);
assert.deepEqual(selected(), ["품질", "설비", "연구", "법무"]);
assert.match(contents(depList.children[0]), /품질.*침묵 1.*정체 1/);
await change("tracker-department-search", "품질", "input");
assert.equal(depList.children.length, 1);
depList.children[0].children[0].checked = false;
await depList.children[0].children[0].fire("change");
assert.equal(departmentToggle("품질"), undefined);
await change("tracker-department-search", "", "input");
await $("tracker-department-issues").click();
assert.deepEqual(selected(), ["품질", "설비"]);
$("tracker-preset-name").value = "월요일";
await $("tracker-preset-form").fire("submit");
assert.deepEqual(posts.at(-1).body.departmentPresets.at(-1), { name: "월요일", departments: ["품질", "설비"] });
await $("tracker-department-none").click();
assert.deepEqual(selected(), []);
await $("tracker-department-all").click();
assert.deepEqual(selected(), ["품질", "설비", "연구", "법무"]);
await change("tracker-department-presets", "설비 프리셋");
await $("tracker-preset-load").click();
assert.deepEqual(selected(), ["설비"]);
controller.setAvailable(false);
controller.setAvailable(true);
await controller.refresh();
assert.equal(timelineToggle.getAttribute("aria-pressed"), "true");
assert.equal(requests.at(-1).get("from"), "2026-12-07");
assert.deepEqual(selected(), ["설비"]);

await $("tracker-manage").click();
assert.equal($("tracker-management-dialog").open, true);
const sourceList = $("tracker-source-list");
assert.match(contents(sourceList), /품질 주간 보고/);
assert.match(contents(sourceList), /1건/);
await findButton(sourceList, /^제외$/).click();
assert.deepEqual(posts.at(-1).body, { sourcePath: source.sourcePath, excluded: true });
await findButton(sourceList, /제외 해제/).click();
assert.equal(posts.at(-1).body.excluded, false);
await $("tracker-management-close").click();

$("tracker-sync-from").value = "2026-11-01";
$("tracker-sync-to").value = "2026-12-17";
$("tracker-force").checked = true;
await $("tracker-sync-form").fire("submit");
assert.equal(streamCalls.length, 1);
assert.equal(streamCalls[0].path, "/api/v2/tracker/sync/stream");
assert.equal(streamCalls[0].options.method, "POST");
assert.equal(streamCalls[0].options.headers["X-Studio-Token"], state.token);
assert.deepEqual(JSON.parse(streamCalls[0].options.body), {
  dateFrom: "2026-11-01", dateTo: "2026-12-17", forceReprocess: true, parallelism: 4, expectedRoot: state.workspaceRoot,
});
assert.deepEqual(posts.at(-1), { path: "/api/v2/tracker/sync/cancel", body: { runId: "run-1" } });
await new Promise(resolve => setImmediate(resolve));
assert.equal($("tracker-progress").hidden, true);

await radarToggle.click();
await $("tracker-department-all").click();
await findButton(board.querySelector(".tracker-radar-row"), /^종결$/).click();
assert.deepEqual(posts.at(-1), { path: "/api/v2/tracker/items/s", body: { manualStatus: "done" } });
assert.ok(!contents(board).includes(dropTitle));

const slipped = board.querySelector('[data-status="due_date_slipped"]');
await findButton(slipped, /안건 담기/).click();
assert.match(contents($("tracker-agenda")), /팔로업 안건 2건/);
await kpis.querySelector('[data-kpi="copy_paste_stalled"]').click();
assert.ok(!contents(board).includes("연기 사례"));
$("tracker-purge-from").value = "2026-12-10";
await $("tracker-purge-form").fire("submit");
assert.deepEqual(posts.at(-1), { path: "/api/v2/tracker/purge", body: { dateFrom: "2026-12-10" } });
assert.match(contents($("tracker-agenda")), /팔로업 안건 1건/);
assert.deepEqual(JSON.parse(local.get(`doctology.v2.tracker.${state.workspaceRoot}`)).agendaIds, ["d"]);
await findButton($("tracker-agenda"), /복사/).click();
assert.deepEqual(posts.at(-1), { path: "/api/v2/tracker/followup-draft", body: { itemIds: ["d"] } });

const decemberReport = { ...reports[1], reportDate: "2026-12-02", reportWeek: "2026-W49" };
items = [
  item("cross", "월 경계를 넘긴 과제", "품질", "silent_drop", {
    lastSeenWeek: "2026-W48", lastSeenDate: "2026-11-26", mentions: [reports[0]],
    tailWeek: "2026-W49", tailDate: "2026-12-04",
  }),
  item("same", "같은 달의 후속 날짜", "품질", "silent_drop", {
    lastSeenWeek: "2026-W49", lastSeenDate: "2026-12-02", mentions: [reports[0], decemberReport],
    tailWeek: "2026-W49", tailDate: "2026-12-04",
  }),
];
Object.assign(departments[0], { latestWeek: "2026-W49", latestDate: "2026-12-04" });
Object.assign(latest, { globalLatestWeek: "2026-W49", globalLatestDate: "2026-12-04" });
await timelineToggle.click();
await $("tracker-presets").children.find(node => node.dataset.preset === "all").click();
assert.equal(board.querySelector(".tracker-table").dataset.density, "month");
assert.equal(board.querySelector(".tracker-week-latest").textContent, "2026.12");
const monthCenter = label => board.querySelectorAll(".tracker-week").findIndex(node => node.textContent === label) * 80 + 40;
const november = monthCenter("2026.11");
const december = monthCenter("2026.12");
const [crossing, sameMonth] = board.querySelectorAll(".tracker-timeline");
assert.equal(Number(crossing.querySelector(".tracker-reference").getAttribute("x1")), december);
assert.equal(Number(crossing.querySelector(".tracker-tail").getAttribute("x1")), november);
assert.equal(Number(crossing.querySelector(".tracker-tail").getAttribute("x2")), december);
const sameMonthTail = sameMonth.querySelector(".tracker-tail");
assert.equal(Number(sameMonthTail.getAttribute("x1")), december);
assert.ok(Number(sameMonthTail.getAttribute("x2")) > december);
assert.deepEqual(errors, []);

const { createTrackerPipelineDeck } = await import("../studio/web/pipeline_deck.js");
const deckHost = document.createElement("div");
const deck = createTrackerPipelineDeck(deckHost, { onSelectPath: () => {} });
deck.beginRun({ parallelism: 3 });
deck.handleEvent("start", { runId: "trk-1", parallelism: 3 });
deck.handleEvent("node_end", {
  node: "scan_and_batch",
  sourceCount: 3,
  activeSourceCount: 3,
  emptySkipped: 1,
  batchCount: 1,
  units: [
    { unitId: "raw/outlook/a.md", sourcePath: "raw/outlook/a.md", title: "A 보고서", headingPath: "품질" },
    { unitId: "raw/outlook/b.md", sourcePath: "raw/outlook/b.md", title: "B 보고서", headingPath: "설비" },
    { unitId: "raw/outlook/empty.md", sourcePath: "raw/outlook/empty.md", title: "빈 보고서", headingPath: "품질" },
  ],
});
deck.handleEvent("unit_done", { unitId: "raw/outlook/empty.md", sourcePath: "raw/outlook/empty.md", action: "empty_skip", itemCount: 0, durationMs: 0 });
deck.handleEvent("unit_started", { unitId: "raw/outlook/a.md", sourcePath: "raw/outlook/a.md", title: "A 보고서", workerSlot: 1 });
deck.handleEvent("unit_started", { unitId: "raw/outlook/b.md", sourcePath: "raw/outlook/b.md", title: "B 보고서", workerSlot: 2 });
let snap = deck.getSnapshot();
assert.equal(snap.parallelism, 3);
assert.equal(snap.buckets.queued, 1);
assert.equal(snap.buckets.extracting, 2);
deck.handleEvent("unit_done", { unitId: "raw/outlook/a.md", sourcePath: "raw/outlook/a.md", workerSlot: 1, itemCount: 4, durationMs: 1200 });
deck.handleEvent("unit_failed", { unitId: "raw/outlook/b.md", sourcePath: "raw/outlook/b.md", workerSlot: 2, error: "timeout", durationMs: 800 });
deck.handleEvent("node_end", { node: "verify_and_store", completed: 2, failedCount: 1, durationMs: 5 });
deck.handleEvent("node_end", { node: "embed_and_cluster", totalTitles: 4, cachedVectors: 3, embeddedVectors: 1, pairCount: 1, durationMs: 12 });
deck.handleEvent("node_end", { node: "tie_break_links", pairCount: 1, linkedPairs: 1, durationMs: 250 });
deck.handleEvent("node_end", { node: "project_radar", itemCount: 3, durationMs: 8 });
deck.handleEvent("done", { completed: 2, total: 3, cancelled: false, llmUsage: { totalTokens: 1200, cacheHitRate: 0.75 } });
snap = deck.getSnapshot();
assert.equal(snap.status, "done");
assert.equal(snap.stages.scan_and_batch, "done");
assert.equal(snap.stages.project_radar, "done");
assert.equal(snap.buckets.queued, 1);
assert.equal(snap.buckets.done, 2);
assert.equal(snap.workers[0].processed, 1);
assert.equal(snap.workers[1].processed, 1);
assert.match(deckHost.querySelector('[data-node="worker-1"]')?.textContent || "", /1건 완료|/);
// Verify stage click filtering updates kanban buckets and CSS contains data-state edge rules.
const verifyNode = deckHost.querySelector('[data-node="verify_and_store"]');
await verifyNode.fire("click");
snap = deck.getSnapshot();
assert.equal(snap.buckets.queued, 0);
assert.equal(snap.buckets.done, 2);
const css = await readFile(new URL("styles.css", web), "utf8");
assert.match(css, /\.dag-edge\[data-state="active"\]/);
assert.match(css, /\.dag-edge\[data-state="done"\]/);
assert.match(css, /\.tracker-tone-overdue/);

// Verify tracker rules form populates and submits parsed config.
await $("tracker-manage").click();
assert.equal($("tracker-drop-weeks").value, "1");
assert.equal($("tracker-stalled-weeks").value, "2");
$("tracker-subject-keywords").value = "주간보고, 주간업무\n업무보고";
$("tracker-department-aliases").value = "생산기술 = 공정기술팀\n품질보증 -> 품질팀";
$("tracker-drop-weeks").value = "2";
$("tracker-stalled-weeks").value = "3";
await $("tracker-rules-form").fire("submit");
const configCall = posts.findLast(call => call.path === "/api/v2/tracker/config");
assert.deepEqual(configCall.body.subjectKeywords, ["주간보고", "주간업무", "업무보고"]);
assert.deepEqual(configCall.body.departmentAliases, { 생산기술: "공정기술팀", 품질보증: "품질팀" });
assert.equal(configCall.body.dropWeeks, 2);
assert.equal(configCall.body.stalledWeeks, 3);

// Verify zero-LLM department refresh button calls API and reloads tracker state.
const reqCountBeforeDeptRefresh = requests.length;
await $("tracker-departments-refresh").click();
const deptRefreshCall = posts.findLast(call => call.path === "/api/v2/tracker/departments/refresh");
assert.ok(deptRefreshCall);
assert.deepEqual(deptRefreshCall.body, {});
assert.equal($("tracker-departments-refresh").disabled, false);
assert.ok(requests.length > reqCountBeforeDeptRefresh);

console.log("Studio weekly tracker frontend and CSP checks passed");
