import shutil
import subprocess
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any

from app.security import temporary_ansible_extra_vars

from app.config import BASE_DIR
from app.db import db
from app.models import InfrastructureCluster, InfrastructureServer
from app.modules.servers.service import (
    ANSIBLE_CONTROLLER_IMAGE,
    _ensure_ansible_controller,
    find_server,
)

GENERATED_INVENTORY = BASE_DIR / "ansible" / "inventories" / "generated" / "cluster.ini"
INSTALL_CLUSTER_PLAYBOOK = BASE_DIR / "ansible" / "playbooks" / "install_k3s_cluster.yml"
KUBECONFIG_HOST_PATH = Path.home() / ".kube" / "config"
K3S_TOKEN_PATH = BASE_DIR / "instance" / "k3s_cluster_token"
GRAFANA_PASSWORD_PATH = BASE_DIR / "instance" / "grafana_admin_password"
DEFAULT_K3S_VERSION = "v1.34.13+k3s1"
_CLUSTER_OPERATION_LOCK = Lock()


def _k3s_token() -> str:
    configured = os.getenv("K3S_CLUSTER_TOKEN", "").strip()
    if configured:
        if len(configured) < 32:
            raise ValueError("K3S_CLUSTER_TOKEN phải có ít nhất 32 ký tự.")
        return configured
    if K3S_TOKEN_PATH.exists():
        token = K3S_TOKEN_PATH.read_text(encoding="utf-8").strip()
        if len(token) >= 32:
            return token
        raise ValueError(f"Cluster token không hợp lệ tại {K3S_TOKEN_PATH}.")
    K3S_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(48)
    K3S_TOKEN_PATH.write_text(token + "\n", encoding="utf-8")
    K3S_TOKEN_PATH.chmod(0o600)
    return token


def _grafana_admin_password() -> str:
    configured = os.getenv("GRAFANA_ADMIN_PASSWORD", "").strip()
    if configured:
        if len(configured) < 16:
            raise ValueError("GRAFANA_ADMIN_PASSWORD phải có ít nhất 16 ký tự.")
        return configured
    if GRAFANA_PASSWORD_PATH.exists():
        password = GRAFANA_PASSWORD_PATH.read_text(encoding="utf-8").strip()
        if len(password) >= 16:
            return password
        raise ValueError(f"Mật khẩu Grafana không hợp lệ tại {GRAFANA_PASSWORD_PATH}.")
    GRAFANA_PASSWORD_PATH.parent.mkdir(parents=True, exist_ok=True)
    password = secrets.token_urlsafe(24)
    GRAFANA_PASSWORD_PATH.write_text(password + "\n", encoding="utf-8")
    GRAFANA_PASSWORD_PATH.chmod(0o600)
    return password


def _cluster_dict(cluster: InfrastructureCluster) -> dict[str, Any]:
    return {
        "id": cluster.id,
        "name": cluster.name,
        "master_ip": cluster.master_ip,
        "master_internal_ip": cluster.master_internal_ip,
        "nodes": [
            {
                "server_id": server.id,
                "name": server.name,
                "ip": server.management_ip,
                "internal_ip": server.internal_ip,
                "role": server.role,
            }
            for server in sorted(cluster.servers, key=lambda item: (item.role != "Master", item.name))
        ],
        "created_at": cluster.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "status": cluster.status,
    }


def load_clusters() -> list[dict[str, Any]]:
    """Read cluster inventory from the application database."""
    return [
        _cluster_dict(cluster)
        for cluster in InfrastructureCluster.query.order_by(
            InfrastructureCluster.created_at, InfrastructureCluster.id
        ).all()
    ]


