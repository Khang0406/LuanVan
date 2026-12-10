"""Present command output without terminal control codes or noisy build tails."""

from __future__ import annotations

import re


_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_DOCKER_PREFIX = re.compile(r"^#\d+(?:\s+\d+(?:\.\d+)?)?\s*")
_IMPORT_ERROR = re.compile(r"Could not resolve\s+.+\s+in\s+\S+", re.IGNORECASE)
_ERROR_LINE = re.compile(
    r"(?:^|\s)(?:\[ERROR\]|ERROR:|error during build:|npm ERR!|failed to solve:|Module not found\.|permission denied|no such file)",
    re.IGNORECASE,
)
_ROLLOUT_WAIT = re.compile(
    r'Waiting for (deployment|statefulset) "([^"]+)" rollout to finish: '
    r'(\d+) of (\d+) updated replicas are available\.\.\.',
    re.IGNORECASE,
)


def clean_log(value: object) -> str:
    """Strip ANSI formatting so stored and new logs render consistently."""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    return _ANSI_ESCAPE.sub("", text)


def translate_kubectl_error(value: object) -> str:
    """Translate common kubectl rollout/probe errors shown to Web users."""
    message = clean_log(value)
    message = _ROLLOUT_WAIT.sub(
        lambda match: (
            f"{match.group(1).capitalize()} {match.group(2)}: "
            f"{match.group(3)}/{match.group(4)} Pod sẵn sàng."
        ),
        message,
    )
    replacements = (
        ("rollout thất bại:", "triển khai chưa sẵn sàng:"),
        ("error: timed out waiting for the condition", "Quá thời gian chờ Pod sẵn sàng."),
        ("Startup probe failed:", "Kiểm tra khởi động thất bại:"),
        ("Readiness probe failed:", "Kiểm tra sẵn sàng thất bại:"),
        ("Liveness probe failed:", "Kiểm tra hoạt động thất bại:"),
        ("connect: connection refused", "kết nối bị từ chối"),
    )
    for original, translated in replacements:
        message = message.replace(original, translated)
    return message


def summarize_build_failure(service_name: str, output: str) -> str:
    """Select the useful cause while retaining the full output in the job log."""
    lines = [
        _DOCKER_PREFIX.sub("", line).strip()
        for line in clean_log(output).splitlines()
    ]
    lines = [line for line in lines if line]
    specific = next((line for line in lines if _IMPORT_ERROR.search(line)), None)
    if not specific:
        errors = [line for line in lines if _ERROR_LINE.search(line)]
        specific = errors[0] if errors else (lines[-1] if lines else "Không có output từ Docker.")
    return (
        f"Build {service_name} thất bại: {specific[:500]}\n"
        "Xem Nhật ký tác vụ để đọc log đầy đủ."
    )


def pipeline_stage_message(stage: dict, run: dict) -> str:
    """Show a concise cause for old BUILD runs whose message was cut mid-ANSI."""
    message = str(stage.get("message") or stage.get("note") or "")
    if stage.get("name") == "BUILD" and stage.get("status") == "Failed":
        match = re.search(r"Docker build failed for ([^:\n]+):", message)
        if match:
            service_name = match.group(1)
            output = (run.get("build_outputs") or {}).get(service_name)
            if output:
                return summarize_build_failure(service_name, output)
    if stage.get("name") == "VERIFY" and stage.get("status") == "Failed":
        return translate_kubectl_error(message)
    return clean_log(message)


def short_cluster_name(value: object) -> str:
    """Keep legacy cluster IDs intact in storage while shortening the UI label."""
    name = str(value or "")
    if re.fullmatch(r"cluster-\d{12}", name):
        return f"k3s-{name[-6:]}"
    return name or "—"
