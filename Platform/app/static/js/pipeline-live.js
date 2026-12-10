(function () {
  "use strict";

  const terminal = new Set(["Success", "Failed", "Interrupted", "DevelopmentFallback"]);
  const runLabels = {
    Queued: "Đang chờ", Running: "Đang chạy", Success: "Thành công",
    Failed: "Thất bại", Interrupted: "Bị gián đoạn",
    DevelopmentFallback: "Dự phòng thử nghiệm"
  };
  const stageLabels = {
    Done: "Hoàn tất", Failed: "Thất bại", Pending: "Đang chờ",
    Planned: "Đã lên kế hoạch", Waiting: "Chờ xử lý", Running: "Đang chạy",
    Skipped: "Đã bỏ qua", Interrupted: "Bị gián đoạn"
  };

  function cleanLog(value) {
    return String(value || "").replace(/\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))/g, "");
  }

  function setBadge(badge, status, labels, kind) {
    if (!badge) return;
    const color = status === "Done" || status === "Success" ? "success"
      : status === "Failed" || status === "Interrupted" ? "danger"
      : ["Waiting", "Pending", "Planned", "Queued"].includes(status) ? "warning"
      : kind === "stage" && status === "Skipped" ? "secondary" : "info";
    badge.className = `badge text-bg-${color}`;
    badge.textContent = labels[status] || status || "—";
    badge.dataset.status = status || "";
  }

  function renderRun(card, run) {
    if (!run || run.id !== card.dataset.runId) return;
    setBadge(card.querySelector("[data-run-status]"), run.status, runLabels, "run");
    const retry = card.querySelector("[data-pipeline-retry]");
    if (retry) retry.hidden = !["Failed", "Interrupted"].includes(run.status);

    const stages = new Map((run.stages || []).map((stage) => [stage.name, stage]));
    card.querySelectorAll("[data-stage-name]").forEach((row) => {
      const stage = stages.get(row.dataset.stageName);
      if (!stage) return;
      setBadge(row.querySelector("[data-stage-status]"), stage.status, stageLabels, "stage");
      const message = row.querySelector("[data-stage-message]");
      if (message) message.textContent = cleanLog(stage.message);
      const time = row.querySelector("[data-stage-time]");
      if (time) time.textContent = stage.started_at
        ? `${stage.started_at}${stage.finished_at ? ` → ${stage.finished_at}` : ""}` : "-";
    });
  }

  function watchRun(card, useEvents) {
    const runId = card.dataset.runId;
    if (!runId || terminal.has(card.querySelector("[data-run-status]")?.dataset.status)) return;
    const url = `/api/v1/pipeline/${encodeURIComponent(runId)}`;
    let eventSource = null;
    let timer = null;
    let loading = false;
    let stopped = false;
    let lastEventAt = Date.now();

    function stop() {
      if (stopped) return;
      stopped = true;
      if (eventSource) {
        eventSource.close();
        eventSource = null;
      }
      if (timer) {
        clearInterval(timer);
        timer = null;
      }
      document.removeEventListener("visibilitychange", onVisibilityChange);
    }

    async function sync() {
      if (stopped || loading || document.hidden) return;
      loading = true;
      try {
        const response = await fetch(url, { credentials: "same-origin", cache: "no-store" });
        if (response.status === 401 || response.status === 403 || response.status === 404) {
          stop();
          return;
        }
        if (!response.ok) return;
        const body = await response.json();
        if (!body.data) return;
        renderRun(card, body.data);
        if (terminal.has(body.data.status)) stop();
      } catch (_error) {
        // The next interval retries after a temporary connection error.
      } finally {
        loading = false;
      }
    }

    function onVisibilityChange() {
      if (!document.hidden) sync();
    }

    sync(); // Recover events that happened before the browser subscribed.
    if (!stopped) {
      timer = setInterval(() => {
        if (!eventSource || Date.now() - lastEventAt > 10000) sync();
      }, 5000);
      document.addEventListener("visibilitychange", onVisibilityChange);
    }

    if (!stopped && useEvents && typeof EventSource !== "undefined") {
      eventSource = new EventSource(`${url}/events`);
      eventSource.onmessage = (event) => {
        try {
          const payload = JSON.parse(event.data);
          if (payload.event === "pipeline.stage" || payload.event === "pipeline.status") {
            lastEventAt = Date.now();
            sync();
          }
        } catch (_error) {
          // Ignore malformed events and use the durable API on the next poll.
        }
      };
      eventSource.onerror = () => {
        if (!eventSource) return;
        eventSource.close();
        eventSource = null; // Polling continues when Redis/SSE is unavailable.
      };
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const active = Array.from(document.querySelectorAll("[data-pipeline-live]"))
      .filter((card) => !terminal.has(card.querySelector("[data-run-status]")?.dataset.status));
    active.forEach((card, index) => watchRun(card, index < 3));
  });
}());
