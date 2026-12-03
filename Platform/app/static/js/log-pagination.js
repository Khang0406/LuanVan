(function () {
  "use strict";

  const DEFAULT_PAGE_SIZE = 20;

  function positiveInteger(value, fallback) {
    const parsed = Number.parseInt(value, 10);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : fallback;
  }

  function createControls(container, pageSize, onOlder, onNewer) {
    const controls = document.createElement("div");
    controls.className = "log-pagination d-flex flex-wrap justify-content-between align-items-center gap-2 mt-3";

    const summary = document.createElement("span");
    summary.className = "small text-muted";
    summary.setAttribute("aria-live", "polite");

    const buttons = document.createElement("div");
    buttons.className = "btn-group btn-group-sm";

    const newer = document.createElement("button");
    newer.type = "button";
    newer.className = "btn btn-outline-secondary";
    newer.textContent = `${pageSize} log mới hơn`;
    newer.addEventListener("click", onNewer);

    const older = document.createElement("button");
    older.type = "button";
    older.className = "btn btn-outline-primary";
    older.textContent = `${pageSize} log cũ hơn`;
    older.addEventListener("click", onOlder);

    buttons.append(newer, older);
    controls.append(summary, buttons);
    const anchor = container.closest(".table-responsive") || container.closest("table") || container;
    anchor.insertAdjacentElement("afterend", controls);
    return { controls, summary, newer, older };
  }

  function initializeEntryPager(container) {
    const entries = Array.from(container.querySelectorAll(":scope [data-log-entry]"));
    const pageSize = positiveInteger(container.dataset.pageSize, DEFAULT_PAGE_SIZE);
    if (entries.length <= pageSize) {
      entries.forEach((entry) => { entry.hidden = false; });
      return;
    }

    const activeIndex = entries.findIndex((entry) => entry.matches(".active, [aria-current='true']"));
    let page = activeIndex >= 0 ? Math.floor(activeIndex / pageSize) : 0;
    let ui;

    function render() {
      const start = page * pageSize;
      const end = Math.min(start + pageSize, entries.length);
      entries.forEach((entry, index) => {
        entry.hidden = index < start || index >= end;
      });
      ui.summary.textContent = `Đang hiển thị ${start + 1}–${end} / ${entries.length} log`;
      ui.newer.disabled = page === 0;
      ui.older.disabled = end >= entries.length;
    }

    ui = createControls(
      container, pageSize,
      function () { page += 1; render(); },
      function () { page -= 1; render(); }
    );
    render();
  }

  function initializeLinePager(output) {
    const sourceId = output.dataset.logSource;
    const source = sourceId ? document.getElementById(sourceId) : null;
    if (!source) return;

    let raw;
    try {
      raw = JSON.parse(source.textContent);
    } catch (_error) {
      raw = source.textContent;
    }
    const lines = String(raw || "").replace(/\r\n/g, "\n").split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    const pageSize = positiveInteger(output.dataset.pageSize, DEFAULT_PAGE_SIZE);
    let page = 0;

    if (lines.length <= pageSize) {
      output.textContent = lines.join("\n");
      return;
    }

    let ui;
    function render() {
      const end = lines.length - (page * pageSize);
      const start = Math.max(0, end - pageSize);
      output.textContent = lines.slice(start, end).join("\n");
      ui.summary.textContent = `Đang hiển thị dòng ${start + 1}–${end} / ${lines.length}`;
      ui.newer.disabled = page === 0;
      ui.older.disabled = start === 0;
      output.scrollTop = output.scrollHeight;
    }

    ui = createControls(
      output, pageSize,
      function () { page += 1; render(); },
      function () { page -= 1; render(); }
    );
    render();
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-log-pager]").forEach(initializeEntryPager);
    document.querySelectorAll("[data-log-output]").forEach(initializeLinePager);
  });
}());
