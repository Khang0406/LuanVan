import json
import base64
import subprocess
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.modules.applications.service import add_activity, save_application
from app.modules.deployments.manifest import write_manifest
from app.modules.pipeline.build import _get_registry_config, _has_valid_registry_credentials
from app.json_store import mask_secrets
from app.log_format import translate_kubectl_error
from app.secret_store import get_secret_map


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def run_kubectl(args: list[str], timeout: int = 60, stdin: str = "") -> tuple[bool, str]:
    command = ["kubectl", *args]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            input=stdin if stdin else None,
        )
        output = (completed.stdout + completed.stderr).strip()
        return completed.returncode == 0, output
    except subprocess.TimeoutExpired:
        return False, f"kubectl timeout sau {timeout} giây: {' '.join(command)}"
    except FileNotFoundError:
        return False, "Không tìm thấy kubectl trên máy chạy platform."


def deploy_application(application: dict[str, Any]) -> tuple[bool, str]:
    """Deploy application to K3s cluster.

    For GitHub-sourced applications, the pipeline must have already built
    Docker images and updated service.image fields. If no image is set on
    the first service, the deployment is rejected.
    """
    # Verify at least one service has an image
    services = application.get("services", [])
    if not services:
        return False, "Application has no services defined"

    primary_image = services[0].get("image", "")
    if not primary_image:
        add_activity(
            application,
            "DEPLOY",
            "Chưa có Docker image — hãy trigger pipeline để build từ GitHub source trước.",
            "Planned",
        )
        application["status"] = "Pending Build"
        save_application(application)
        return False, "Chưa có Docker image cho application. Vui lòng trigger pipeline từ CI/CD để build trước."

    namespace_ok, namespace_message = ensure_application_namespace(application)
    if not namespace_ok:
        return False, f"Không tạo được namespace: {namespace_message}"

    registry_config = _get_registry_config(application)
    if _has_valid_registry_credentials(registry_config):
        secret_ok, secret_message = ensure_registry_pull_secret(application, registry_config)
        if not secret_ok:
            return False, f"Không tạo được imagePullSecret: {secret_message}"
        application["image_pull_secret"] = f"{application['id']}-registry"

    manifest_path = write_manifest(application)
    add_activity(application, "MANIFEST", f"Generated Kubernetes manifest: {manifest_path}", "Done")

    # K3s clusters installed by this platform can use a self-signed API server
    # certificate. `kubectl apply` tries to download the OpenAPI schema for
    # client-side validation before applying resources; with an untrusted/self-
    # signed certificate this fails before the manifest reaches the cluster.
    # Server-side validation/admission still happens on the API server, while
    # this flag prevents the local OpenAPI download from blocking deployment.
    #
    # Pre-flight cluster health check — verify API server is reachable
    # before attempting apply. This is critical after deleteworkload
    # operations which can temporarily destabilize single-node K3s.
    for preflight_attempt in range(1, 4):
        health_ok, _ = run_kubectl(["cluster-info"], timeout=15)
        if health_ok:
            break
        if preflight_attempt < 3:
            time.sleep(15)

    # Retry up to 5 times with backoff to handle intermittent connectivity
    # issues (TLS timeout, connection refused, API server temporarily
    # unavailable after delete operations).
    max_retries = 5
    last_output = ""
    for attempt in range(1, max_retries + 1):
        success, output = run_kubectl(["apply", "--validate=false", "-f", str(manifest_path)], timeout=90)
        if success:
            application["status"] = "Running"
            application["last_deployed_at"] = _now()
            application["url"] = discover_application_url(application)
            add_activity(application, "DEPLOY", "Deploy application lên K3s thành công.", "Done")
            save_application(application)
            return True, output

        last_output = output
        # Detect any network/server-side error that should be retried
        is_retryable = any(phrase in output.lower() for phrase in [
            "tls handshake timeout",
            "connection refused",
            "no such host",
            "error when retrieving current configuration",
            "i/o timeout",
            "context deadline exceeded",
            "unable to connect to the server",
            "server was unable to respond",
            "eof",
            "connection reset by peer",
            "tls: first record does not look like a tls handshake",
            "dial tcp",
            "connect:",
        ])
        if is_retryable and attempt < max_retries:
            wait = min(attempt * 10, 30)  # 10s, 20s, 30s, 30s
            time.sleep(wait)
            continue
        break

    application["status"] = "Deploy Failed"
    add_activity(application, "DEPLOY", f"Deploy application thất bại sau {max_retries} lần thử: {last_output[:300]}", "Failed")
    save_application(application)
    return False, last_output


