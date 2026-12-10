"""Validate edits to an existing service without changing its identity or secrets."""

from copy import deepcopy
import re
from typing import Any, Mapping

from app.modules.quotas.service import (
    QuotaConfigurationError,
    cpu_to_millicores,
    memory_to_mib,
)

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_SENSITIVE_NAME = re.compile(r"PASS|SECRET|TOKEN|CREDENTIAL|AUTH|PRIVATE|KEY", re.I)
_PROBE_NAMES = ("startupProbe", "readinessProbe", "livenessProbe")


def editable_env(service: Mapping[str, Any]) -> str:
    """Never put stored secret-like values back into an HTML form."""
    return "\n".join(
        f"{item['name']}={item['value']}"
        for item in service.get("env", [])
        if isinstance(item, dict)
        and not _SENSITIVE_NAME.search(str(item.get("name", "")))
        and item.get("name") is not None
    )


def _parse_env(raw: str, service: Mapping[str, Any]) -> list[dict[str, str]]:
    if len(raw) > 16_384:
        raise ValueError("Danh sách biến môi trường quá dài.")
    reserved = {
        str(ref.get("name"))
        for field in ("config_refs", "secret_refs")
        for ref in service.get(field, [])
        if isinstance(ref, dict) and ref.get("name")
    }
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for line_number, line in enumerate(raw.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if "=" not in line:
            raise ValueError(f"Dòng biến môi trường {line_number} phải có dạng KEY=VALUE.")
        name, value = line.split("=", 1)
        name = name.strip()
        if not _ENV_NAME.fullmatch(name):
            raise ValueError(f"Tên biến môi trường ở dòng {line_number} không hợp lệ.")
        if _SENSITIVE_NAME.search(name):
            raise ValueError(f"{name} là dữ liệu nhạy cảm; hãy lưu bằng Secret.")
        if name in seen or name in reserved:
            raise ValueError(f"Biến môi trường {name} bị trùng.")
        if len(value) > 4096 or "\x00" in value:
            raise ValueError(f"Giá trị của {name} không hợp lệ hoặc quá dài.")
        seen.add(name)
        result.append({"name": name, "value": value})
    for item in service.get("env", []):
        if isinstance(item, dict) and _SENSITIVE_NAME.search(str(item.get("name", ""))):
            result.append(deepcopy(item))
    return result


def update_service_configuration(
    application: Mapping[str, Any], service_name: str, form: Mapping[str, str]
) -> dict[str, Any]:
    proposed = deepcopy(dict(application))
    service = next(
        (item for item in proposed.get("services", []) if item.get("name") == service_name),
        None,
    )
    if service is None:
        raise ValueError("Service không tồn tại trong application.")

    try:
        port = int(str(form.get("container_port", "")))
    except (TypeError, ValueError) as exc:
        raise ValueError("Cổng container phải là số nguyên từ 1 đến 65535.") from exc
    if not 1 <= port <= 65535:
        raise ValueError("Cổng container phải nằm trong khoảng 1 đến 65535.")

    resources = {}
    for key in ("cpu_request", "cpu_limit", "memory_request", "memory_limit"):
        value = str(form.get(key, "")).strip()
        if not value or len(value) > 32:
            raise ValueError(f"{key} không được để trống hoặc quá dài.")
        resources[key] = value
    try:
        cpu_request = cpu_to_millicores(resources["cpu_request"], "CPU request")
        cpu_limit = cpu_to_millicores(resources["cpu_limit"], "CPU limit")
        memory_request = memory_to_mib(resources["memory_request"], "RAM request")
        memory_limit = memory_to_mib(resources["memory_limit"], "RAM limit")
    except QuotaConfigurationError as exc:
        raise ValueError(str(exc)) from exc
    if min(cpu_request, cpu_limit, memory_request, memory_limit) <= 0:
        raise ValueError("CPU và RAM request/limit phải lớn hơn 0.")
    if cpu_request > cpu_limit or memory_request > memory_limit:
        raise ValueError("Request không được lớn hơn limit tương ứng.")

    mode = str(form.get("probe_mode", "")).strip()
    if mode not in {"off", "tcp", "http"}:
        raise ValueError("Kiểu health probe không hợp lệ.")
    path = str(form.get("health_path", "/")).strip() or "/"
    if mode == "http" and (not path.startswith("/") or len(path) > 256 or any(c.isspace() for c in path)):
        raise ValueError("Đường dẫn health check phải bắt đầu bằng / và không có khoảng trắng.")

    service.update(resources)
    service["container_port"] = port
    service["probe_mode"] = mode
    service["health_path"] = path
    service["env"] = _parse_env(str(form.get("env", "")), service)
    for probe_name in _PROBE_NAMES:
        service.pop(probe_name, None)
    if mode != "off":
        action = (
            {"type": "httpGet", "path": path, "port": port}
            if mode == "http" else {"type": "tcpSocket", "port": port}
        )
        service["startupProbe"] = {**action, "periodSeconds": 3, "timeoutSeconds": 2, "failureThreshold": 40}
        service["readinessProbe"] = {**action, "periodSeconds": 5, "timeoutSeconds": 2, "failureThreshold": 6}
        service["livenessProbe"] = {**action, "initialDelaySeconds": 15, "periodSeconds": 10, "timeoutSeconds": 2, "failureThreshold": 3}
    return proposed