def create_cluster(selected_nodes: list[dict[str, str]], name: str | None = None) -> str:
    """
    Tạo một cluster mới và gán cluster_id cho tất cả server được chọn.
    Trả về cluster_id vừa tạo.
    """
    cluster_id = name or f"cluster-{datetime.now().strftime('%y%m%d%H%M%S')}"

    # Tìm node master để lấy IP
    master_ip = ""
    selected_servers: list[tuple[InfrastructureServer, str]] = []
    for node in selected_nodes:
        server_id = node.get("server_id", "").strip()
        role = node.get("role", "Worker").strip().lower()
        server = db.session.get(InfrastructureServer, server_id)
        if server:
            selected_servers.append((server, role.capitalize()))
            if role == "master":
                master_ip = server.internal_ip or server.management_ip

    if not selected_servers or not master_ip:
        raise ValueError("Cluster cần ít nhất một master hợp lệ.")

    master_server = next(server for server, role in selected_servers if role == "Master")

    # Tạo cluster record
    cluster = db.session.get(InfrastructureCluster, cluster_id)
    if cluster is None:
        cluster = InfrastructureCluster(id=cluster_id, name=cluster_id)
        db.session.add(cluster)
    cluster.master_ip = master_server.management_ip
    cluster.master_internal_ip = master_ip
    cluster.status = "active"
    cluster.updated_at = datetime.now(timezone.utc)
    selected_ids = {server.id for server, _role in selected_servers}
    InfrastructureServer.query.filter(
        InfrastructureServer.cluster_id == cluster_id,
        InfrastructureServer.id.notin_(selected_ids),
    ).update({"cluster_id": None}, synchronize_session=False)
    for server, role in selected_servers:
        server.cluster_id = cluster_id
        server.role = role
    db.session.commit()

    return cluster_id


def _safe_host_alias(server: dict[str, Any]) -> str:
    raw = server.get("id") or server.get("name") or server.get("ip", "node")
    safe = "".join(ch.lower() if ch.isalnum() else "-" for ch in str(raw)).strip("-")
    return safe or "node"


def _server_inventory_line(server: dict[str, Any]) -> str:
    internal_ip = server.get("internal_ip") or server["ip"]
    parts = [
        _safe_host_alias(server),
        f"ansible_host={server['ip']}",
        f"k3s_node_ip={internal_ip}",
        f"ansible_user={server['ssh_user']}",
        f"ansible_port={server.get('ssh_port', 22)}",
        "ansible_ssh_common_args='-o StrictHostKeyChecking=accept-new'",
    ]

    key_path = str(server.get("ssh_key_path", "")).strip()
    if key_path:
        expanded_key_path = Path(key_path).expanduser()
        if expanded_key_path.exists():
            inventory_key_path = (
                f"/root/.ssh/{expanded_key_path.name}"
                if sys.platform == "win32"
                else str(expanded_key_path)
            )
            parts.append(f"ansible_ssh_private_key_file={inventory_key_path}")

    return " ".join(parts)


def _run_cluster_playbook(extra_vars_file: Path | None) -> subprocess.CompletedProcess[str]:
    if sys.platform != "win32":
        command = [
            "ansible-playbook",
            "-i",
            str(GENERATED_INVENTORY),
            str(INSTALL_CLUSTER_PLAYBOOK),
        ]
        if extra_vars_file:
            command.extend(["--extra-vars", f"@{extra_vars_file}"])
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )

    ready, error = _ensure_ansible_controller()
    if not ready:
        raise RuntimeError(error)

    ansible_root = BASE_DIR / "ansible"
    inventory_in_container = (
        Path("/ansible") / GENERATED_INVENTORY.relative_to(ansible_root)
    ).as_posix()
    playbook_in_container = (
        Path("/ansible") / INSTALL_CLUSTER_PLAYBOOK.relative_to(ansible_root)
    ).as_posix()
    copied_vars = None
    try:
        command = [
            "docker",
            "run",
            "--rm",
            "--network",
            "host",
            "-v",
            f"{(Path.home() / '.ssh').resolve()}:/root/.ssh",
            "-v",
            f"{ansible_root.resolve()}:/ansible:ro",
            ANSIBLE_CONTROLLER_IMAGE,
            "sh",
            "-lc",
            'chmod 600 /root/.ssh/id_ed25519 && exec "$@"',
            "sh",
            "ansible-playbook",
            "-i",
            inventory_in_container,
            playbook_in_container,
        ]
        if extra_vars_file:
            copied_vars = GENERATED_INVENTORY.parent / (
                f"platform-vars-{secrets.token_hex(8)}.json"
            )
            shutil.copyfile(extra_vars_file, copied_vars)
            copied_vars.chmod(0o600)
            vars_in_container = (
                Path("/ansible")
                / copied_vars.relative_to(ansible_root)
            ).as_posix()
            command.extend(["--extra-vars", f"@{vars_in_container}"])
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=1800,
            check=False,
        )
    finally:
        if copied_vars:
            copied_vars.unlink(missing_ok=True)


