import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from app.security import temporary_ansible_extra_vars

from app.config import BASE_DIR
from app.db import db
from app.models import InfrastructureCluster, InfrastructureServer
from app.modules.servers.service import _ssh_key_args, find_server

DATA_DIR = BASE_DIR / "app" / "data"
GENERATED_INVENTORY = BASE_DIR / "ansible" / "inventories" / "generated" / "cluster.ini"
INSTALL_CLUSTER_PLAYBOOK = BASE_DIR / "ansible" / "playbooks" / "install_k3s_cluster.yml"
KUBECONFIG_HOST_PATH = Path.home() / ".kube" / "config"
K3S_TOKEN_PATH = BASE_DIR / "instance" / "k3s_cluster_token"
GRAFANA_PASSWORD_PATH = BASE_DIR / "instance" / "grafana_admin_password"
DEFAULT_K3S_VERSION = "v1.34.13+k3s1"
_cluster_lifecycle_lock = RLock()
_K3S_ROLE_PROBE = (
    "if test -x /usr/local/bin/k3s-uninstall.sh || "
    "test -f /etc/systemd/system/k3s.service; then echo Master; "
    "elif test -x /usr/local/bin/k3s-agent-uninstall.sh || "
    "test -f /etc/systemd/system/k3s-agent.service; then echo Worker; "
    "elif command -v k3s >/dev/null || test -x /usr/local/bin/k3s; then echo Unknown; "
    "else echo absent; fi"
)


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
    master = next((server for server in cluster.servers if server.role == "Master"), None)
    display_name = (
        f"Cụm {master.name}" if master and cluster.name == cluster.id else cluster.name
    )
    return {
        "id": cluster.id,
        "name": display_name,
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


def create_cluster(
    selected_nodes: list[dict[str, str]], name: str | None = None, *, status: str = "active"
) -> str:
    """
    Tạo một cluster mới và gán cluster_id cho tất cả server được chọn.
    Trả về cluster_id vừa tạo.
    """
    cluster_id = name or f"cluster-{datetime.now().strftime('%y%m%d%H%M%S')}-{secrets.token_hex(3)}"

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
        cluster = InfrastructureCluster(id=cluster_id, name=f"Cụm {master_server.name}"[:120])
        db.session.add(cluster)
    cluster.master_ip = master_server.management_ip
    cluster.master_internal_ip = master_ip
    cluster.status = status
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
    def normalize(value: object) -> str:
        safe = "".join(ch.lower() if ch.isascii() and ch.isalnum() else "-" for ch in str(value))
        return re.sub(r"-+", "-", safe).strip("-")[:63].rstrip("-")

    return normalize(raw) or normalize(server.get("ip", "")) or "node"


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
            parts.append(f"ansible_ssh_private_key_file={shlex.quote(str(expanded_key_path))}")

    return " ".join(parts)


def build_cluster_inventory(
    selected_nodes: list[dict[str, str]], *, inventory_path: Path | None = None,
    cluster_id: str = "",
) -> tuple[bool, str, str]:
    masters: list[dict[str, Any]] = []
    workers: list[dict[str, Any]] = []
    seen_ids = set()
    seen_aliases = set()
    seen_node_ips = set()
    if cluster_id:
        try:
            cluster = db.session.get(InfrastructureCluster, cluster_id)
            master = _existing_master(cluster)
        except ValueError as exc:
            return False, str(exc), ""
        seen_node_ips.update(node.internal_ip or node.management_ip for node in cluster.servers)
        seen_aliases.update(
            _safe_host_alias({"id": member.id, "ip": member.management_ip})
            for member in cluster.servers
        )

    for node in selected_nodes:
        server_id = node.get("server_id", "").strip()
        role = node.get("role", "Worker").strip().lower()
        server = find_server(server_id)
        if not server:
            return False, "Có máy chủ đã chọn không còn trong danh mục.", ""
        if server.get("cluster_id"):
            return False, f"{server['name']} đã thuộc cụm Kubernetes. Hãy gỡ K3s trước khi cài lại.", ""
        alias = _safe_host_alias(server)
        if server_id in seen_ids or alias in seen_aliases or role not in {"master", "worker"}:
            return False, "Mỗi máy chỉ được chọn một lần với vai trò Master hoặc Worker.", ""
        node_ip = server.get("internal_ip") or server["ip"]
        if node_ip in seen_node_ips:
            return False, "Các máy trong cùng một cụm phải có địa chỉ IP nội bộ khác nhau.", ""
        seen_ids.add(server_id)
        seen_aliases.add(alias)
        seen_node_ips.add(node_ip)

        if role == "master":
            masters.append(server)
        else:
            workers.append(server)

    if cluster_id:
        if masters or not workers:
            return False, "Hãy chọn ít nhất một máy Worker để thêm vào cụm hiện có.", ""
        masters = [master]
    elif len(masters) != 1:
        return False, "Cần chọn đúng 1 máy Master để tạo cụm K3s.", ""

    master_ip = masters[0].get("internal_ip") or masters[0]["ip"]
    k3s_version = os.getenv("K3S_VERSION", DEFAULT_K3S_VERSION).strip()
    token = "<token-join>" if cluster_id else _k3s_token()
    grafana_password = "" if cluster_id else _grafana_admin_password()
    lines = [
        "[masters]",
        *[_server_inventory_line(server) for server in masters],
        "",
        "[workers]",
        *[_server_inventory_line(server) for server in workers],
        "",
        "[k3s_cluster:children]",
        *([] if cluster_id else ["masters"]),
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
    destination = inventory_path or GENERATED_INVENTORY
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Ansible needs the real values, so the local inventory must be private.
    # Replace atomically to avoid leaving a partially written or public file.
    descriptor, temporary_path = tempfile.mkstemp(
        prefix=".cluster-", suffix=".ini", dir=destination.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temporary_path, destination)
    finally:
        if os.path.exists(temporary_path):
            os.unlink(temporary_path)
    safe_content = _redact(content, token, grafana_password)
    return True, "Đã sinh Ansible inventory cho cụm K3s.", safe_content


def _ssh(server, command, *, timeout=18):
    args = [
        "ssh", *_ssh_key_args(server), "-p", str(server["ssh_port"]),
        "-l", server["ssh_user"], "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=accept-new", "--", server["ip"], command,
    ]
    try:
        return subprocess.run(
            args, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"Không thể hoàn tất SSH tới {server['name']}. Hãy kiểm tra kết nối.") from exc


def _probe_k3s(server):
    transient_errors = ("timed out", "connection reset", "connection closed", "broken pipe")
    for attempt in range(2):
        try:
            result = _ssh(server, _K3S_ROLE_PROBE)
        except ValueError as exc:
            if attempt == 0 and isinstance(exc.__cause__, subprocess.TimeoutExpired):
                continue
            raise
        if result.returncode != 255 or not any(error in result.stderr.lower() for error in transient_errors):
            break
    if result.returncode == 255:
        detail = result.stderr.strip().splitlines()
        reason = detail[-1][:300] if detail else "SSH không trả về thông tin lỗi."
        raise ValueError(f"SSH tới {server['name']} ({server['ip']}) thất bại. {reason}")
    lines = result.stdout.strip().splitlines()
    if result.returncode or not lines or lines[-1] not in {"Master", "Worker", "Unknown", "absent"}:
        raise ValueError(f"Không kiểm tra được trạng thái K3s trên {server['name']}.")
    return lines[-1]


def _check_install_hosts(selected_nodes, password):
    password_hosts = []
    for node in selected_nodes:
        server = find_server(node["server_id"].strip())
        if _probe_k3s(server) != "absent":
            raise ValueError(f"{server['name']} đã có K3s trên máy. Hãy gỡ K3s trước khi cài lại.")
        result = _ssh(server, "sudo -kn id -u")
        if result.returncode != 0 or result.stdout.strip() != "0":
            password_hosts.append(_safe_host_alias(server))
    if password and not password_hosts:
        raise ValueError("Các máy đã dùng sudo NOPASSWD. Hãy để trống mật khẩu sudo để tiếp tục.")
    if password_hosts and not password:
        raise ValueError("Một số máy cần mật khẩu sudo hoặc chưa được thiết lập NOPASSWD.")
    return password_hosts


def _redact(output, *secrets_to_mask):
    for value in secrets_to_mask:
        if value:
            output = output.replace(value, "<redacted>")
    return output


def _register_workers(nodes, cluster_id):
    for node in nodes:
        server = db.session.get(InfrastructureServer, node["server_id"].strip())
        server.cluster_id = cluster_id
        server.role = "Worker"
    db.session.commit()


def _record_partial_install(selected_nodes, cluster_id=""):
    installed = []
    for node in selected_nodes:
        server = find_server(node["server_id"].strip())
        try:
            role = _probe_k3s(server)
        except ValueError:
            continue
        if role == node["role"].strip().capitalize():
            installed.append(node)
    if cluster_id and installed:
        _register_workers(installed, cluster_id)
        return " Các máy đã cài agent được ghi nhận trong cụm để kiểm tra hoặc gỡ."
    if any(node["role"].strip().lower() == "master" for node in installed):
        create_cluster(installed, status="incomplete")
        return " Các máy đã xác nhận có K3s được đưa vào danh sách đã cài để có thể gỡ."
    return ""


def _existing_master(cluster):
    masters = [node for node in cluster.servers if node.role == "Master"] if cluster and cluster.status == "active" else []
    if len(masters) != 1:
        raise ValueError("Cụm cần đang hoạt động và có một Master đã đăng ký để thêm Worker.")
    return find_server(masters[0].id)


def _worker_join_vars(master):
    version = _ssh(master, "k3s --version")
    match = re.search(r"^k3s version (v[\w.+-]+)\s", version.stdout, re.MULTILINE)
    if version.returncode or not match:
        raise ValueError("Không xác định được phiên bản K3s trên Master.")
    result = _ssh(master, "sudo -n k3s token create --ttl 1h --description 'CICT Platform worker join'")
    token = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"K10[0-9a-fA-F]{64}::[a-z0-9]{6}\.[a-z0-9]{16}", token):
        raise ValueError("Không cấp được token tham gia cụm. Hãy kiểm tra K3s và sudo NOPASSWD trên Master.")
    return {"k3s_token": token, "k3s_version": match.group(1)}


def install_kubernetes(
    selected_nodes: list[dict[str, str]], sudo_password: str = "", *, cluster_id: str = ""
) -> tuple[bool, str, str]:
    with _cluster_lifecycle_lock:
        try:
            if cluster_id:
                InfrastructureCluster.query.filter_by(id=cluster_id).with_for_update().first()
            ids = {node.get("server_id", "").strip() for node in selected_nodes}
            (
                InfrastructureServer.query.filter(InfrastructureServer.id.in_(ids))
                .order_by(InfrastructureServer.id).populate_existing().with_for_update().all()
            )
            with tempfile.TemporaryDirectory(prefix="k3s-install-") as directory:
                return _install_kubernetes(selected_nodes, sudo_password, Path(directory) / "cluster.ini", cluster_id=cluster_id)
        except (ValueError, OSError) as exc:
            return False, str(exc), ""
        except subprocess.TimeoutExpired:
            return False, "Hết thời gian kiểm tra quyền sudo. Chưa chạy playbook.", ""
        finally:
            db.session.rollback()


def _install_kubernetes(selected_nodes, sudo_password, inventory_path, *, cluster_id=""):
    success, message, inventory_content = build_cluster_inventory(
        selected_nodes, inventory_path=inventory_path, cluster_id=cluster_id,
    )
    if not success:
        return False, message, inventory_content

    if not INSTALL_CLUSTER_PLAYBOOK.exists() or INSTALL_CLUSTER_PLAYBOOK.stat().st_size == 0:
        return (
            False,
            "Chưa có nội dung playbook install_k3s_cluster.yml. Đã sinh inventory, nhưng chưa chạy cài đặt.",
            inventory_content,
        )

    command = [
        "ansible-playbook",
        "-i",
        str(inventory_path),
        str(INSTALL_CLUSTER_PLAYBOOK),
    ]

    password_hosts = _check_install_hosts(selected_nodes, sudo_password)
    sudo_vars = {"ansible_become_password": sudo_password} if password_hosts else {}
    if password_hosts:
        with temporary_ansible_extra_vars(sudo_vars) as sudo_file:
            check = subprocess.run(
                ["ansible", ":".join(password_hosts), "-i", str(inventory_path), "-b",
                 "-m", "command", "-a", "id -u", "--extra-vars", f"@{sudo_file}"],
                capture_output=True, text=True, timeout=45, check=False,
            )
            if check.returncode:
                return False, "Kiểm tra sudo thất bại. Hãy xác minh mật khẩu và quyền sudo.", ""

    join_vars = {}
    if cluster_id:
        master = _existing_master(db.session.get(InfrastructureCluster, cluster_id))
        join_vars = _worker_join_vars(master)
        command.extend(["--skip-tags", "new_cluster"])
    secrets_to_mask = (
        (sudo_password, join_vars["k3s_token"]) if cluster_id
        else (sudo_password, _k3s_token(), _grafana_admin_password())
    )
    extra_vars = {**sudo_vars, **join_vars}
    with temporary_ansible_extra_vars(extra_vars) as extra_vars_file:
        if extra_vars:
            command.extend(["--extra-vars", f"@{extra_vars_file}"])

        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=1800,
                check=False,
            )
            output = _redact((completed.stdout + completed.stderr).strip(), *secrets_to_mask)
            if completed.returncode == 0:
                if cluster_id:
                    _register_workers(selected_nodes, cluster_id)
                    cluster = db.session.get(InfrastructureCluster, cluster_id)
                    return True, f"Đã thêm {len(selected_nodes)} Worker vào {_cluster_dict(cluster)['name']}.", output
                kube_msg = _sync_kubeconfig_to_host(selected_nodes)

                # Tạo cluster record và gán cluster_id cho các server
                cluster_id = create_cluster(selected_nodes)
                cluster = db.session.get(InfrastructureCluster, cluster_id)
                cluster_msg = f"Đã tạo {_cluster_dict(cluster)['name']} với {len(selected_nodes)} máy chủ."

                full_msg = "\n".join(
                    part for part in [
                        "Cài đặt Kubernetes/K3s bằng Ansible thành công.",
                        kube_msg,
                        cluster_msg,
                    ] if part
                )
                return True, full_msg, output
            partial_message = _record_partial_install(selected_nodes, cluster_id)
            return False, "Cài đặt Kubernetes/K3s thất bại. Xem log chi tiết bên dưới." + partial_message, output
        except subprocess.TimeoutExpired as exc:
            output = "".join(
                part.decode(errors="replace") if isinstance(part, bytes) else part or ""
                for part in (exc.stdout, exc.stderr)
            ).strip()
            partial_message = _record_partial_install(selected_nodes, cluster_id)
            return False, "Cài đặt Kubernetes/K3s timeout sau 30 phút." + partial_message, _redact(output, *secrets_to_mask)


