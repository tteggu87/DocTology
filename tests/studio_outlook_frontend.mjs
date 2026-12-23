import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { createOutlookController } from "../studio/web/outlook.js";

class Node {
  constructor(tag, textContent = "", className = "") {
    Object.assign(this, { tag, textContent, className, children: [], handlers: {}, dataset: {}, value: "" });
    this.classList = { add() {}, remove() {} };
  }

  append(...children) {
    this.children.push(...children.flatMap(node => node.tag === "fragment" ? node.children : [node]));
  }

  addEventListener(event, handler) { this.handlers[event] = handler; }
  async fire(event) {
    this.handlers[event]({ preventDefault() {} });
    await new Promise(resolve => setImmediate(resolve));
  }

  removeAttribute(name) { delete this[name]; }
  focus() {}
}

globalThis.document = { createDocumentFragment: () => new Node("fragment") };
const nodes = new Map();
const $ = id => {
  if (!nodes.has(id)) nodes.set(id, new Node("control"));
  return nodes.get(id);
};
const state = {
  emailFolders: [], emailMessages: [], emailSelected: new Set(), emailSelectedFolders: new Set(),
  emailFolderQuery: "", emailFolderSort: "tree", emailFolderHideEmpty: false,
  emailMessageFilter: "", emailOutputRelDir: "", emailOutputRelDirs: {}, emailQueryTiming: null,
};
const folders = [
  { name: "Inbox", fullPath: "Account/Inbox", storeName: "Account", depth: 1, itemCount: 3, unreadCount: 2 },
  { name: "Archive", fullPath: "Account/Inbox/Archive", storeName: "Account", depth: 2, itemCount: 10, unreadCount: 1 },
  { name: "Sent", fullPath: "Other/Sent", storeName: "Other", depth: 1, itemCount: 0, unreadCount: 0 },
];
const [inbox, archive, sent] = folders.map(folder => folder.fullPath);
const messages = [
  { entryId: "old", storeId: "S", folderPath: inbox, dedupKey: "old", subject: "Old", senderName: "Jay",
    alreadyExported: true, exportedFile: "old.md", outputRelDir: "raw/outlook/Inbox" },
  { entryId: "new", storeId: "S", folderPath: archive, dedupKey: "new", subject: "New",
    senderEmail: "kim@example.test", hasAttachments: true, outputRelDir: "raw/outlook/Inbox_Archive" },
];
const previewCalls = [];
const exportCalls = [];
const cancelCalls = [];
const opened = [];
const toasts = [];
let availableFolders = folders;
let availableMessages = messages;
let streamEvents = null;
let cancelResult = { ok: true, cancelling: true };
let deferExportHeaders = false;
globalThis.fetch = async (url, request) => {
  assert.equal(url, "/api/v2/outlook/export/stream");
  exportCalls.push(JSON.parse(request.body));
  if (deferExportHeaders) {
    await new Promise((_, reject) => {
      request.signal.addEventListener("abort", () => reject(request.signal.reason), { once: true });
    });
  }
  return { ok: true, body: {} };
};

const controller = createOutlookController({
  $,
  state,
  element: (...args) => new Node(...args),
  actionButton: (label, click) => Object.assign(new Node("button", label), { click }),
  clearElement: node => { node.children = []; },
  apiGet: async route => route.endsWith("/status") ? { canExport: true } : { folders: availableFolders },
  apiPost: async (route, body, includeRoot = true) => {
    if (route === "/api/v2/outlook/export/cancel") {
      assert.equal(includeRoot, !body.batchId);
      cancelCalls.push(body);
      return { ok: true, body: cancelResult };
    }
    assert.equal(route, "/api/v2/outlook/messages");
    previewCalls.push(body);
    // Mirror actual server contract: when subfolders=true, child folders covered by a selected ancestor are deduped.
    const dedupedFolders = body.subfolders
      ? body.folders.filter(path => !body.folders.some(other => other !== path && path.startsWith(other + "/")))
      : body.folders;
    return {
      ok: true,
      body: { folders: dedupedFolders, messages: availableMessages, outputRelDir: "raw/outlook", timings: { durationMs: 240 } },
    };
  },
  readEvents: async function* () {
    if (streamEvents) {
      yield* streamEvents();
      return;
    }
    yield { eventType: "done", payload: {
      exported: 1, exportedByKey: { new: "raw/outlook/Inbox_Archive/new.md" },
      exportedPaths: ["raw/outlook/Inbox_Archive/new.md"],
    } };
  },
  openDocument: path => opened.push(path),
  refreshFiles: async () => {},
  refreshRawBoard: async () => {},
  showToast: (msg, mode) => toasts.push({ msg, mode }),
});