def ensure_application_namespace(application: dict[str, Any]) -> tuple[bool, str]:
    """Create the application namespace before applying namespaced resources."""
    namespace = application["namespace"]
    manifest = json.dumps({
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": namespace,
            "labels": {
                "managed-by": "luanvan-platform",
                "platform/application": application["id"],
            },
        },
    })
    success, output = run_kubectl(
        ["apply", "--validate=false", "-f", "-"], timeout=45, stdin=manifest
    )
    return success, "namespace applied" if success else output


def ensure_registry_pull_secret(
    application: dict[str, Any], registry_config: dict[str, str]
) -> tuple[bool, str]:
    """Apply dockerconfigjson through stdin so credentials never enter argv."""
    registry = registry_config.get("registry") or "https://index.docker.io/v1/"
    username = registry_config.get("username", "")
    credential = registry_config.get("password") or registry_config.get("token", "")
    if not username or not credential:
        return False, "Thiếu username hoặc credential."
    auth = base64.b64encode(f"{username}:{credential}".encode()).decode()
    docker_config = json.dumps({
        "auths": {registry: {"username": username, "password": credential, "auth": auth}}
    }, separators=(",", ":"))
    encoded_config = base64.b64encode(docker_config.encode()).decode()
    secret_name = f"{application['id']}-registry"
    manifest = f"""apiVersion: v1
kind: Secret
metadata:
  name: {secret_name}
  namespace: {application['namespace']}
  labels:
    app.kubernetes.io/part-of: {application['id']}
type: kubernetes.io/dockerconfigjson
data:
  .dockerconfigjson: {encoded_config}
"""
    success, output = run_kubectl(
        ["apply", "--validate=false", "-f", "-"], timeout=45, stdin=manifest
    )
    return success, "imagePullSecret applied" if success else output


def _rollout_pod_diagnostic(namespace: str, workload_name: str, port: int) -> str:
    """Include the Pod's current failure reason when a rollout times out."""
    pods_ok, pods_output = run_kubectl(
        ["get", "pods", "-n", namespace, "-l", f"app.kubernetes.io/name={workload_name}", "-o", "json"],
        timeout=15,
    )
    if not pods_ok:
        return ""
    try:
        pods = json.loads(pods_output).get("items", [])
    except (json.JSONDecodeError, AttributeError):
        return ""
    if not pods:
        return "Chưa có Pod được tạo; kiểm tra sự kiện và quota của namespace."

    pod = pods[0]
    pod_name = pod.get("metadata", {}).get("name", workload_name)
    statuses = pod.get("status", {}).get("containerStatuses") or []
    for status in statuses:
        waiting = status.get("state", {}).get("waiting") or {}
        if waiting.get("reason"):
            reason = waiting["reason"]
            detail = waiting.get("message", "")
            return f"Pod {pod_name}: {reason}" + (f" — {detail[:240]}" if detail else ".")

    events_ok, events_output = run_kubectl(
        ["get", "events", "-n", namespace, "--field-selector", f"involvedObject.name={pod_name}", "-o", "json"],
        timeout=15,
    )
    if events_ok:
        try:
            warnings = [
                event for event in json.loads(events_output).get("items", [])
                if event.get("type") == "Warning"
            ]
        except (json.JSONDecodeError, AttributeError):
            warnings = []
        if warnings:
            recent = max(
                warnings,
                key=lambda event: event.get("lastTimestamp") or event.get("eventTime") or "",
            )
            detail = translate_kubectl_error(recent.get("message", ""))
            hint = f" Kiểm tra cổng container/probe {port}." if "kết nối bị từ chối" in detail else ""
            return f"Pod {pod_name}: {detail[:350]}{hint}"

    restart_count = sum(int(item.get("restartCount", 0) or 0) for item in statuses)
    return f"Pod {pod_name} chưa Ready; đã khởi động lại {restart_count} lần."


