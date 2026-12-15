/**
 * CSP-safe side panel drag-to-resize handles and layout width persistence.
 */

export function setupPanelResizers({
  $,
  state,
  layoutStoragePrefix,
  panelResizeBounds,
  clampPanelWidth,
  panelToggleSetters,
  renderGraphPanel,
}) {
  const customPanelWidths = { left: null, right: null };
  const panelHandles = { left: $("resize-left-handle"), right: $("resize-right-handle") };
  const panelNodes = { left: $("library"), right: $("inspector") };
  let customWidthRuleIndex = -1;

  function layoutStyleSheet() {
    for (const sheet of document.styleSheets || []) {
      try {
        if (sheet.href && new URL(sheet.href, location.href).pathname.endsWith("/styles.css")) {
          void sheet.cssRules;
          return sheet;
        }
      } catch { /* Ignore unreadable stylesheets. */ }
    }
    return null;
  }

  function syncCustomPanelWidthRule() {
    const sheet = layoutStyleSheet();
    if (!sheet) return;
    if (customWidthRuleIndex >= 0 && customWidthRuleIndex < sheet.cssRules.length) {
      sheet.deleteRule(customWidthRuleIndex);
      customWidthRuleIndex = -1;
    }
    const declarations = [];
    if (customPanelWidths.left !== null) declarations.push(`--left-custom-width:${customPanelWidths.left}px`);
    if (customPanelWidths.right !== null) declarations.push(`--right-custom-width:${customPanelWidths.right}px`);
    if (declarations.length) {
      customWidthRuleIndex = sheet.insertRule(`#studio-shell{${declarations.join(";")}}`, sheet.cssRules.length);
    }
  }

  function refreshGraphAfterResize() {
    if ($("inspector-graph-view")?.classList.contains("active") && (state.knowledgeGraph.nodes.length || state.ingestGraph)) {
      renderGraphPanel();
    }
  }

  function activePanelWidth(side) {
    const shell = $("studio-shell");
    if (shell.classList.contains(`${side}-collapsed`)) return 0;
    if (customPanelWidths[side] !== null) return customPanelWidths[side];
    return panelNodes[side]?.getBoundingClientRect().width || panelResizeBounds[side].min;
  }

  function activeResizerCount() {
    const shell = $("studio-shell");
    return (shell.classList.contains("left-collapsed") ? 0 : 1) + (shell.classList.contains("right-collapsed") ? 0 : 1);
  }

  function applyCustomPanelWidth(side, width, { persist = false } = {}) {
    const shell = $("studio-shell");
    const spec = panelResizeBounds[side];
    const handle = panelHandles[side];
    const prefName = layoutStoragePrefix + spec.suffix;
    if (width === null || width === undefined) {
      customPanelWidths[side] = null;
      syncCustomPanelWidthRule();
      handle?.removeAttribute("aria-valuenow");
      if (persist) {
        try { localStorage.removeItem(prefName); } catch { /* Ignore storage errors. */ }
      }
      return null;
    }
    const other = side === "left" ? "right" : "left";
    const clamped = clampPanelWidth(side, width, shell.clientWidth || window.innerWidth, activePanelWidth(other), activeResizerCount());
    if (clamped === null) return null;
    customPanelWidths[side] = clamped;
    syncCustomPanelWidthRule();
    handle?.setAttribute("aria-valuenow", String(clamped));
    if (persist) {
      try { localStorage.setItem(prefName, String(clamped)); } catch { /* Ignore storage errors. */ }
    }
    return clamped;
  }

  function resetCustomPanelWidths({ persist = false } = {}) {
    applyCustomPanelWidth("left", null, { persist });
    applyCustomPanelWidth("right", null, { persist });
  }

  for (const side of ["left", "right"]) {
    const spec = panelResizeBounds[side];
    let saved = null;
    try { saved = localStorage.getItem(layoutStoragePrefix + spec.suffix); } catch { saved = null; }
    if (saved !== null && saved !== "") {
      applyCustomPanelWidth(side, Number(saved), { persist: false });
    }
    const handle = panelHandles[side];
    if (!handle) continue;

    handle.addEventListener("pointerdown", event => {
      const shell = $("studio-shell");
      if (event.button !== 0 || !matchMedia("(min-width: 901px)").matches || shell.classList.contains(`${side}-collapsed`)) return;
      event.preventDefault();
      const startX = event.clientX;
      const startWidth = panelNodes[side].getBoundingClientRect().width;
      let moved = false;
      shell.classList.add("is-resizing");
      handle.classList.add("dragging");
      try { handle.setPointerCapture?.(event.pointerId); } catch { /* Fallback to window listeners. */ }

      function onMove(moveEvent) {
        const delta = side === "left" ? moveEvent.clientX - startX : startX - moveEvent.clientX;
        if (Math.abs(delta) > 1 && shell.classList.contains("wide-panels")) {
          panelToggleSetters["wide-panels"]?.(false, true);
        }
        moved = true;
        applyCustomPanelWidth(side, startWidth + delta, { persist: false });
      }

      function onFinish(endEvent) {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onFinish);
        window.removeEventListener("pointercancel", onFinish);
        shell.classList.remove("is-resizing");
        handle.classList.remove("dragging");
        try { handle.releasePointerCapture?.(endEvent.pointerId); } catch { /* Ignore capture release errors. */ }
        if (moved && customPanelWidths[side] !== null) {
          applyCustomPanelWidth(side, customPanelWidths[side], { persist: true });
          if (side === "right") refreshGraphAfterResize();
        }
      }

      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onFinish);
      window.addEventListener("pointercancel", onFinish);
    });

    handle.addEventListener("dblclick", () => {
      applyCustomPanelWidth(side, null, { persist: true });
      if (side === "right") requestAnimationFrame(() => refreshGraphAfterResize());
    });

    handle.addEventListener("keydown", event => {
      const shell = $("studio-shell");
      if (!matchMedia("(min-width: 901px)").matches || shell.classList.contains(`${side}-collapsed`)) return;
      if (event.key === "Home" || event.key === "Enter") {
        event.preventDefault();
        applyCustomPanelWidth(side, null, { persist: true });
        if (side === "right") requestAnimationFrame(() => refreshGraphAfterResize());
        return;
      }
      if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
      event.preventDefault();
      const step = event.shiftKey ? 48 : 16;
      const grow = (side === "left" && event.key === "ArrowRight") || (side === "right" && event.key === "ArrowLeft");
      if (shell.classList.contains("wide-panels")) panelToggleSetters["wide-panels"]?.(false, true);
      const current = panelNodes[side].getBoundingClientRect().width;
      applyCustomPanelWidth(side, current + (grow ? step : -step), { persist: true });
      if (side === "right") refreshGraphAfterResize();
    });
  }

  let resizeClampFrame = 0;
  window.addEventListener("resize", () => {
    if (resizeClampFrame) return;
    resizeClampFrame = requestAnimationFrame(() => {
      resizeClampFrame = 0;
      if (!matchMedia("(min-width: 901px)").matches) return;
      if (customPanelWidths.left !== null) applyCustomPanelWidth("left", customPanelWidths.left, { persist: false });
      if (customPanelWidths.right !== null) applyCustomPanelWidth("right", customPanelWidths.right, { persist: false });
    });
  });

  return {
    refreshGraphAfterResize,
    resetCustomPanelWidths,
  };
}