const click = id => $(id).fire("click");
const change = async (id, value, event = "change", prop = "value") => {
  $(id)[prop] = value;
  await $(id).fire(event);
};
const rows = () => $("email-folder-list").children.filter(node => node.className === "email-folder-row");
const rowPaths = () => rows().map(row => row.children[0].value);
const messageRows = () => $("email-message-list").children.filter(node => node.className === "email-row");
const text = node => [node.textContent, ...node.children.map(text)].join(" ");

controller.bindEvents();
await controller.loadOutlookFolders();
assert.deepEqual([...state.emailSelectedFolders], [inbox]);
assert.deepEqual(rowPaths(), [inbox, archive, sent]);
assert.equal(rows()[1].dataset.depth, "2");
assert.equal($("email-folder-list").children.filter(node => node.className === "email-folder-store").length, 2);
assert.match(text(rows()[0]), /안 읽음 2.*3통/);

await change("email-folder-sort", "count");
assert.deepEqual(rowPaths(), [archive, inbox, sent]);
await change("email-folder-sort", "unread");
assert.deepEqual(rowPaths(), [inbox, archive, sent]);
await change("email-folder-sort", "name");
assert.deepEqual(rowPaths(), [archive, inbox, sent]);
await change("email-folder-sort", "selected");
assert.deepEqual(rowPaths(), [inbox, archive, sent]);
await change("email-folder-hide-empty-checkbox", true, "change", "checked");
assert.deepEqual(rowPaths(), [inbox, archive]);
await change("email-folder-search", "archIVE", "input");
assert.deepEqual(rowPaths(), [archive]);
assert.match(text(rows()[0]), /Account\/Inbox\/Archive/);
await click("email-folder-select-visible-btn");
assert.deepEqual([...state.emailSelectedFolders], [inbox, archive]);
assert.equal($("email-folder-selected-count").textContent, "2개 폴더 선택 · 총 13통");
availableFolders = folders.slice(0, 2);
await controller.loadOutlookFolders();
assert.deepEqual([...state.emailSelectedFolders], [inbox, archive]);

$("email-days-select").value = "30";
$("email-limit-select").value = "100";
$("email-subfolders-checkbox").checked = true;
await $("email-query-form").fire("submit");
assert.deepEqual(previewCalls[0], { folders: [inbox, archive], days: 30, limit: 100, subfolders: true });
assert.equal($("email-query-timing").textContent, "2통 · 0.24초");
assert.match(text(messageRows()[1]), /첨부 있음.*Account\/Inbox\/Archive/);
messageRows()[0].children[1].children[1].click();
assert.deepEqual(opened, ["raw/outlook/Inbox/old.md"]);

await click("email-clear-selection-btn");
await change("email-message-filter", "jay", "input");
await click("email-select-all-btn");
assert.deepEqual([...state.emailSelected], ["old"]);
assert.match($("email-selected-count").textContent, /표시 1통 \(선택 1통\)/);
await change("email-message-filter", "kim@example", "input");
await click("email-select-new-btn");
assert.deepEqual([...state.emailSelected], ["old", "new"]);
assert.equal(messageRows().length, 1);
await click("email-folder-clear-btn");
assert.equal($("email-load-btn").disabled, true);

$("email-save-images-checkbox").checked = true;
$("email-ocr-checkbox").checked = false;
await click("email-export-btn");
assert.deepEqual(exportCalls[0], {
  folders: [inbox], days: 30, limit: 100, subfolders: true, saveImages: true, enableOcr: false,
  dedupKeys: ["old", "new"],
  items: [
    { entryId: "old", storeId: "S", folderPath: inbox, dedupKey: "old" },
    { entryId: "new", storeId: "S", folderPath: archive, dedupKey: "new" },
  ],
});
messageRows()[0].children[1].children[1].click();
assert.deepEqual(opened, ["raw/outlook/Inbox/old.md", "raw/outlook/Inbox_Archive/new.md"]);

