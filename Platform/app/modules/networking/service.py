from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy.exc import IntegrityError

from app.db import db
from app.models import ApplicationRoute


_DNS_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_RESERVED_CUSTOM_SUFFIXES = (
    "example.com", "example.net", "example.org", "localhost",
    "invalid", "test",
)


def cluster_public_address() -> str:
    configured = os.getenv("CLUSTER_PUBLIC_IP", "").strip()
    if configured:
        try:
            return str(ipaddress.ip_address(configured))
        except ValueError as exc:
            raise ValueError("CLUSTER_PUBLIC_IP không phải địa chỉ IP hợp lệ.") from exc
    try:
        result = subprocess.run(
            [
                "kubectl", "config", "view", "--minify", "-o",
                "jsonpath={.clusters[0].cluster.server}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        hostname = urlsplit(result.stdout.strip()).hostname or ""
        return str(ipaddress.ip_address(hostname)) if hostname else ""
    except (FileNotFoundError, subprocess.TimeoutExpired, ValueError):
        return ""


def automatic_hostname(application_id: str, service_name: str) -> str:
    address = cluster_public_address()
    if not address or ":" in address:
        raise ValueError(
            "Không xác định được public IPv4 của cluster. Hãy cấu hình CLUSTER_PUBLIC_IP."
        )
    prefix = f"{application_id}-{service_name}".strip("-")
    return f"{prefix}.{address.replace('.', '-')}.nip.io"


def validate_custom_domain(hostname: str) -> str:
    host = normalize_hostname(hostname)
    if host == "nip.io" or host.endswith(".nip.io"):
        raise ValueError(
            "Không nhập nip.io thủ công. Hãy để trống hostname để hệ thống tự tạo URL."
        )
    if any(host == suffix or host.endswith(f".{suffix}") for suffix in _RESERVED_CUSTOM_SUFFIXES):
        raise ValueError(
            "Domain này chỉ dùng để minh họa/kiểm thử và không thể cấp TLS. "
            "Hãy dùng domain bạn sở hữu hoặc để trống để nhận URL tự động."
        )
    address = cluster_public_address()
    try:
        lookup = subprocess.run(
            ["getent", "ahostsv4", host],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        resolved = {
            line.split()[0] for line in lookup.stdout.splitlines() if line.split()
        }
    except (FileNotFoundError, subprocess.TimeoutExpired):
        resolved = set()
    if not resolved:
        raise ValueError(
            f"Domain {host} chưa có DNS. Hãy tạo A record trỏ về {address or 'IP cluster'} trước."
        )
    if address and address not in resolved:
        raise ValueError(
            f"DNS của {host} đang trỏ tới {', '.join(sorted(resolved))}, "
            f"không phải IP cluster {address}."
        )
    return host


def normalize_hostname(value: str) -> str:
    hostname = str(value or "").strip().lower().rstrip(".")
    if not hostname:
        return ""
    if "://" in hostname or any(char in hostname for char in "/?#:"):
        raise ValueError("Hostname chỉ chứa tên miền, không gồm scheme, port hoặc path.")
    if hostname.startswith("*."):
        raise ValueError("B.1 chưa hỗ trợ wildcard domain.")
    try:
        hostname = hostname.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ValueError("Hostname không hợp lệ.") from exc
    if len(hostname) > 253 or len(hostname.split(".")) < 2:
        raise ValueError("Hostname phải là tên miền đầy đủ, ví dụ app.example.com.")
    if not all(_DNS_LABEL.fullmatch(label) for label in hostname.split(".")):
        raise ValueError("Hostname không đúng định dạng DNS.")
    return hostname


def normalize_path(value: str) -> str:
    path = str(value or "/").strip() or "/"
    if not path.startswith("/"):
        path = f"/{path}"
    if "?" in path or "#" in path or "//" in path:
        raise ValueError("Ingress path không được chứa query, fragment hoặc //.")
    if any(ord(char) < 32 or char.isspace() for char in path):
        raise ValueError("Ingress path không được chứa khoảng trắng hoặc ký tự điều khiển.")
    if len(path) > 1024:
        raise ValueError("Ingress path không được dài quá 1024 ký tự.")
    return path.rstrip("/") or "/"


def build_ingress(
    hostname: str,
    path: str = "/",
    tls: bool = True,
    cluster_issuer: str = "letsencrypt-prod",
    mode: str = "custom",
) -> dict[str, Any] | None:
    host = normalize_hostname(hostname)
    if not host:
        return None
    issuer = str(cluster_issuer or "letsencrypt-prod").strip()
    if not re.fullmatch(r"[a-z0-9](?:[-a-z0-9.]{0,251}[a-z0-9])?", issuer):
        raise ValueError("Tên ClusterIssuer không hợp lệ.")
    return {
        "host": host,
        "path": normalize_path(path),
        "path_type": "Prefix",
        "tls": bool(tls),
        "cluster_issuer": issuer,
        "mode": mode,
    }


def reserve_application_routes(
    project_id: int, application_id: str, services: list[dict[str, Any]]
) -> None:
    """Reserve routes transactionally before persisting an application payload."""
    requested: set[tuple[str, str]] = set()
    for service in services:
        ingress = service.get("ingress")
        if not isinstance(ingress, dict):
            continue
        key = (ingress["host"], ingress["path"])
        if key in requested:
            raise ValueError(f"Route {key[0]}{key[1]} bị khai báo trùng trong application.")
        requested.add(key)
        db.session.add(
            ApplicationRoute(
                project_id=int(project_id),
                application_id=application_id,
                service_name=str(service.get("name", "")),
                hostname=key[0],
                path=key[1],
                tls_enabled=bool(ingress.get("tls", True)),
            )
        )
    try:
        db.session.flush()
    except IntegrityError as exc:
        db.session.rollback()
        raise ValueError(
            "Hostname và path đã được application khác sử dụng. "
            "Hãy chọn domain hoặc path khác."
        ) from exc


def release_application_routes(application_id: str) -> None:
    ApplicationRoute.query.filter_by(application_id=application_id).delete(
        synchronize_session=False
    )
    db.session.commit()


def configure_service_route(
    application: dict[str, Any], service_name: str, hostname: str, path: str, tls: bool,
    automatic: bool = False,
) -> dict[str, Any]:
    """Add, replace or remove one service route and its database reservation."""
    import copy
    import os

    proposed = copy.deepcopy(application)
    service = next(
        (
            item for item in proposed.get("services", [])
            if str(item.get("name", "")) == service_name
        ),
        None,
    )
    if service is None or service.get("workload_type", "web") != "web":
        raise ValueError("Chỉ web/API service mới có thể cấu hình public route.")
    selected_hostname = (
        automatic_hostname(application["id"], service_name)
        if automatic else hostname
    )
    if selected_hostname and not automatic:
        selected_hostname = validate_custom_domain(selected_hostname)
    ingress = build_ingress(
        selected_hostname,
        path,
        tls,
        os.getenv("CERT_MANAGER_CLUSTER_ISSUER", "letsencrypt-prod"),
        "auto" if automatic else "custom",
    )
    if ingress:
        service["ingress"] = ingress
        service["public"] = True
        service["service_type"] = "ClusterIP"
        service["node_port"] = ""
    else:
        service.pop("ingress", None)
        service["public"] = False
        service["service_type"] = "ClusterIP"
        service["node_port"] = ""

    from app.modules.quotas.service import validate_application_replacement

    validate_application_replacement(application, proposed)
    ApplicationRoute.query.filter_by(
        application_id=application["id"], service_name=service_name
    ).delete(synchronize_session=False)
    if ingress:
        db.session.add(
            ApplicationRoute(
                project_id=int(application["project_id"]),
                application_id=application["id"],
                service_name=service_name,
                hostname=ingress["host"],
                path=ingress["path"],
                tls_enabled=bool(ingress["tls"]),
            )
        )
    try:
        db.session.flush()
    except IntegrityError as exc:
        db.session.rollback()
        raise ValueError(
            "Hostname và path đã được application khác sử dụng."
        ) from exc

    from app.modules.applications.service import save_application

    save_application(proposed)
    db.session.commit()
    return proposed


def application_network_status(application: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Return bounded, read-only Kubernetes/DNS status for configured routes."""
    from app.modules.deployments.kubectl import run_kubectl

    routed_services = [
        service for service in application.get("services", [])
        if isinstance(service.get("ingress"), dict)
    ]
    if not routed_services:
        return {}
    namespace = str(application.get("namespace", ""))
    selector = f"app.kubernetes.io/part-of={application['id']}"
    ingress_ok, ingress_output = run_kubectl(
        ["get", "ingress", "-n", namespace, "-l", selector, "-o", "json"],
        timeout=8,
    )
    certificate_ok, certificate_output = run_kubectl(
        ["get", "certificate", "-n", namespace, "-o", "json"],
        timeout=8,
    )
    cluster_address = ""
    cluster_ok, cluster_output = run_kubectl(
        ["config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"],
        timeout=5,
    )
    if cluster_ok:
        cluster_address = urlsplit(cluster_output.strip()).hostname or ""
    ingress_items: dict[str, dict[str, Any]] = {}
    certificate_items: dict[str, dict[str, Any]] = {}
    try:
        if ingress_ok:
            ingress_items = {
                item.get("metadata", {}).get("name", ""): item
                for item in json.loads(ingress_output).get("items", [])
            }
        if certificate_ok:
            certificate_items = {
                item.get("metadata", {}).get("name", ""): item
                for item in json.loads(certificate_output).get("items", [])
            }
    except (AttributeError, TypeError, ValueError):
        ingress_items = {}
        certificate_items = {}
    results: dict[str, dict[str, Any]] = {}
    for service in routed_services:
        ingress = service.get("ingress")
        if not isinstance(ingress, dict):
            continue
        service_name = str(service.get("name", ""))
        resource_name = f"{application['id']}-{service_name}"
        status: dict[str, Any] = {
            "url": ("https" if ingress.get("tls") else "http")
            + f"://{ingress['host']}{ingress['path']}",
            "ingress": "Pending",
            "certificate": "Disabled" if not ingress.get("tls") else "Pending",
            "dns": "Unknown",
            "message": "",
        }
        payload = ingress_items.get(resource_name)
        if payload:
            admitted = payload.get("status", {}).get("loadBalancer", {}).get("ingress", [])
            status["ingress"] = "Ready" if admitted else "Applied"
        elif ingress_ok:
            status["message"] = "Ingress chưa được deploy."
        else:
            status["ingress"] = "Unavailable"
            status["message"] = ingress_output[:200]

        if ingress.get("tls"):
            secret_name = ingress.get("tls_secret", f"{resource_name}-tls")
            certificate = certificate_items.get(secret_name)
            if certificate:
                conditions = certificate.get("status", {}).get("conditions", [])
                ready = next(
                    (item for item in conditions if item.get("type") == "Ready"), {}
                )
                status["certificate"] = (
                    "Ready" if ready.get("status") == "True" else "Pending"
                )
                if ready.get("message") and status["certificate"] != "Ready":
                    status["message"] = str(ready["message"])[:200]
            elif not certificate_ok and "the server doesn't have a resource type" not in certificate_output.lower():
                status["certificate"] = "Unavailable"

        try:
            lookup = subprocess.run(
                ["getent", "ahostsv4", ingress["host"]],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            addresses = {
                line.split()[0]
                for line in lookup.stdout.splitlines()
                if line.split()
            }
            if not addresses:
                status["dns"] = "Pending"
            elif cluster_address and cluster_address not in addresses:
                status["dns"] = "Mismatch"
                status["message"] = (
                    f"DNS đang trỏ tới {', '.join(sorted(addresses))}, không phải "
                    f"External IP của cluster {cluster_address}."
                )
            else:
                status["dns"] = "Ready"
            status["dns_addresses"] = sorted(
                {str(ipaddress.ip_address(address)) for address in addresses}
            )
            status["cluster_address"] = cluster_address
        except (OSError, ValueError, subprocess.TimeoutExpired):
            status["dns"] = "Pending"
        results[service_name] = status
    return results