def build_cluster_inventory(selected_nodes: list[dict[str, str]]) -> tuple[bool, str, str]:
    if not _CLUSTER_OPERATION_LOCK.acquire(blocking=False):
        return False, "Đang có thao tác cluster khác chạy. Vui lòng chờ hoàn tất.", ""

    try:
        return _build_cluster_inventory(selected_nodes)
    finally:
        _CLUSTER_OPERATION_LOCK.release()


def _build_cluster_inventory(selected_nodes: list[dict[str, str]]) -> tuple[bool, str, str]:
    masters: list[dict[str, Any]] = []
    workers: list[dict[str, Any]] = []

    for node in selected_nodes:
        server_id = node.get("server_id", "").strip()
        role = node.get("role", "Worker").strip().lower()
        server = find_server(server_id)
        if not server:
            continue

        if role == "master":
            masters.append(server)
        else:
            workers.append(server)

    if not masters:
        return False, "Cần chọn ít nhất 1 máy Master.", ""

    master_ip = masters[0].get("internal_ip") or masters[0]["ip"]
    k3s_version = os.getenv("K3S_VERSION", DEFAULT_K3S_VERSION).strip()
    token = _k3s_token()
    grafana_password = _grafana_admin_password()
    lines = [
        "[masters]",
        *[_server_inventory_line(server) for server in masters],
        "",
        "[workers]",
        *[_server_inventory_line(server) for server in workers],
        "",
        "[k3s_cluster:children]",
        "masters",
        "workers",
        "",
        "[k3s_cluster:vars]",
        "ansible_python_interpreter=/usr/bin/python3",
        f"k3s_version={k3s_version}",
        f"k3s_token={token}",
        f"grafana_admin_password={grafana_password}",
        f"k3s_server_url=https://{master_ip}:6443",
        "",
    ]

    content = "\n".join(lines)
    GENERATED_INVENTORY.parent.mkdir(parents=True, exist_ok=True)
    GENERATED_INVENTORY.write_text(content, encoding="utf-8")
    GENERATED_INVENTORY.chmod(0o600)
    safe_content = content.replace(token, "<redacted>").replace(grafana_password, "<redacted>")
    return True, f"Đã sinh inventory: {GENERATED_INVENTORY.relative_to(BASE_DIR)}", safe_content


def install_kubernetes(selected_nodes: list[dict[str, str]], sudo_password: str = "") -> tuple[bool, str, str]:
    if not _CLUSTER_OPERATION_LOCK.acquire(blocking=False):
        return False, "Đang có thao tác cluster khác chạy. Vui lòng chờ hoàn tất.", ""

    try:
        return _install_kubernetes_locked(selected_nodes, sudo_password)
    finally:
        _CLUSTER_OPERATION_LOCK.release()