// Cancel button sends POST /api/v2/outlook/export/cancel and renders cancelled result badge.
state.emailSelected = new Set(["old", "new"]);
streamEvents = async function* () {
  yield { eventType: "progress", payload: { processed: 1, total: 2, exported: 1, imagesSaved: 0, subject: "Old" } };
  await click("email-export-cancel-btn");
  yield { eventType: "done", payload: {
    cancelled: true, exported: 1, exportedByKey: { old: "raw/outlook/Inbox/old.md" },
    exportedPaths: ["raw/outlook/Inbox/old.md"],
  } };
};
await click("email-export-btn");
await new Promise(resolve => setImmediate(resolve));
assert.equal(cancelCalls.length, 1);
assert.deepEqual(cancelCalls[0], {});
assert.equal($("email-result-badge").textContent, "저장 취소됨");
assert.equal($("email-export-cancel-btn").hidden, true);
assert.deepEqual([...state.emailSelected], ["new"]);
assert.ok(toasts.every(toast => toast.mode !== "error"));

state.workspaceRoot = "/workspace/outlook";
const bulkFixture = count => Array.from({ length: count }, (_, i) => ({
  entryId: String(i), storeId: "S", folderPath: inbox, dedupKey: `key-${i}`, subject: `Subject ${i}`,
  alreadyExported: i === 245,
}));
const showMore = () => $("email-message-list").children.find(node => node.textContent?.startsWith("더 보기"));
const loadBulkFixture = async count => {
  availableMessages = bulkFixture(count);
  state.emailSelectedFolders.add(inbox);
  await change("email-message-filter", "", "input");
  await $("email-query-form").fire("submit");
};

await loadBulkFixture(500);
assert.equal(messageRows().length, 200);
assert.equal(showMore().textContent, "더 보기 (남은 300통)");
await click("email-select-all-btn");
assert.match($("email-selected-count").textContent, /500통 선택/);
await click("email-select-new-btn");
assert.equal(state.emailSelected.size, 499);
assert.equal(state.emailSelected.has("key-245"), false);
showMore().click();
assert.equal(messageRows().length, 400);
assert.equal(messageRows()[245].children[0].children[0].checked, false);
assert.equal(showMore().textContent, "더 보기 (남은 100통)");
await $("email-query-form").fire("submit");
assert.equal(messageRows().length, 200);
await click("email-select-all-btn");
streamEvents = async function* () {
  yield { eventType: "done", payload: { scanned: 500, skipped: 500 } };
};
let callsBefore = exportCalls.length;
await click("email-export-btn");
assert.equal(exportCalls.length - callsBefore, 1);
assert.equal(exportCalls.at(-1).items.length, 500);
assert.equal(Object.hasOwn(exportCalls.at(-1), "skipRefresh"), false);
assert.equal(Object.hasOwn(exportCalls.at(-1), "batchId"), false);

