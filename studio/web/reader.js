/**
 * Document preview modal, deferred link relations, citation highlighting, and original viewer.
 */

export function citationLabel(receipt) {
  const page = receipt.pageNumber && receipt.heading !== "Page " + receipt.pageNumber ? `${receipt.pageNumber}쪽` : "";
  return [receipt.path, page, receipt.heading, receipt.line && `${receipt.line}행`].filter(Boolean).join(" · ");
}

export function createReaderController({
  $,
  state,
  markdown,
  element,
  actionButton,
  apiGet,
  apiPost,
  showToast,
  knownPathSet,
  enhanceCodeBlocks,
  renderGraphPanel,
  reducedMotion,
  openDocumentProxy,
}) {
  const { renderMarkdownDom } = markdown;
  let originalFile = null;
  let pdfLocation = "";
  let citationTarget = null;
  let documentRequest = 0;
  let relationsController = null;

  function openCitation(receipt) {
    return openDocumentProxy(receipt.path, receipt.heading, receipt.sha256, receipt.excerpt, false, receipt);
  }

  function buildCitationChip(receipt) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = receipt.origin === "graph_bridge" ? "citation-chip citation-chip-bridge" : "citation-chip";
    const pathText = document.createElement("span");
    pathText.textContent = citationLabel(receipt);
    chip.appendChild(pathText);
    if (receipt.origin === "graph_bridge") {
      const tag = document.createElement("span");
      tag.className = "bridge-tag";
      tag.textContent = "Graph 브릿지";
      chip.appendChild(tag);
    }
    chip.title = ["발췌 위치 확인", citationLabel(receipt), receipt.claim, receipt.excerpt].filter(Boolean).join("\n");
    chip.addEventListener("click", () => openCitation(receipt));
    return chip;
  }

  function citationRow(receipts) {
    const row = document.createElement("div");
    row.className = "citation-row";
    const label = document.createElement("span");
    label.className = "citation-label";
    label.textContent = "검증된 인용";
    row.append(label, ...receipts.map(buildCitationChip));
    return row;
  }

  function rawFileUrl(value, path) {
    if (!value || !path) return "";
    try {
      const url = new URL(value, location.origin);
      if (url.origin === location.origin && url.pathname === "/api/v2/files/raw" &&
          url.searchParams.get("path") === path) return url.pathname + url.search;
    } catch { /* Incomplete metadata leaves the action unavailable. */ }
    return "";
  }

  async function openNative(path) {
    const res = await apiPost("/api/v2/files/open-native", { path });
    if (!res.ok || !res.body.opened) throw new Error(res.body.error || "기본 앱을 열 수 없습니다.");
    showToast("기본 앱에서 열었습니다.");
  }

  function configureOriginal(file, page) {
    originalFile = file;
    const view = file?.inlinePreview === true && rawFileUrl(file.viewUrl, file.path);
    pdfLocation = view ? view + (page ? "#page=" + page : "") : "";
    $("doc-original-actions").hidden = !file?.path;
    $("doc-original-btn").hidden = $("doc-excerpt-pdf").hidden = !pdfLocation;
    const download = $("doc-download-link");
    const url = rawFileUrl(file?.downloadUrl, file?.path);
    download.hidden = !url;
    if (url) download.href = url;
    else download.removeAttribute("href");
  }

  function setReaderMode(mode) {
    const pdf = mode === "original" && Boolean(pdfLocation);
    const raw = mode === "raw";
    const reading = !pdf && !raw;
    $("doc-viewer").hidden = !raw;
    $("doc-rendered").hidden = !reading;
    $("doc-rendered").parentElement.hidden = pdf;
    $("doc-original-view").classList.toggle("hidden", !pdf);
    $("doc-raw-btn").setAttribute("aria-pressed", String(raw));
    $("doc-read-btn").setAttribute("aria-pressed", String(reading));
    $("doc-original-btn").setAttribute("aria-pressed", String(pdf));
    $("doc-excerpt-banner").hidden = !reading || !citationTarget?.classList.contains("md-quote-highlight");
    if (pdf && $("doc-pdf-frame").getAttribute("src") !== pdfLocation) $("doc-pdf-frame").src = pdfLocation;
    if (reading && citationTarget && $("document-dialog").open) {
      citationTarget.scrollIntoView({ block: "center", behavior: reducedMotion.matches ? "instant" : "smooth" });
    }
  }

  function locateCitation(heading, excerpt, path, sourceLine) {
    const reader = $("doc-rendered");
    const slug = markdown.headingSlug(heading || "");
    const anchor = slug ? [...reader.querySelectorAll("[data-heading-slug]")].find(el => el.dataset.headingSlug === slug) : null;
    if (anchor) {
      anchor.classList.add("md-heading-target");
      setTimeout(() => anchor.classList.remove("md-heading-target"), 1600);
    }
    if (!excerpt) return anchor;
    if (Number.isInteger(sourceLine)) {
      const exact = [...reader.querySelectorAll("[data-source-line]")].find(block =>
        Number(block.dataset.sourceLine) <= sourceLine &&
        sourceLine <= Number(block.dataset.endLine || block.dataset.sourceLine));
      if (exact) exact.classList.add("md-quote-highlight");
      return exact || anchor;
    }
    const normalize = text => text.normalize("NFKC").replace(/\s+/g, " ").trim().toLowerCase();
    const content = excerpt.replace(/^---\r?\n[\s\S]*?\r?\n---(?:\r?\n|$)/, "");
    const line = content.split(/\r?\n/).map(s => s.trim()).find(s =>
      s && !/^(?:#{1,6}(?:\s|$)|`{3,}|~{3,}|[-_*]{3,}$)/.test(s));
    if (!line) return anchor;
    const cleanedLine = line.replace(/\u2026+$/, "").trim();
    const phrase = normalize(renderMarkdownDom(cleanedLine, { knownPaths: knownPathSet(), sourcePath: path }).textContent).slice(0, 80).trim();
    if (!phrase) return anchor;
    const blocks = [...reader.querySelectorAll("p, li, td, th, blockquote, pre, .md-heading")];
    const matches = blocks.filter(el => !el.closest(".md-properties") &&
      normalize(el.textContent).includes(phrase));
    const match = (anchor && matches.find(el => anchor.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)) || matches[0];
    if (match) match.classList.add("md-quote-highlight");
    return match || anchor;
  }

  function renderRelations(relations) {
    const container = $("doc-relations");
    container.replaceChildren();
    for (const [key, label] of [["rawSources", "원문"], ["outgoing", "이 문서가 참조"]]) {
      const items = relations?.[key];
      if (!items?.length) continue;
      const row = element("div", null, "relation-row");
      row.append(element("strong", label));
      for (const item of items) {
        const button = actionButton(item.title || item.path, () => openDocumentProxy(item.path), "relation-chip");
        button.title = item.path;
        row.append(button);
      }
      container.append(row);
    }
    const incoming = relations?.incoming;
    if (incoming?.length) {
      const row = element("div", null, "relation-row relation-row-rich");
      row.append(element("strong", incoming.length > 5 ? `이 문서를 참조 (${incoming.length})` : "이 문서를 참조"));
      const list = element("ul", null, "relation-list");
      for (const item of incoming) {
        const entry = element("li", null, "relation-entry");
        const receipt = Number.isInteger(item.line) && item.line > 0
          ? { offset: Number.isInteger(item.offset) ? item.offset : 0, line: item.line }
          : null;
        const button = actionButton(
          item.title || item.path,
          () => openDocumentProxy(item.path, "", "", item.snippet || "", false, receipt),
          "relation-chip",
        );
        button.title = [item.path, item.line > 0 ? `${item.line}행` : "", item.snippet].filter(Boolean).join("\n");
        entry.append(button);
        if (item.snippet) {
          entry.append(element("span", item.snippet, "relation-snippet"));
        }
        list.append(entry);
      }
      row.append(list);
      container.append(row);
    }
    const suggested = relations?.suggested;
    if (suggested?.length) {
      const row = element("div", null, "relation-row relation-row-rich");
      row.append(element("strong", "관련 후보 (미연결)"));
      const list = element("ul", null, "relation-list");
      for (const item of suggested) {
        const entry = element("li", null, "relation-entry");
        const button = actionButton(
          item.title || item.path,
          () => openDocumentProxy(item.path, "", "", item.snippet || ""),
          "relation-chip relation-chip-suggested",
        );
        button.title = [item.path, item.reason, item.snippet].filter(Boolean).join("\n");
        entry.append(button);
        if (item.reason) {
          entry.append(element("span", item.reason, "relation-reason"));
        }
        if (item.snippet) {
          entry.append(element("span", item.snippet, "relation-snippet"));
        }
        list.append(entry);
      }
      row.append(list);
      container.append(row);
    }
  }

  async function loadDocumentRelations(relPath, request) {
    if (relationsController) relationsController.abort();
    const controller = typeof AbortController === "function" ? new AbortController() : null;
    relationsController = controller;
    try {
      const data = await apiGet(
        `/api/v2/files/relations?path=${encodeURIComponent(relPath)}`,
        controller ? { signal: controller.signal } : undefined,
      );
      if (request !== documentRequest || controller?.signal.aborted) return;
      renderRelations(data?.relations);
    } catch {
      // Keep the already-rendered document intact if relation lookup fails or is aborted.
    }
  }

  async function openDocument(relPath, heading = "", expectedHash = "", highlightExcerpt = "", preferOriginal = false, receipt = null) {
    const request = ++documentRequest;
    state.activeDocPath = relPath;
    const dialog = $("document-dialog");
    if (!dialog.open) dialog.showModal();
    $("inspector-tab-doc").disabled = false;
    $("doc-title").textContent = relPath.split("/").pop();
    $("doc-placeholder").hidden = false;
    for (const file of $("file-list").querySelectorAll(".item-btn")) {
      file.classList.toggle("active", file.title === relPath);
    }
    for (const node of $("graph-canvas").querySelectorAll("[data-node-id]")) {
      node.classList.toggle("selected", node.dataset.nodeId === relPath);
    }
    citationTarget = null;
    configureOriginal(null);
    setReaderMode("read");
    $("doc-pdf-frame").removeAttribute("src");
    $("doc-meta").classList.remove("warning-chip");
    $("doc-meta").textContent = relPath + " 불러오는 중…";
    $("doc-viewer").textContent = "";
    $("doc-rendered").replaceChildren();
    if (relationsController) {
      relationsController.abort();
      relationsController = null;
    }
    renderRelations(null);
    $("doc-sha").classList.add("hidden");
    const scroller = $("doc-rendered").parentElement;
    scroller.scrollTop = 0;

    try {
      const focus = Number.isSafeInteger(receipt?.offset) && receipt.offset >= 0 ? "&focusOffset=" + receipt.offset : "";
      const doc = await apiGet(`/api/v2/files/read?path=${encodeURIComponent(relPath)}${focus}&relations=0`);
      if (request !== documentRequest) return;
      $("doc-placeholder").hidden = true;
      $("doc-title").textContent = doc.title || relPath.split("/").pop();
      const changed = expectedHash && expectedHash !== doc.sha256;
      const issues = doc.extractionIssues || [];
      $("doc-meta").classList.toggle("warning-chip", Boolean(changed || issues.length));
      $("doc-meta").textContent = [doc.path, doc.totalChars + "자", doc.truncated && "일부 표시",
        changed && "인용 당시와 현재 문서의 SHA-256이 다릅니다.",
        issues.length && "원본 확인 필요 · " + issues.join(", ")].filter(Boolean).join(" · ");
      $("doc-sha").textContent = "SHA-256 " + (doc.sha256 || "").slice(0, 12);
      $("doc-sha").title = "SHA-256 " + (doc.sha256 || "");
      $("doc-sha").classList.toggle("hidden", !doc.sha256);
      $("doc-viewer").textContent = doc.content ?? "";
      if (doc.relations) {
        renderRelations(doc.relations);
      } else {
        loadDocumentRelations(doc.path || relPath, request);
      }
      $("doc-rendered").replaceChildren(renderMarkdownDom(doc.content, {
        knownPaths: knownPathSet(), sourcePath: doc.path, onOpenPath: openDocumentProxy,
        allowFrontmatter: (doc.firstLine || 1) === 1,
      }));
      enhanceCodeBlocks($("doc-rendered"), doc.content, true);
      const page = receipt?.pageNumber;
      const pageNumber = !changed && !issues.length && receipt?.pageMode === "layout" &&
        receipt.originalVerified && doc.originalFile?.pageMode === "layout" &&
        Number.isSafeInteger(page) && page > 0 ? page : null;
      configureOriginal(doc.originalFile, pageNumber);
      const sourceLine = Number.isInteger(receipt?.line) && receipt.line > 0
        ? receipt.line - (doc.firstLine || 1) + 1
        : null;
      citationTarget = changed ? null : locateCitation(heading, highlightExcerpt, doc.path, sourceLine);
      setReaderMode(dialog.open && (preferOriginal || pageNumber) ? "original" : "read");
    } catch (err) {
      if (request === documentRequest) {
        $("doc-placeholder").hidden = true;
        $("doc-meta").textContent = "문서를 열 수 없습니다 · " + err.message;
      }
    }
  }

  function renderReceiptsInspector(receipts = [], paths = [], hasAnswer = false) {
    const list = $("receipt-list");
    list.replaceChildren();
    state.citedPaths = [...new Set(receipts.map(r => r.path).filter(Boolean))];
    state.readPaths = [...new Set([...paths, ...state.citedPaths])];
    renderGraphPanel();
    $("reference-count").textContent = String(receipts.length);
    $("reference-reads").textContent = paths.length ? ` · 읽은 문서 ${state.readPaths.length}개` : "";
    $("receipts-panel").hidden = !receipts.length;
    $("reference-prompt").hidden = Boolean(receipts.length);
    $("reference-prompt").textContent = hasAnswer
      ? (state.isStreaming ? "답변의 인용을 확인하고 있습니다." : "이 답변에는 검증된 인용이 없습니다.")
      : "질문을 보내거나 답변을 선택하면 검증된 인용이 여기에 표시됩니다.";
    receipts.forEach((receipt, index) => {
      const row = element("li");
      const button = actionButton("", () => openCitation(receipt), "reference-card");
      const title = element("strong", receipt.title || receipt.path.split("/").pop(), "reference-title");
      const format = /\.(pdf|pptx|docx|doc|rtf|csv|html?|hwpx?|hml|hwpml|xlsx?|png|jpe?g|webp)\.extracted\.md$/i.exec(receipt.path)?.[1];
      if (format) title.append(element("span", format.toUpperCase(), "source-format-tag"));
      button.append(element("span", `[${index + 1}]`, "reference-number"),
        title,
        element("span", citationLabel(receipt), "reference-path"),
        element("span", [receipt.evidenceId ? "발췌 위치 확인" : "문서 확인", receipt.originalVerified && "원본 대조",
          receipt.sha256 && "SHA-256 " + receipt.sha256.slice(0, 12)].filter(Boolean).join(" · "), "reference-status"));
      if (receipt.claim) button.append(element("span", receipt.claim, "reference-excerpt"));
      for (const cell of receipt.tableCells || []) {
        button.append(element("span", "추출 표 " + cell.row + "행 " + cell.column + "열 · " +
          cell.header + " " + cell.value, "reference-path"));
      }
      if (receipt.excerpt) button.append(element("span", receipt.excerpt, "reference-excerpt"));
      row.append(button);
      list.append(row);
    });
    const other = state.readPaths.filter(path => !state.citedPaths.includes(path));
    const disclosure = $("uncited-disclosure");
    disclosure.hidden = !other.length;
    disclosure.open = !receipts.length && other.length > 0 && !state.isStreaming;
    disclosure.querySelector("summary").textContent = `읽은 문서 ${other.length}개 · 인용 미확인`;
    disclosure.querySelector("ul").replaceChildren(...other.map(path => {
      const row = element("li");
      row.append(actionButton(path, () => openDocumentProxy(path), "read-path"));
      return row;
    }));
  }

  return {
    citationRow,
    openCitation,
    openNative,
    getOriginalFile: () => originalFile,
    setReaderMode,
    openDocument,
    renderRelations,
    renderReceiptsInspector,
  };
}