def verify_application(
    application: dict[str, Any], timeout_seconds: int = 120
) -> tuple[bool, str, dict[str, Any]]:
    """Verify rollouts, replicas, pods, Services, URL and optional health paths."""
    namespace = application["namespace"]
    details: dict[str, Any] = {"services": [], "url": ""}
    errors: list[str] = []
    required_services = [
        service for service in application.get("services", [])
        if service.get("required", True)
    ]
    databases = application.get("databases", [])
    for database in databases:
        if not isinstance(database, dict) or not database.get("required", True):
            continue
        required_services.append({
            "name": database.get("name", "mysql"),
            "required": True,
            "replicas": database.get("replicas", 1),
            "service_type": "ClusterIP",
            "container_port": database.get("port", 3306),
            "health_path": "",
            "requires_service": True,
            "workload_kind": (
                "statefulset"
                if database.get("kind", "StatefulSet") == "StatefulSet"
                else "deployment"
            ),
        })
    managed_database = application.get("managed_database")
    if not databases and managed_database and managed_database.get("required", True):
        required_services.append({
            "name": managed_database.get("name", "mysql"),
            "required": True,
            "replicas": managed_database.get("replicas", 1),
            "service_type": managed_database.get("service_type", "ClusterIP"),
            "container_port": managed_database.get("container_port", 3306),
            "health_path": "",
            "requires_service": True,
            "workload_kind": (
                "deployment"
                if managed_database.get("kind") == "Deployment"
                or managed_database.get("statefulset") is False
                else "statefulset"
            ),
        })
    if not required_services:
        return False, "Application không có required service để verify.", details

    # Workloads start concurrently, but dependency-bound services may spend
    # most of the global window waiting for a first-time database image/PVC/SQL
    # initialization. Dividing the timeout by the number of services creates a
    # false failure (for example 180s becomes only 90s for web + database).
    # Give every rollout the configured readiness window.
    per_service_timeout = max(10, timeout_seconds)
    for service in required_services:
        name = f"{application['id']}-{service['name']}"
        service_detail: dict[str, Any] = {"name": service["name"], "ready": False}
        workload_kind = service.get("workload_kind") or (
            "statefulset" if service.get("statefulset") else "deployment"
        )
        rollout_ok, rollout_output = run_kubectl(
            ["rollout", "status", f"{workload_kind}/{name}", "-n", namespace,
             f"--timeout={per_service_timeout}s"],
            timeout=per_service_timeout + 10,
        )
        if not rollout_ok:
            diagnostic = _rollout_pod_diagnostic(
                namespace, name, int(service.get("container_port", 80))
            )
            message = f"{name}: triển khai chưa sẵn sàng: {translate_kubectl_error(rollout_output)}"
            if diagnostic:
                message += f"\n{diagnostic}"
            errors.append(message)
            details["services"].append(service_detail)
            continue

        deployment_ok, deployment_output = run_kubectl(
            ["get", workload_kind, name, "-n", namespace, "-o", "json"], timeout=30
        )
        if not deployment_ok:
            errors.append(f"{name}: không đọc được {workload_kind}: {deployment_output}")
            details["services"].append(service_detail)
            continue
        try:
            deployment = json.loads(deployment_output)
        except json.JSONDecodeError:
            errors.append(f"{name}: kubectl trả về Deployment JSON không hợp lệ.")
            details["services"].append(service_detail)
            continue
        expected = int(deployment.get("spec", {}).get("replicas", service.get("replicas", 1)))
        status = deployment.get("status", {})
        ready = int(status.get("readyReplicas", 0) or 0)
        available = int(
            status.get(
                "availableReplicas",
                status.get("readyReplicas", 0) if workload_kind == "statefulset" else 0,
            )
            or 0
        )
        updated = int(status.get("updatedReplicas", 0) or 0)
        service_detail.update({
            "expected_replicas": expected,
            "ready_replicas": ready,
            "available_replicas": available,
            "updated_replicas": updated,
        })
        if min(ready, available, updated) < expected:
            errors.append(
                f"{name}: replicas chưa ready (expected={expected}, ready={ready}, "
                f"available={available}, updated={updated})."
            )

        pods_ok, pods_output = run_kubectl(
            ["get", "pods", "-n", namespace, "-l", f"app.kubernetes.io/name={name}",
             "-o", "json"],
            timeout=30,
        )
        if not pods_ok:
            errors.append(f"{name}: không đọc được Pods: {pods_output}")
        else:
            try:
                pods = json.loads(pods_output).get("items", [])
                ready_pods = sum(
                    1 for pod in pods
                    if pod.get("status", {}).get("phase") == "Running"
                    and pod.get("status", {}).get("containerStatuses")
                    and all(item.get("ready") for item in pod["status"]["containerStatuses"])
                )
                service_detail["ready_pods"] = ready_pods
                if ready_pods < expected:
                    errors.append(f"{name}: chỉ {ready_pods}/{expected} pod/container Ready.")
            except json.JSONDecodeError:
                errors.append(f"{name}: kubectl trả về Pod JSON không hợp lệ.")

        requires_service = service.get(
            "requires_service",
            service.get("workload_type", "web") in {"web", "internal"},
        )
        if requires_service:
            svc_ok, svc_output = run_kubectl(
                ["get", "service", name, "-n", namespace, "-o", "json"], timeout=30
            )
            if not svc_ok:
                errors.append(f"{name}: Service không tồn tại: {svc_output}")

        service_detail["ready"] = not any(error.startswith(f"{name}:") for error in errors)
        details["services"].append(service_detail)

    public_services = [
        service for service in required_services
        if service.get("service_type", "ClusterIP") in {"NodePort", "LoadBalancer"}
    ]
    if public_services:
        url = discover_application_url(application)
        details["url"] = url
        if not url:
            errors.append("Không tìm thấy public URL cho NodePort/LoadBalancer service.")
        else:
            for service in public_services:
                health_path = service.get("health_path", "")
                if not health_path:
                    continue
                try:
                    import requests

                    parsed_url = urlsplit(url)
                    public_origin = urlunsplit(
                        (parsed_url.scheme, parsed_url.netloc, "", "", "")
                    )
                    response = requests.get(
                        f"{public_origin.rstrip('/')}/{health_path.lstrip('/')}",
                        timeout=int(service.get("health_timeout_seconds", 10)),
                    )
                    if response.status_code >= 400:
                        errors.append(
                            f"{service['name']}: health endpoint trả HTTP {response.status_code}."
                        )
                except Exception as exc:
                    errors.append(f"{service['name']}: health endpoint thất bại: {exc}")

    if errors:
        return False, "\n".join(errors), details
    summary = "; ".join(
        f"{item['name']} {item.get('ready_replicas', 0)}/{item.get('expected_replicas', 0)} ready"
        for item in details["services"]
    )
    if details["url"]:
        summary += f"; URL={details['url']}"
    return True, summary, details


