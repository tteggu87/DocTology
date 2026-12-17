import assert from "node:assert/strict";
import { readFile, readdir } from "node:fs/promises";
import { createChatController } from "../studio/web/chat.js";
import { createIngestController } from "../studio/web/ingest.js";
import { createIntakeController } from "../studio/web/intake.js";

class Element {
  constructor(tagName, text = "", className = "") {
    Object.assign(this, {
      tagName: tagName.toUpperCase(), textContent: text, className,
      children: [], parentElement: null, dataset: {}, attributes: new Map(), listeners: new Map(),
      value: "", hidden: false, disabled: false, checked: false,
    });
    this.classList = {
      contains: name => this.className.split(/\s+/).includes(name),
      toggle: (name, force = !this.classList.contains(name)) => {
        const names = new Set(this.className.split(/\s+/).filter(Boolean));
        if (force) names.add(name);
        else names.delete(name);
        this.className = [...names].join(" ");
        return force;
      },
      add: (...names) => names.forEach(name => this.classList.toggle(name, true)),
      remove: (...names) => names.forEach(name => this.classList.toggle(name, false)),
    };
  }

  append(...children) { children.forEach(child => this.appendChild(child)); }
  appendChild(child) { return this.insertBefore(child, null); }
  insertBefore(child, reference) {
    if (child === reference) return child;
    child.remove();
    const index = reference ? this.children.indexOf(reference) : this.children.length;
    assert.notEqual(index, -1);
    this.children.splice(index, 0, child);
    child.parentElement = this;
    return child;
  }
  replaceChildren(...children) {
    this.children.slice().forEach(child => child.remove());
    this.append(...children);
  }
  remove() {
    if (!this.parentElement) return;
    const siblings = this.parentElement.children;
    siblings.splice(siblings.indexOf(this), 1);
    this.parentElement = null;
  }
  matches(selector) {
    return selector.split(",").some(part => {
      const item = part.trim();
      if (item.startsWith(".")) return item.slice(1).split(".").every(name => this.classList.contains(name));
      return this.tagName === item.toUpperCase();
    });
  }
  querySelectorAll(selector) {
    return this.children.flatMap(child => [
      ...(child.matches(selector) ? [child] : []), ...child.querySelectorAll(selector),
    ]);
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  contains(node) {
    return this === node || this.children.some(child => child.contains(node));
  }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  removeAttribute(name) { this.attributes.delete(name); }
  addEventListener(type, callback) {
    this.listeners.set(type, [...(this.listeners.get(type) || []), callback]);
  }
  async fire(type, properties = {}) {
    if (type === "click" && this.disabled) return;
    let stopped = false;
    const pending = [];
    const event = {
      target: this,
      stopPropagation: () => { stopped = true; },
      preventDefault() {},
      ...properties,
    };
    for (let node = this; node && !stopped; node = node.parentElement) {
      for (const listener of node.listeners.get(type) || []) pending.push(listener(event));
    }
    await Promise.all(pending);
    // App actions handle their own asynchronous failures and do not always return the work.
    await new Promise(resolve => setImmediate(resolve));
  }
  focus() { document.activeElement = this; }
  scrollIntoView() {}
}

const element = (tag, content, classes) => new Element(tag, content ?? "", classes);
globalThis.document = { createElement: element, hidden: true };
globalThis.cancelAnimationFrame = clearTimeout;

const controls = new Map();
const $ = id => {
  if (!controls.has(id)) controls.set(id, element("div"));
  return controls.get(id);
};
const chat = $("chat-messages");
const bar = $("chat-promote-bar");
bar.hidden = true;
const opening = $("chat-opening");
opening.content = { cloneNode: () => {
  const node = element("div", "", "empty-state");
  node.append(element("p", "", "workspace-summary"), element("div", "", "suggestions"));
  return node;
} };

function turn(number, content, readPaths = [], retrievalUsage = {}) {
  return [
    { id: `u${number}`, role: "user", content },
    { id: `a${number}`, role: "assistant", content: `답변 ${number}`, readPaths, retrievalUsage },
  ];
}
const first = turn(1, "다른 주제", ["shared.md"]);
const second = turn(2, "\n  연결된 첫 질문  \n뒷줄", ["topic.md"]);
const third = turn(3, "연결된 두 번째 질문", ["topic.md"]);
const fourth = turn(4, "후속 질문", ["shared.md"], { followupCarryover: true });
const single = { id: "single", messages: first };
const mixed = { id: "mixed", messages: [...first, ...second, ...third, ...fourth] };
const legacy = { id: "legacy", messages: mixed.messages.map(({ id, ...message }) => message) };
const conversations = new Map([single, mixed, legacy].map(conversation => [conversation.id, conversation]));
const state = {
  conversations: [...conversations.values()], mode: "wiki", workspaceRoot: "/test/wiki", files: [],
  activeScanPaths: new Set(), sourceScope: {},
};
const posts = [];
const cards = [];
const builds = [];
const streams = [];
const errors = [];
const noOp = () => {};
const actionButton = (label, handler, className) => {
  const button = element("button", label, className);
  button.addEventListener("click", handler);
  return button;
};

let promoting = false;
let promotionError = false;
let pendingBuild;
function updatePromoteButtonVisibility() {
  controller.syncPromotionControls(
    state.mode === "wiki" && !!state.activeConversationId,
    promoting || Boolean(state.activeAbort || state.ingestGraph),
  );
}

const ingest = createIngestController({
  $, state, element, actionButton, chatLoomCards: new Map(), visibleMiniLooms: new Set(),
  createKnowledgeLoom: () => ({ destroy: noOp, reset: noOp }),
  boardOptions: noOp,
});
const intake = createIntakeController({
  $, state, actionButton, reportError: error => { throw error; },
  apiPost: async (route, body) => {
    posts.push({ route, body });
    if (promotionError) return { ok: false, status: 500, body: { error: "저장 실패" } };
    return { ok: true, body: { path: `raw/chat-notes/source-${posts.length}.md` } };
  },
  getPromotingChat: () => promoting,
  setPromotingChat: value => { promoting = value; },
  updatePromoteButtonVisibility,
  updateSelection: noOp,
  switchTab: noOp,
  showToast: noOp,
  createMiniCard: (...args) => {
    const card = ingest.createMiniCard(...args);
    cards.push(card);
    return card;
  },
  buildFromChatSource: async (path, card) => {
    builds.push({ path, card });
    await pendingBuild;
  },
  refreshFiles: noOp,
  refreshRawBoard: noOp,
  refreshCoverageAfterWrite: noOp,
});

const controller = createChatController({
  $, state, element, actionButton,
  copyButton: label => element("button", label),
  clearElement: node => node.replaceChildren(),
  apiGet: async url => conversations.get(url.split("/").at(-1)),
  promoteActiveConversation: intake.promoteActiveConversation,
  readEvents: async function* (response) {
    if (response.events) {
      yield* response.events;
      return;
    }
    yield { eventType: "citations", payload: { answer: "실시간 답변" } };
    yield { eventType: "done", payload: { conversationId: "mixed", userMessageId: "u5", assistantMessageId: "a5" } };
  },
  reportError: error => { throw error; },
  showToast: (message, mode) => { if (mode === "error") errors.push(message); },
  answerMarkdown: content => element("div", content),
  appendUsageBar: noOp,
  renderGraphPanel: noOp,
  renderReceiptsInspector: noOp,
  updatePromoteButtonVisibility,
  refreshConversations: async () => {},
  switchTab: noOp,
  destroyMiniLooms: ingest.destroyMiniLooms,
  restoreMiniCards: ingest.restoreMiniCards,
  nearChatBottom: () => false,
});
$("chat-promote-title").addEventListener("input", controller.markSelectionTitleEdited);

const answers = () => chat.querySelectorAll(".msg-assistant");
const checkboxes = () => chat.querySelectorAll(".chat-turn-checkbox");
const selected = () => checkboxes().map(checkbox => checkbox.checked);
const cardAnchor = card => chat.children[chat.children.indexOf(card.box) - 1]?.dataset.messageId;
const change = async (node, value, prop = "value", event = "input") => {
  node[prop] = value;
  await node.fire(event);
};
const assertClosed = () => {
  assert.equal(bar.hidden, true);
  assert.equal(chat.classList.contains("is-selecting-turns"), false);
  assert.equal(checkboxes().length, 0);
};

await controller.loadConversation("single");
assert.deepEqual(chat.children.map(message => message.dataset.messageId), ["u1", "a1"]);
await controller.requestConversationPromotion(true);
assertClosed();
assert.deepEqual(posts.at(-1), { route: "/api/v2/conversations/single/promote", body: {} });
assert.equal(cards.at(-1).position, 2);
assert.equal(builds.at(-1).card, cards.at(-1));

await controller.loadConversation("legacy");
await controller.requestConversationPromotion(false);
assertClosed();
assert.deepEqual(posts.at(-1), { route: "/api/v2/conversations/legacy/promote", body: {} });
assert.equal(cards.at(-1).position, 8);
assert.equal(builds.length, 1);

await controller.loadConversation("mixed");
const action = answers()[1].querySelector(".answer-wiki-btn");
assert.equal(action.parentElement.className, "msg-actions");
assert.equal(action.textContent, "이 답변 위키화");
await action.fire("click");
assert.equal(answers()[3].classList.contains("msg-focused"), true, "one-click must not move answer focus");
assert.deepEqual(posts.at(-1), {
  route: "/api/v2/conversations/mixed/promote",
  body: { messageIds: ["u2", "a2"], title: "연결된 첫 질문" },
});
assert.equal(cards.at(-1).position, 4);
assert.equal(cardAnchor(cards.at(-1)), "a2");
assert.equal(builds.length, 2);

const beforeSelection = posts.length;
await controller.requestConversationPromotion(true);
assert.equal(posts.length, beforeSelection, "multi-turn promotion waits for an explicit selection action");
assert.equal(bar.hidden, false);
assert.equal(chat.classList.contains("is-selecting-turns"), true);
assert.equal(document.activeElement, $("chat-promote-build"));
assert.deepEqual(selected(), [false, true, true, true], "join on adjacent paths and later-turn carryover, with a topic boundary");
assert(checkboxes().every(checkbox => checkbox.type === "checkbox" && checkbox.attributes.has("aria-label")));
assert.equal($("chat-promote-title").value, "연결된 첫 질문");
assert.match($("chat-promote-count").textContent, /3턴/);
controller.setTurnSelection("all");
assert.deepEqual(selected(), [true, true, true, true]);
controller.setTurnSelection("recent");
assert.deepEqual(selected(), [false, true, true, true]);
for (const checkbox of checkboxes().filter(checkbox => checkbox.checked)) {
  await change(checkbox, false, "checked", "change");
}
assert.equal($("chat-promote-build").disabled, true);
assert.equal($("chat-promote-save").disabled, true);
await controller.submitTurnSelection(true);
assert.equal(posts.length, beforeSelection);
controller.setTurnSelection("recent");

await change($("chat-promote-title"), "수정한 제목");
await change(checkboxes()[3], false, "checked", "change");
assert.deepEqual(selected(), [false, true, true, false]);
assert.match($("chat-promote-count").textContent, /2턴/);
await controller.submitTurnSelection(false);
assertClosed();
assert.deepEqual(posts.at(-1), {
  route: "/api/v2/conversations/mixed/promote",
  body: { messageIds: ["u2", "a2", "u3", "a3"], title: "수정한 제목" },
});
assert.equal(cards.at(-1).position, 6, "place a saved source after the final selected message");
assert.equal(cardAnchor(cards.at(-1)), "a3");
assert.equal(builds.length, 2, "raw-only action does not build");

await answers()[2].fire("click");
const topSave = $("promote-chat-btn");
await controller.requestConversationPromotion(false, topSave);
assert.deepEqual(selected(), [false, true, true, false], "focus anchors the cluster before the most recent answer");
assert.equal(document.activeElement, $("chat-promote-save"));
controller.cancelTurnSelection(true);
assertClosed();
assert.equal(document.activeElement, topSave);
await controller.requestConversationPromotion(true);
await controller.loadConversation("single");
assertClosed();

await controller.loadConversation("mixed");
assert.equal(cardAnchor(cards.at(-1)), "a3", "reopening a conversation keeps the card beside the selected answer");
await controller.requestConversationPromotion(true);
controller.newConversation();
assertClosed();

await controller.loadConversation("mixed");
await controller.requestConversationPromotion(true);
globalThis.fetch = async (url, request) => {
  assertClosed();
  assert(answers().slice(0, -1).every(answer => answer.querySelector(".answer-wiki-btn").disabled));
  streams.push({ url, body: JSON.parse(request.body) });
  return { ok: true, body: {} };
};
await controller.sendChatMessage("실시간 질문");
assert.equal(streams.length, 1);
assert.equal(streams[0].url, "/api/v2/chat/stream");
assert.equal(streams[0].body.query, "실시간 질문");
assert.deepEqual(chat.children.slice(-2).map(message => message.dataset.messageId), ["u5", "a5"]);
await answers().at(-1).querySelector(".answer-wiki-btn").fire("click");
assert.deepEqual(posts.at(-1).body, { messageIds: ["u5", "a5"], title: "실시간 질문" });
assert.equal(cards.at(-1).position, 10);
assert.equal(builds.length, 3);

await controller.requestConversationPromotion(true);
const selectionBeforeError = selected();
promotionError = true;
await assert.rejects(controller.submitTurnSelection(true), /저장 실패/);
assert.equal(bar.hidden, false);
assert.deepEqual(selected(), selectionBeforeError);
assert.equal($("chat-promote-build").disabled, false);
promotionError = false;
let finishBuild;
pendingBuild = new Promise(resolve => { finishBuild = resolve; });
const build = controller.submitTurnSelection(true);
await new Promise(resolve => setImmediate(resolve));
assertClosed();
assert.equal(document.activeElement, cards.at(-1).box);
finishBuild();
await build;

await controller.loadConversation("mixed");
globalThis.fetch = async (url, request) => {
  if (url.endsWith("/stream")) {
    return { ok: true, body: {}, events: [{
      eventType: "interrupted",
      payload: { runId: "paused", options: [{ id: "all", label: "전체 분석" }] },
    }] };
  }
  assert.equal(url, "/api/v2/chat/resume");
  assert.equal(JSON.parse(request.body).runId, "paused");
  assertClosed();
  return { ok: true, body: {} };
};
await controller.sendChatMessage("중단되는 분석 질문");
await controller.requestConversationPromotion(true);
assert.equal(bar.hidden, false);
assert.equal(checkboxes().length, 4);
await chat.querySelector(".chat-interrupt-card").querySelector("button").fire("click");
assertClosed();
await controller.requestConversationPromotion(true);
assert.equal(checkboxes().length, 5, "the resumed turn appears in the next selection");
controller.cancelTurnSelection();

state.mode = "project";
updatePromoteButtonVisibility();
const projectAction = answers()[0].querySelector(".answer-wiki-btn");
assert(!projectAction || projectAction.hidden || projectAction.disabled);
const beforeReadOnly = posts.length;
await controller.requestConversationPromotion(true);
assert.equal(posts.length, beforeReadOnly);
assertClosed();
assert.deepEqual(errors, []);

const webDir = new URL("../studio/web/", import.meta.url);
const files = (await readdir(webDir)).filter(file => file.endsWith(".js") || file === "index.html");
for (const file of files) {
  const source = await readFile(new URL(file, webDir), "utf8");
  assert.doesNotMatch(source, /\b(?:innerHTML|outerHTML)\b|\.style\s*[.\[]|setAttribute\s*\(\s*["']style["']|\bstyle\s*=/i, file);
}
