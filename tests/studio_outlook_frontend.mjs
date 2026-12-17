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
const opened = [];
let availableFolders = folders;
globalThis.fetch = async (url, request) => {
  assert.equal(url, "/api/v2/outlook/export/stream");
  exportCalls.push(JSON.parse(request.body));
  return { ok: true, body: {} };
};

const controller = createOutlookController({
  $,
  state,
  element: (...args) => new Node(...args),
  actionButton: (label, click) => Object.assign(new Node("button", label), { click }),
  clearElement: node => { node.children = []; },
  apiGet: async route => route.endsWith("/status") ? { canExport: true } : { folders: availableFolders },
  apiPost: async (route, body) => {
    assert.equal(route, "/api/v2/outlook/messages");
    previewCalls.push(body);
    // Mirror actual server contract: when subfolders=true, child folders covered by a selected ancestor are deduped.
    const dedupedFolders = body.subfolders
      ? body.folders.filter(path => !body.folders.some(other => other !== path && path.startsWith(other + "/")))
      : body.folders;
    return {
      ok: true,
      body: { folders: dedupedFolders, messages, outputRelDir: "raw/outlook", timings: { durationMs: 240 } },
    };
  },
  readEvents: async function* () {
    yield { eventType: "done", payload: {
      exported: 1, exportedByKey: { new: "raw/outlook/Inbox_Archive/new.md" },
      exportedPaths: ["raw/outlook/Inbox_Archive/new.md"],
    } };
  },
  openDocument: path => opened.push(path),
  refreshFiles: async () => {},
  refreshRawBoard: async () => {},
  showToast: (msg, mode) => assert.notEqual(mode, "error", msg),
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

for (const file of ["outlook.js", "app.js", "index.html"]) {
  const source = await readFile(new URL(`../studio/web/${file}`, import.meta.url), "utf8");
  assert.doesNotMatch(source, /\b(?:innerHTML|outerHTML)\b|\.style\.|setAttribute\s*\(\s*["']style["']|\sstyle\s*=/);
}