def _run_kubectl_with_retry(args: list[str], timeout: int = 60, max_retries: int = 3) -> tuple[bool, str]:
    """Run a kubectl command with retry on transient TLS / connectivity errors."""
    _RETRYABLE = (
        "tls handshake timeout",
        "connection refused",
        "no such host",
        "i/o timeout",
        "context deadline exceeded",
        "unable to connect to the server",
        "eof",
        "connection reset by peer",
        "dial tcp",
        "connect:",
        "tls: first record does not look like a tls handshake",
    )
    last_ok, last_out = False, ""
    for attempt in range(1, max_retries + 1):
        ok, out = run_kubectl(args, timeout=timeout)
        if ok:
            return True, out
        last_ok, last_out = ok, out
        if any(phrase in out.lower() for phrase in _RETRYABLE) and attempt < max_retries:
            time.sleep(min(attempt * 10, 30))
            continue
        break
    return last_ok, last_out


def preserve_allocated_node_ports(application: dict[str, Any]) -> bool:
    """Persist auto-allocated NodePorts before a Service is deleted/recreated."""
    changed = False
    namespace = application["namespace"]
    for service in application.get("services", []):
        if service.get("service_type") != "NodePort" or service.get("node_port"):
            continue
        name = f"{application['id']}-{service['name']}"
        success, output = run_kubectl(
            ["get", "service", name, "-n", namespace, "-o", "json"], timeout=20
        )
        if not success:
            continue
        try:
            ports = json.loads(output).get("spec", {}).get("ports", [])
        except json.JSONDecodeError:
            continue
        node_port = ports[0].get("nodePort") if ports else None
        if node_port:
            service["node_port"] = str(node_port)
            changed = True
    if changed:
        add_activity(
            application, "CONFIG",
            "Đã lưu NodePort được Kubernetes cấp để giữ URL ổn định khi redeploy.", "Done",
        )
        save_application(application)
    return changed