await loadBulkFixture(1002);
await click("email-select-all-btn");
callsBefore = exportCalls.length;
streamEvents = async function* () {
  const request = exportCalls.at(-1);
  const chunkNumber = exportCalls.length - callsBefore;
  yield { eventType: "start", payload: { total: request.items.length } };
  const savedKeys = chunkNumber === 3 ? [] : request.dedupKeys.filter(key => key !== "key-245");
  const exportedByKey = Object.fromEntries(savedKeys.map(key => [key, `raw/outlook/Inbox/${key}.md`]));
  const exported = savedKeys.length;
  const skipped = request.items.length - exported;
  const imagesSaved = chunkNumber === 3 ? 0 : chunkNumber;
  yield { eventType: "progress", payload: { processed: request.items.length, exported, skipped, imagesSaved } };
  assert.equal($("email-export-progress-bar").max, 1002);
  assert.equal($("email-export-progress-bar").value, Math.min(chunkNumber * 500, 1002));
  if (chunkNumber === 2) {
    assert.match($("email-export-progress-label").textContent, /1000 \/ 1002통.*저장 999 · 스킵 1 · 실패 0 · 이미지 3장/);
  }
  assert.equal(exportCalls.length - callsBefore, chunkNumber);
  yield { eventType: "done", payload: {
    scanned: request.items.length, exported, skipped, imagesSaved, exportedByKey,
    exportedPaths: Object.values(exportedByKey),
    ...(chunkNumber === 3 ? { vectorRefresh: { status: "queued", background: true } } : {}),
  } };
};
await click("email-export-btn");
const chunks = exportCalls.slice(callsBefore);
assert.deepEqual(chunks.map(call => [call.items.length, call.skipRefresh]), [[500, true], [500, true], [2, false]]);
const firstBatchId = chunks[0].batchId;
assert.match(firstBatchId, /^[0-9a-f]{32}$/);
assert.ok(chunks.every(call => call.batchId === firstBatchId && call.expectedRoot === state.workspaceRoot));
assert.deepEqual(chunks.flatMap(call => call.dedupKeys), availableMessages.map(msg => msg.dedupKey));
for (const chunk of chunks) assert.deepEqual(chunk.dedupKeys, chunk.items.map(item => item.dedupKey));
assert.match(text($("email-result-meta")), /새로 저장 999통.*스킵\) 3통.*저장 이미지 3장/);
assert.match($("email-result-badge").textContent, /FTS 검색 준비 완료 · 벡터 색인 백그라운드 진행 중/);
assert.match(toasts.at(-1).msg, /999통 저장 완료 · FTS 검색 준비 완료 · 벡터 색인 백그라운드 진행 중/);
assert.equal(state.emailMessages[900].alreadyExported, true);
assert.equal(state.emailSelected.size, 0);

await loadBulkFixture(1002);
await click("email-select-all-btn");
callsBefore = exportCalls.length;
streamEvents = async function* () {
  const chunkNumber = exportCalls.length - callsBefore;
  const key = exportCalls.at(-1).dedupKeys[0];
  if (chunkNumber === 2) await click("email-export-cancel-btn");
  yield { eventType: "done", payload: {
    scanned: chunkNumber === 1 ? 500 : 1,
    exported: 1, exportedByKey: { [key]: `raw/outlook/${key}.md` },
    exportedPaths: [`raw/outlook/${key}.md`], cancelled: chunkNumber === 2,
  } };
};
await click("email-export-btn");
await new Promise(resolve => setImmediate(resolve));
assert.equal(exportCalls.length - callsBefore, 2);
assert.equal(cancelCalls.length, 2);
assert.notEqual(exportCalls.at(-1).batchId, firstBatchId);
assert.equal(exportCalls.at(-1).batchId, exportCalls.at(-2).batchId);
assert.deepEqual(cancelCalls.at(-1), { batchId: exportCalls.at(-1).batchId, expectedRoot: state.workspaceRoot });
assert.equal($("email-result-badge").textContent, "저장 취소됨");
assert.match(toasts.at(-1).msg, /2통 저장 완료/);
assert.equal(state.emailMessages[0].alreadyExported, true);
assert.equal(state.emailMessages[500].alreadyExported, true);
assert.equal(state.emailSelected.has("key-500"), false);
assert.equal(state.emailSelected.has("key-1001"), true);

// A cancel click between chunks can finalize the completed chunk on the cancel endpoint.
await loadBulkFixture(501);
await click("email-select-all-btn");
callsBefore = exportCalls.length;
cancelResult = { ok: true, cancelling: false, vectorRefresh: { status: "queued", background: true } };
streamEvents = async function* () {
  await click("email-export-cancel-btn");
  yield { eventType: "done", payload: { scanned: 500, exported: 499, skipped: 1, cancelled: false } };
};
await click("email-export-btn");
await new Promise(resolve => setImmediate(resolve));
assert.equal(exportCalls.length - callsBefore, 1);
assert.equal(cancelCalls.length, 3);
assert.deepEqual(cancelCalls.at(-1), { batchId: exportCalls.at(-1).batchId, expectedRoot: state.workspaceRoot });
assert.match($("email-result-badge").textContent, /저장 취소됨.*FTS 검색 준비 완료/);
assert.match(toasts.at(-1).msg, /499통 저장 완료/);

