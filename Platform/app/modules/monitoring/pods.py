"""Project-scoped Kubernetes Pod observations for the monitoring UI."""

from __future__ import annotations

import json
from typing import Any, Mapping

from app.json_store import mask_secrets
from app.modules.deployments.kubectl import run_kubectl


PHASE_LABELS = {
    "Pending": "Đang chờ",
    "Running": "Đang chạy",
    "Succeeded": "Hoàn tất",
    "Failed": "Thất bại",
    "Unknown": "Không xác định",
}


def _pod_reason(pod: Mapping[str, Any]) -> str:
    status = pod.get("status") or {}
    for container in (*status.get("initContainerStatuses", []), *status.get("containerStatuses", [])):
        state = container.get("state") or {}
        for key in ("waiting", "terminated"):
            detail = state.get(key) or {}
            if detail.get("reason") or detail.get("message"):
                return ": ".join(str(part) for part in (detail.get("reason"), detail.get("message")) if part)
    if status.get("reason") or status.get("message"):
        return ": ".join(str(part) for part in (status.get("reason"), status.get("message")) if part)
    for condition in status.get("conditions", []):
        if condition.get("type") in {"PodScheduled", "Ready"} and condition.get("status") == "False":
            if condition.get("reason") or condition.get("message"):
                return ": ".join(str(part) for part in (condition.get("reason"), condition.get("message")) if part)
    return ""


def _pod_observation(pod: Mapping[str, Any]) -> dict[str, Any]:
    metadata = pod.get("metadata") or {}
    status = pod.get("status") or {}
    containers = status.get("containerStatuses") or []
    ready_condition = next(
        (condition for condition in status.get("conditions", []) if condition.get("type") == "Ready"),
        None,
    )
    ready = ready_condition.get("status") == "True" if ready_condition else bool(containers) and all(
        container.get("ready") for container in containers
    )
    phase = str(status.get("phase") or "Unknown")
    return {
        "name": str(metadata.get("name") or ""),
        "uid": str(metadata.get("uid") or ""),
        "phase": phase,
        "phase_label": PHASE_LABELS.get(phase, phase),
        "ready": ready,
        "node": str((pod.get("spec") or {}).get("nodeName") or ""),
        "host_ip": str(status.get("hostIP") or ""),
        "restarts": sum(int(container.get("restartCount") or 0) for container in containers),
        "reason": str(mask_secrets(_pod_reason(pod))),
        "created_at": str(metadata.get("creationTimestamp") or ""),
    }


def collect_application_pods(application: Mapping[str, Any]) -> dict[str, Any]:
    """Read only the authorized application's Pods and their recent Events."""
    namespace = str(application["namespace"])
    selector = f"app.kubernetes.io/part-of={application['id']}"
    ok, output = run_kubectl(
        ["get", "pods", "-n", namespace, "-l", selector, "-o", "json"], timeout=15
    )
    if not ok:
        return {"pods": [], "events": [], "error": str(mask_secrets(output))}
    try:
        pods = [_pod_observation(item) for item in json.loads(output).get("items", [])]
    except (TypeError, ValueError):
        return {"pods": [], "events": [], "error": "Kubernetes trả về dữ liệu Pod không hợp lệ."}

    pod_names = {pod["name"] for pod in pods}
    pod_uids = {pod["uid"] for pod in pods if pod["uid"]}
    events: list[dict[str, Any]] = []
    event_error = ""
    if pod_names:
        events_ok, events_output = run_kubectl(
            ["get", "events", "-n", namespace, "--field-selector", "involvedObject.kind=Pod", "-o", "json"],
            timeout=15,
        )
        if events_ok:
            try:
                for item in json.loads(events_output).get("items", []):
                    involved = item.get("involvedObject") or {}
                    if involved.get("name") not in pod_names:
                        continue
                    if involved.get("uid") and pod_uids and involved["uid"] not in pod_uids:
                        continue
                    events.append({
                        "pod": str(involved.get("name") or ""),
                        "type": str(item.get("type") or "Normal"),
                        "reason": str(item.get("reason") or ""),
                        "message": str(mask_secrets(item.get("message") or "")),
                        "count": int(item.get("count") or 1),
                        "time": str(item.get("lastTimestamp") or item.get("eventTime")
                                    or (item.get("metadata") or {}).get("creationTimestamp") or ""),
                    })
            except (TypeError, ValueError):
                event_error = "Kubernetes trả về dữ liệu sự kiện không hợp lệ."
        else:
            event_error = str(mask_secrets(events_output))

    events.sort(key=lambda event: event["time"], reverse=True)
    return {"pods": pods, "events": events[:30], "error": "", "event_error": event_error}