def _k3s_nodes(master):
    result = _ssh(master, "sudo -n k3s kubectl get nodes -o json")
    if result.returncode:
        raise ValueError("Không đọc được danh sách nút từ Master. Chưa gỡ Kubernetes.")
    try:
        return json.loads(result.stdout)["items"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("Dữ liệu danh sách nút không hợp lệ. Chưa gỡ Kubernetes.") from exc


def _node_ips(node):
    return {
        address.get("address")
        for address in node.get("status", {}).get("addresses", [])
        if address.get("type") == "InternalIP"
    }


def _find_worker_node(master, worker):
    addresses = {worker["ip"], worker.get("internal_ip")} - {"", None}
    matches = [node for node in _k3s_nodes(master) if _node_ips(node) & addresses]
    if len(matches) > 1:
        raise ValueError("Nhiều nút trùng địa chỉ IP. Chưa gỡ Worker.")
    if not matches:
        return None
    meta = matches[0].get("metadata", {})
    if not meta.get("name") or {"node-role.kubernetes.io/control-plane", "node-role.kubernetes.io/master"} & meta.get("labels", {}).keys():
        raise ValueError("Không xác nhận được nút này là Worker. Chưa gỡ Kubernetes.")
    return matches[0]


def _remove_cluster_member(target, members):
    if target.role not in {"Master", "Worker"}:
        raise ValueError("Vai trò của máy trong cụm không hợp lệ.")
    if target.role == "Master" and len(members) > 1:
        raise ValueError("Hãy gỡ các Worker còn lại trước khi gỡ Master.")
    server = find_server(target.id)
    actual = _probe_k3s(server)
    if actual not in ("absent", target.role):
        raise ValueError("Vai trò K3s trên máy khác với danh mục. Chưa gỡ Kubernetes.")
    if actual != "absent":
        sudo = _ssh(server, "sudo -kn id -u")
        if sudo.returncode != 0 or sudo.stdout.strip() != "0":
            raise ValueError(f"Cần thiết lập sudo NOPASSWD trên {target.name} để gỡ K3s.")
        if target.role == "Master":
            addresses = {server["ip"], server.get("internal_ip")} - {"", None}
            if any(not (_node_ips(node) & addresses) for node in _k3s_nodes(server)):
                raise ValueError("Cụm vẫn có nút khác đang đăng ký. Hãy gỡ các nút đó trước khi gỡ Master.")

    master = None
    node_name = None
    if target.role == "Worker":
        master_record = next((member for member in members if member.role == "Master"), None)
        if not master_record:
            raise ValueError("Không tìm thấy Master của cụm để xử lý Worker.")
        master = find_server(master_record.id)
        node = _find_worker_node(master, server)
        if node is not None:
            node_name = node["metadata"]["name"]
        if node_name and actual != "absent":
            drain_command = shlex.join([
                "sudo", "-n", "k3s", "kubectl", "drain", node_name,
                "--ignore-daemonsets", "--timeout=90s",
            ])
            try:
                if _ssh(master, drain_command, timeout=105).returncode:
                    raise ValueError("Chưa di chuyển được workload khỏi Worker. Máy vẫn thuộc cụm.")
            except ValueError:
                if not node.get("spec", {}).get("unschedulable"):
                    uncordon = shlex.join(["sudo", "-n", "k3s", "kubectl", "uncordon", node_name])
                    if _ssh(master, uncordon).returncode:
                        raise ValueError("Worker vẫn thuộc cụm và có thể đang bị cordon. Kiểm tra nút trước khi thử lại.")
                raise

    if actual != "absent":
        script = "k3s-uninstall.sh" if target.role == "Master" else "k3s-agent-uninstall.sh"
        removed = _ssh(server, f"sudo -n /usr/local/bin/{script}", timeout=120)
        if removed.returncode or _probe_k3s(server) != "absent":
            raise ValueError(f"Chưa xác nhận gỡ K3s hoàn tất trên {target.name}. Bản ghi cụm vẫn được giữ.")
    if node_name:
        deleted = _ssh(master, shlex.join([
            "sudo", "-n", "k3s", "kubectl", "delete", "node", node_name, "--ignore-not-found",
        ]))
        if deleted.returncode:
            raise ValueError("Đã gỡ K3s trên máy nhưng chưa xóa được bản ghi Worker. Hãy thử gỡ lại.")


def uninstall_kubernetes(server_id: str) -> tuple[bool, str]:
    with _cluster_lifecycle_lock:
        try:
            server = db.session.get(InfrastructureServer, server_id)
            if not server or not server.cluster_id:
                raise ValueError("Máy chủ chưa được ghi nhận trong cụm Kubernetes.")
            cluster = InfrastructureCluster.query.filter_by(id=server.cluster_id).with_for_update().first()
            if not cluster:
                raise ValueError("Không tìm thấy cụm của máy chủ.")
            members = (
                InfrastructureServer.query.filter_by(cluster_id=cluster.id)
                .order_by(InfrastructureServer.id).populate_existing().with_for_update().all()
            )
            target = next((member for member in members if member.id == server_id), None)
            if not target:
                raise ValueError("Máy chủ đã được gỡ khỏi cụm.")
            _remove_cluster_member(target, members)
            target.cluster_id = None
            if target.role == "Master":
                db.session.flush()
                db.session.delete(cluster)
            db.session.commit()
            return True, f"Đã gỡ Kubernetes khỏi {target.name}. Máy đã trở lại danh sách chưa cài."
        except ValueError as exc:
            return False, str(exc)
        finally:
            db.session.rollback()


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