def delete_application_workloads(application: dict[str, Any]) -> tuple[bool, str]:
    """Delete all K3s resources for an application (service → deploy → HPA → PVC → pod).

    NOTE: Does NOT delete the namespace itself — only cleans resources inside it.
    Deleting the namespace causes a race condition where the redeploy creates resources
    before the old namespace finishes terminating, resulting in 0 running pods at VERIFY.

    Each step retries up to 3 times on transient TLS / connectivity errors so that
    intermittent K3s API-server hiccups don't leave resources orphaned.
    """
    namespace = application["namespace"]
    logs: list[str] = []
    all_ok = True
    preserve_allocated_node_ports(application)

    # Pre-flight: wait for API server to become reachable (up to ~45 s)
    for preflight_attempt in range(1, 4):
        health_ok, _ = run_kubectl(["cluster-info"], timeout=15)
        if health_ok:
            break
        if preflight_attempt < 3:
            time.sleep(15)

    # 1) Delete Service first (top-level resource that can block recreating)
    for svc in application.get("services", []):
        name = f"{application['id']}-{svc['name']}"
        ok, out = _run_kubectl_with_retry(["delete", "svc", name, "-n", namespace, "--ignore-not-found=true"], timeout=30)
        if not ok:
            all_ok = False
        logs.append(f"svc/{name}: {out[:100]}")
        # Also delete by label selector as fallback
        _run_kubectl_with_retry(["delete", "svc", "-n", namespace, "-l", f"app.kubernetes.io/name={name}", "--ignore-not-found=true"], timeout=20)

    # 2) Delete Deployment
    for svc in application.get("services", []):
        name = f"{application['id']}-{svc['name']}"
        ok, out = _run_kubectl_with_retry(["delete", "deploy", name, "-n", namespace, "--ignore-not-found=true"], timeout=30)
        if not ok:
            all_ok = False
        logs.append(f"deploy/{name}: {out[:100]}")
        _run_kubectl_with_retry(["delete", "deploy", "-n", namespace, "-l", f"app.kubernetes.io/name={name}", "--ignore-not-found=true"], timeout=20)

    # 3) Delete HPA if any
    for svc in application.get("services", []):
        if svc.get("autoscaling"):
            name = f"{application['id']}-{svc['name']}"
            _run_kubectl_with_retry(["delete", "hpa", name, "-n", namespace, "--ignore-not-found=true"], timeout=20)

    # 4) Delete only explicitly disposable PVCs. Managed database claims do
    # not carry this label and must survive a redeploy.
    disposable_pvc_selector = (
        f"app.kubernetes.io/part-of={application['id']},"
        "platform/retain-policy=Delete"
    )
    _run_kubectl_with_retry(
        ["patch", "-n", namespace, "-l", disposable_pvc_selector,
         "pvc", "-p", '{"metadata":{"finalizers":null}}', "--type=merge", "--ignore-not-found=true"],
        timeout=20,
    )
    ok_pvc, out_pvc = _run_kubectl_with_retry(
        ["delete", "pvc", "-n", namespace, "-l", disposable_pvc_selector,
         "--ignore-not-found=true", "--force", "--grace-period=0"],
        timeout=30,
    )
    logs.append(f"pvc: {out_pvc[:100]}")
    app_selector = f"app.kubernetes.io/part-of={application['id']}"
    # Managed databases and auxiliary resources are also app-scoped. Label
    # deletion is safe in the shared project namespace and leaves quota/policy
    # objects (which carry only platform/project-id) untouched.
    for resource in (
        "statefulset", "job", "configmap", "secret", "ingress",
        "middlewares.traefik.io",
    ):
        _run_kubectl_with_retry(
            ["delete", resource, "-n", namespace, "-l", app_selector,
             "--ignore-not-found=true"],
            timeout=30,
        )
    ok_pod, out_pod = _run_kubectl_with_retry(
        ["delete", "pod", "-n", namespace, "-l", app_selector,
         "--ignore-not-found=true", "--force", "--grace-period=0"],
        timeout=30,
    )
    logs.append(f"pod: {out_pod[:100]}")

    # 5) Wait for all pods to actually terminate before proceeding.
    #    Without this, new deployments create pods alongside old stuck ones,
    #    causing multiple Pending pods that prevent the service from working.
    for wait_attempt in range(12):  # up to 60s total
        ok_pods, pod_json = run_kubectl(
            ["get", "pods", "-n", namespace, "-l", f"app.kubernetes.io/part-of={application['id']}",
             "-o", "jsonpath={.items[*].metadata.name}"],
            timeout=10,
        )
        if ok_pods and pod_json.strip():
            time.sleep(5)
        else:
            break  # no pods left, good
    # If app pods still exist after 60s, hard-delete only those labeled for this app.
    for retry_pass in range(2):
        ok_pods, pod_json = run_kubectl(
            ["get", "pods", "-n", namespace, "-l", f"app.kubernetes.io/part-of={application['id']}",
             "-o", "jsonpath={.items[*].metadata.name}"],
            timeout=10,
        )
        if not ok_pods or not pod_json.strip():
            break
        _run_kubectl_with_retry(
            ["delete", "pod", "-n", namespace, "-l", app_selector,
             "--ignore-not-found=true", "--force", "--grace-period=0"],
            timeout=30, max_retries=2,
        )
        time.sleep(5)

    # 6) Delete ConfigMaps that may have been created by the pipeline (e.g. init-sql)
    #    Keep namespace alive − redeploy will reuse it.
    _run_kubectl_with_retry(
        ["delete", "configmap", "-n", namespace, "-l", f"app.kubernetes.io/part-of={application['id']}", "--ignore-not-found=true"],
        timeout=30,
    )

    output = "\n".join(logs)
    if all_ok:
        application["status"] = "Deleted"
        application["url"] = ""
        add_activity(application, "DELETE", "Đã xoá workloads của application khỏi K3s (keeping namespace).", "Done")
    else:
        add_activity(application, "DELETE", f"Xoá workloads có lỗi: {output[:300]}", "Warning")
    save_application(application)
    return all_ok, output