// A cancel request can reach the server before an outstanding SSE request registers.
await loadBulkFixture(501);
await click("email-select-all-btn");
callsBefore = exportCalls.length;
cancelResult = { ok: true, cancelling: false };
deferExportHeaders = true;
await click("email-export-btn");
await click("email-export-cancel-btn");
deferExportHeaders = false;
assert.equal(exportCalls.length - callsBefore, 1);
assert.equal(cancelCalls.length, 4);
assert.deepEqual(cancelCalls.at(-1), { batchId: exportCalls.at(-1).batchId, expectedRoot: state.workspaceRoot });
assert.equal($("email-result-badge").textContent, "저장 취소됨");
assert.equal($("email-export-cancel-btn").hidden, true);

await loadBulkFixture(501);
await click("email-select-all-btn");
callsBefore = exportCalls.length;
cancelResult = { ok: true, cancelling: false, rawIndexRefresh: { status: "ok" } };
streamEvents = async function* () {
  if (exportCalls.length - callsBefore === 2) {
    yield { eventType: "error", payload: { error: "연결 종료" } };
    return;
  }
  yield { eventType: "done", payload: {
    scanned: 500, exported: 1, exportedByKey: { "key-0": "raw/outlook/key-0.md" },
    exportedPaths: ["raw/outlook/key-0.md"],
  } };
};
await click("email-export-btn");
assert.equal(cancelCalls.length, 5);
assert.deepEqual(cancelCalls.at(-1), {
  finalizeOnly: true, batchId: exportCalls.at(-1).batchId, expectedRoot: state.workspaceRoot,
});
assert.equal($("email-result-badge").textContent, "저장 중단됨");
assert.match(text($("email-result-errors")), /연결 종료/);
assert.equal(toasts.at(-1).mode, "error");
assert.equal(state.emailSelected.has("key-0"), false);
assert.equal(state.emailSelected.has("key-500"), true);

// A late cancel cannot turn a successful final receipt into a cancelled export.
await loadBulkFixture(501);
await click("email-select-all-btn");
callsBefore = exportCalls.length;
cancelResult = { ok: true, cancelling: false };
streamEvents = async function* () {
  const final = !exportCalls.at(-1).skipRefresh;
  if (final) await click("email-export-cancel-btn");
  yield { eventType: "done", payload: { scanned: final ? 1 : 500, exported: final ? 1 : 500, cancelled: false } };
};
await click("email-export-btn");
assert.equal(exportCalls.length - callsBefore, 2);
await new Promise(resolve => setImmediate(resolve));
assert.match(toasts.at(-1).msg, /이메일 501통 저장 완료/);
assert.equal(state.emailSelected.size, 0);

for (const file of ["outlook.js", "app.js", "index.html"]) {
  const source = await readFile(new URL(`../studio/web/${file}`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /\b(?:innerHTML|outerHTML)\b|\.style\.|setAttribute\s*\(\s*["']style["']|\sstyle\s*=/);
}

// Verify custom date range query and optional saveAttachments export flag.
state.emailSelectedFolders.add(inbox);
await change("email-days-select", "custom");
assert.equal($("email-custom-dates").hidden, false);
$("email-since-input").value = "2026-12-01";
$("email-until-input").value = "2026-12-15";
$("email-limit-select").value = "50";
$("email-subfolders-checkbox").checked = false;
await $("email-query-form").fire("submit");
assert.deepEqual(previewCalls.at(-1), {
  folders: [inbox], days: null, since: "2026-12-01", until: "2026-12-15", limit: 50, subfolders: false,
});
availableMessages = messages.slice(0, 1);
state.emailMessages = availableMessages;
state.emailSelected = new Set(["old"]);
$("email-save-attachments-checkbox").checked = true;
streamEvents = async function* () {
  yield { eventType: "done", payload: { exported: 1, attachmentsSaved: 2, exportedPaths: ["raw/outlook/Inbox/old.md"] } };
};
await click("email-export-btn");
assert.equal(exportCalls.at(-1).saveAttachments, true);
assert.match(text($("email-result-meta")), /저장 첨부문서 2건/);