def _install_kubernetes_locked(
    selected_nodes: list[dict[str, str]],
    sudo_password: str,
) -> tuple[bool, str, str]:
    success, message, inventory_content = _build_cluster_inventory(selected_nodes)
    if not success:
        return False, message, inventory_content

    if not INSTALL_CLUSTER_PLAYBOOK.exists() or INSTALL_CLUSTER_PLAYBOOK.stat().st_size == 0:
        return (
            False,
            "Chưa có nội dung playbook install_k3s_cluster.yml. Đã sinh inventory, nhưng chưa chạy cài đặt.",
            inventory_content,
        )

    sudo_password = sudo_password.strip()
    extra_vars = (
        {"ansible_become_password": sudo_password}
        if sudo_password
        else {}
    )
    with temporary_ansible_extra_vars(extra_vars) as extra_vars_file:
        try:
            completed = _run_cluster_playbook(
                extra_vars_file if extra_vars else None
            )
            output = (completed.stdout + completed.stderr).strip()
            if completed.returncode == 0:
                kube_msg = _sync_kubeconfig_to_host(selected_nodes)

                # Tạo cluster record và gán cluster_id cho các server
                cluster_id = create_cluster(selected_nodes)
                cluster_msg = f"Đã tạo cluster {cluster_id} và gán cho {len(selected_nodes)} server."

                full_msg = "\n".join(
                    part for part in [
                        "Cài đặt Kubernetes/K3s bằng Ansible thành công.",
                        kube_msg,
                        cluster_msg,
                    ] if part
                )
                return True, full_msg, output
            return False, "Cài đặt Kubernetes/K3s thất bại. Xem log chi tiết bên dưới.", output
        except subprocess.TimeoutExpired as exc:
            output = ((exc.stdout or "") + (exc.stderr or "")).strip()
            return False, "Cài đặt Kubernetes/K3s timeout sau 30 phút.", output
        except (OSError, RuntimeError) as exc:
            return False, f"Không thể khởi chạy Ansible playbook: {exc}", ""


def _sync_kubeconfig_to_host(selected_nodes: list[dict[str, str]]) -> str:
    master_server = None
    for node in selected_nodes:
        if node.get("role", "").strip().lower() == "master":
            server_id = node.get("server_id", "").strip()
            master_server = find_server(server_id)
            break

    if not master_server:
        return "Không tìm thấy master node, không thể sync kubeconfig."

    master_ip = master_server["ip"]
    ssh_user = master_server["ssh_user"]
    ssh_port = master_server.get("ssh_port", 22)
    key_path = str(master_server.get("ssh_key_path", "")).strip()

    ssh_command = [
        "ssh",
        "-p", str(ssh_port),
        "-o", "ConnectTimeout=10",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "BatchMode=yes",
    ]

    expanded_key = Path(key_path).expanduser() if key_path else None
    if expanded_key and expanded_key.exists():
        ssh_command.extend(["-i", str(expanded_key)])

    ssh_command.extend([
        f"{ssh_user}@{master_ip}",
        "sudo cat /etc/rancher/k3s/k3s.yaml",
    ])

    try:
        result = subprocess.run(ssh_command, capture_output=True, text=True, timeout=15, check=False)
        if result.returncode != 0:
            return f"Không thể lấy kubeconfig từ master {master_ip}: {result.stderr.strip()}"

        kubeconfig = result.stdout
        kubeconfig = kubeconfig.replace("127.0.0.1", master_ip)

        KUBECONFIG_HOST_PATH.parent.mkdir(parents=True, exist_ok=True)
        backup_path = KUBECONFIG_HOST_PATH.with_suffix(".config.bak")
        if KUBECONFIG_HOST_PATH.exists():
            shutil.copy2(KUBECONFIG_HOST_PATH, backup_path)

        KUBECONFIG_HOST_PATH.write_text(kubeconfig, encoding="utf-8")
        KUBECONFIG_HOST_PATH.chmod(0o600)

        return f"Đã sync kubeconfig từ master {master_ip} vào {KUBECONFIG_HOST_PATH}."
    except subprocess.TimeoutExpired:
        return f"Timeout khi lấy kubeconfig từ master {master_ip}."
    except OSError as exc:
        return f"Lỗi ghi kubeconfig: {exc}"