def restart_application(application: dict[str, Any]) -> tuple[bool, str]:
    namespace = application["namespace"]
    outputs: list[str] = []
    all_success = True

    for service in application.get("services", []):
        deployment_name = f"{application['id']}-{service['name']}"
        success, output = run_kubectl(["rollout", "restart", f"deployment/{deployment_name}", "-n", namespace])
        all_success = all_success and success
        outputs.append(output)

    if all_success:
        add_activity(application, "RESTART", "Restart rollout cho tất cả deployment thành công.", "Done")
    else:
        add_activity(application, "RESTART", "Có deployment restart thất bại.", "Failed")
    save_application(application)
    return all_success, "\n".join(outputs)


def scale_application(
    application: dict[str, Any], replicas: int, service_name: str = ""
) -> tuple[bool, str]:
    if not isinstance(replicas, int) or replicas < 0:
        return False, "Replica phải là số nguyên không âm."
    namespace = application["namespace"]
    outputs: list[str] = []
    all_success = True

    services = application.get("services", [])
    targets = [
        service for service in services
        if not service_name or str(service.get("name", "")) == service_name
    ]
    if not targets:
        return False, f"Service '{service_name}' không tồn tại trong application."
    autoscaled = [
        str(service.get("name", "")) for service in targets
        if service.get("autoscaling")
    ]
    if autoscaled:
        return False, (
            "Không thể scale thủ công service đang bật HPA: "
            + ", ".join(autoscaled)
            + ". Hãy tắt autoscaling hoặc thay đổi cấu hình HPA."
        )

    scaled_services: list[str] = []
    for service in targets:
        deployment_name = f"{application['id']}-{service['name']}"
        success, output = run_kubectl([
            "scale", f"deployment/{deployment_name}",
            f"--replicas={replicas}", "-n", namespace,
        ])
        all_success = all_success and success
        outputs.append(f"{service['name']}: {output}")
        # Persist only the deployments that Kubernetes actually accepted. A
        # partial failure must not claim every service reached the new size.
        if success:
            service["replicas"] = replicas
            scaled_services.append(str(service["name"]))

    target_label = service_name or "tất cả service"
    if all_success:
        add_activity(
            application, "SCALE",
            f"Scale {target_label} lên {replicas} replica thành công.", "Done",
        )
    else:
        add_activity(
            application, "SCALE",
            f"Scale {target_label} lên {replicas} replica chưa hoàn tất. "
            f"Đã cập nhật: {', '.join(scaled_services) or 'không có'}.", "Failed",
        )
    if scaled_services:
        save_application(application)
    return all_success, "\n".join(outputs)


def get_application_log_options(application: dict[str, Any]) -> list[dict[str, Any]]:
    """Return selectable service/pod/container targets owned by an application."""
    namespace = application["namespace"]
    success, output = run_kubectl([
        "get", "pods", "-n", namespace,
        "-l", f"app.kubernetes.io/part-of={application['id']}", "-o", "json",
    ])
    if not success:
        return []
    try:
        items = json.loads(output).get("items", [])
    except (json.JSONDecodeError, TypeError):
        return []
    options: list[dict[str, Any]] = []
    for item in items:
        metadata = item.get("metadata", {})
        pod_name = metadata.get("name", "")
        app_name = metadata.get("labels", {}).get("app.kubernetes.io/name", "")
        service = app_name.removeprefix(f"{application['id']}-")
        containers = [c.get("name", "") for c in item.get("spec", {}).get("containers", [])]
        options.append({"service": service, "pod": pod_name, "containers": containers})
    return sorted(options, key=lambda row: (row["service"], row["pod"]))


def get_application_logs(
    application: dict[str, Any],
    tail: int = 120,
    service: str = "",
    pod: str = "",
    container: str = "",
    since: str = "1h",
) -> tuple[bool, str]:
    namespace = application["namespace"]
    outputs: list[str] = []
    all_success = True
    tail = max(1, min(int(tail), 2000))
    allowed_since = {"15m", "30m", "1h", "6h", "24h"}
    since = since if since in allowed_since else "1h"
    options = get_application_log_options(application)
    selected = [
        option for option in options
        if (not service or option["service"] == service)
        and (not pod or option["pod"] == pod)
        and (not container or container in option["containers"])
    ]

    if not selected:
        return False, "Không tìm thấy pod/container hợp lệ thuộc application."

    for option in selected:
        containers = [container] if container else option["containers"]
        for container_name in containers:
            args = [
                "logs", option["pod"], "-n", namespace, "-c", container_name,
                f"--tail={tail}", f"--since={since}", "--timestamps=true",
            ]
            success, output = run_kubectl(args, timeout=45)
            all_success = all_success and success
            safe_output = str(mask_secrets(output))
            for secret_value in get_secret_map(application["id"]).values():
                if secret_value:
                    safe_output = safe_output.replace(secret_value, "***")
            outputs.append(
                f"### {option['service']} / {option['pod']} / {container_name}\n{safe_output}"
            )

    add_activity(application, "LOGS", "Người dùng truy vấn runtime logs của application.", "Done" if all_success else "Warning")
    save_application(application)
    return all_success, "\n\n".join(outputs)


def get_application_status(application: dict[str, Any]) -> dict[str, Any]:
    namespace = application["namespace"]
    result: dict[str, Any] = {
        "deployments": [],
        "pods": [],
        "services": [],
        "raw_error": "",
    }

    for resource_key, kubectl_resource in [
        ("deployments", "deployments"),
        ("pods", "pods"),
        ("services", "services"),
    ]:
        success, output = run_kubectl(
            [
                "get",
                kubectl_resource,
                "-n",
                namespace,
                "-l",
                f"app.kubernetes.io/part-of={application['id']}",
                "-o",
                "json",
            ],
            timeout=30,
        )
        if not success:
            result["raw_error"] += output + "\n"
            continue

        try:
            payload = json.loads(output)
            result[resource_key] = payload.get("items", [])
        except json.JSONDecodeError:
            result["raw_error"] += output + "\n"

    return result


def _get_node_ip() -> str:
    """Return the IP that developers can use to reach NodePort services.

    Priority:
    1. Kubeconfig server IP – this is the address developers already use for kubectl.
    2. `ExternalIP` of any node (e.g. host-only adapter).
    3. `InternalIP` of the first node.
    """
    # 1) Extract IP from kubeconfig server URL (the most developer-facing address)
    success, output = run_kubectl(["config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"], timeout=10)
    if success and output.startswith("https://"):
        host_part = output[len("https://"):].split(":")[0]
        if host_part:
            return host_part

    # 2) Try ExternalIP / InternalIP from node status
    success, output = run_kubectl(["get", "nodes", "-o", "json"], timeout=15)
    if not success:
        return "localhost"
    try:
        payload = json.loads(output)
    except json.JSONDecodeError:
        return "localhost"

    external_candidate = None
    internal_candidate = None
    for node in payload.get("items", []):
        for addr in node.get("status", {}).get("addresses", []):
            addr_type = addr.get("type", "")
            addr_val = addr.get("address", "")
            if addr_type == "ExternalIP":
                external_candidate = external_candidate or addr_val
            elif addr_type == "InternalIP":
                internal_candidate = internal_candidate or addr_val
    return external_candidate or internal_candidate or "localhost"


def discover_application_url(application: dict[str, Any]) -> str:
    namespace = application["namespace"]
    for service in application.get("services", []):
        ingress_config = service.get("ingress")
        if isinstance(ingress_config, dict) and ingress_config.get("host"):
            scheme = "https" if ingress_config.get("tls") else "http"
            path = str(ingress_config.get("path", "/"))
            return f"{scheme}://{ingress_config['host']}{path}"
        service_name = f"{application['id']}-{service['name']}"
        success, output = run_kubectl(["get", "svc", service_name, "-n", namespace, "-o", "json"], timeout=20)
        if not success:
            continue

        try:
            payload = json.loads(output)
        except json.JSONDecodeError:
            continue

        service_type = payload.get("spec", {}).get("type")
        ports = payload.get("spec", {}).get("ports", [])
        if service_type == "NodePort" and ports:
            node_port = ports[0].get("nodePort")
            if node_port:
                node_ip = _get_node_ip()
                base_url = f"http://{node_ip}:{node_port}"
                public_path = str(service.get("public_path", "")).strip()
                return (
                    f"{base_url}/{public_path.lstrip('/')}"
                    if public_path
                    else base_url
                )
        if service_type == "LoadBalancer":
            ingress = payload.get("status", {}).get("loadBalancer", {}).get("ingress", [])
            if ingress:
                host = ingress[0].get("ip") or ingress[0].get("hostname")
                if host:
                    base_url = f"http://{host}:{ports[0].get('port', 80)}"
                    public_path = str(service.get("public_path", "")).strip()
                    return (
                        f"{base_url}/{public_path.lstrip('/')}"
                        if public_path
                        else base_url
                    )

    return ""
