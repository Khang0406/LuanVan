import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import shutil
import sys
from sqlalchemy import or_

from app.security import temporary_ansible_extra_vars

from app.config import BASE_DIR
from app.db import db
from app.models import InfrastructureServer

DATA_DIR = BASE_DIR / "app" / "data"
ANSIBLE_CONTROLLER_IMAGE = "platform-ansible-controller:local"
ANSIBLE_CONTROLLER_DOCKERFILE = BASE_DIR / "ansible" / "controller" / "Dockerfile"


def _run_ansible_command(command: list[str], inventory_file: Path) -> tuple[subprocess.CompletedProcess[str], str]:
    if sys.platform != "win32":
        completed = subprocess.run(command, capture_output=True, text=True, timeout=40, check=False)
        return completed, ""

    ready, message = _ensure_ansible_controller()
    if not ready:
        return subprocess.CompletedProcess(command, 127, "", message), message

    docker_args = list(command[1:])
    filtered_args: list[str] = []
    index = 0
    while index < len(docker_args):
        arg = docker_args[index]
        if arg == "-i" and index + 1 < len(docker_args):
            index += 2
            continue
        if arg == "--extra-vars" and index + 1 < len(docker_args):
            extra = docker_args[index + 1]
            if extra.startswith("@"):
                extra_path = Path(extra[1:])
                if extra_path.exists():
                    copied = DATA_DIR / f"platform-{extra_path.name}"
                    copied.write_bytes(extra_path.read_bytes())
                    filtered_args.extend(["--extra-vars", f"@/inventory/{copied.name}"])
                else:
                    filtered_args.extend(["--extra-vars", extra])
            else:
                filtered_args.extend(["--extra-vars", extra])
            index += 2
            continue
        filtered_args.append(arg)
        index += 1

    docker_command = [
        "docker",
        "run",
        "--rm",
        "--network",
        "host",
        "-v",
        f"{(Path.home() / '.ssh').resolve()}:/root/.ssh",
        "-v",
        f"{DATA_DIR.resolve()}:/inventory:ro",
        ANSIBLE_CONTROLLER_IMAGE,
        "sh",
        "-lc",
        'chmod 600 /root/.ssh/id_ed25519 && exec "$@"',
        "sh",
        "ansible",
        *filtered_args,
        "-i",
        f"/inventory/{inventory_file.name}",
    ]
    completed = subprocess.run(docker_command, capture_output=True, text=True, timeout=40, check=False)
    return completed, ""


def _ensure_ansible_controller() -> tuple[bool, str]:
    if sys.platform != "win32":
        if not shutil.which("ansible"):
            return False, "Không tìm thấy lệnh Ansible trên máy chạy Platform."
        return True, ""
    if not shutil.which("docker"):
        return False, "Không tìm thấy Docker để chạy Ansible controller Linux."

    inspect = subprocess.run(
        ["docker", "image", "inspect", ANSIBLE_CONTROLLER_IMAGE],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if inspect.returncode == 0:
        return True, ""
    if not ANSIBLE_CONTROLLER_DOCKERFILE.exists():
        return False, "Thiếu Dockerfile controller Ansible."

    build = subprocess.run(
        [
            "docker",
            "build",
            "-t",
            ANSIBLE_CONTROLLER_IMAGE,
            "-f",
            str(ANSIBLE_CONTROLLER_DOCKERFILE),
            str(ANSIBLE_CONTROLLER_DOCKERFILE.parent),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if build.returncode == 0:
        return True, ""
    return False, f"Không thể build Ansible controller Docker:\n{build.stdout}\n{build.stderr}".strip()


def _format_timestamp(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S") if value else ""


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    clean = str(value or "").strip()
    if not clean:
        return None
    try:
        return datetime.fromisoformat(clean.replace("Z", "+00:00"))
    except ValueError:
        return None


def _server_dict(server: InfrastructureServer) -> dict[str, Any]:
    return {
        "id": server.id,
        "name": server.name,
        "ip": server.management_ip,
        "internal_ip": server.internal_ip,
        "role": server.role,
        "status": server.status,
        "cpu": server.cpu,
        "ram": server.ram,
        "ssh_user": server.ssh_user,
        "ssh_port": server.ssh_port,
        "ssh_key_path": server.ssh_key_path,
        "last_check": _format_timestamp(server.last_check),
        "last_output": server.last_output,
        "ssh_status": server.ssh_status,
        "ansible_status": server.ansible_status,
        "sudo_status": server.sudo_status,
        "preview": server.preview,
        "cluster_id": server.cluster_id,
    }


def load_servers() -> list[dict[str, Any]]:
    return [
        _server_dict(server)
        for server in InfrastructureServer.query.order_by(
            InfrastructureServer.name, InfrastructureServer.id
        ).all()
    ]


def _apply_server_values(server: InfrastructureServer, values: dict[str, Any]) -> None:
    server.name = str(values.get("name", server.name or "")).strip()
    server.management_ip = str(values.get("ip", server.management_ip or "")).strip()
    server.internal_ip = str(
        values.get("internal_ip", server.internal_ip or server.management_ip)
    ).strip() or server.management_ip
    server.role = str(values.get("role", server.role or "Worker")).strip()
    server.status = str(values.get("status", server.status or "New")).strip()
    server.cpu = str(values.get("cpu", server.cpu or "-"))
    server.ram = str(values.get("ram", server.ram or "-"))
    server.ssh_user = str(values.get("ssh_user", server.ssh_user or "")).strip()
    server.ssh_port = int(values.get("ssh_port", server.ssh_port or 22))
    server.ssh_key_path = str(values.get("ssh_key_path", server.ssh_key_path or ""))
    server.last_check = _parse_timestamp(values.get("last_check", server.last_check))
    server.last_output = str(values.get("last_output", server.last_output or ""))
    server.ssh_status = str(values.get("ssh_status", server.ssh_status or ""))
    server.ansible_status = str(values.get("ansible_status", server.ansible_status or ""))
    server.sudo_status = str(values.get("sudo_status", server.sudo_status or ""))
    server.preview = str(values.get("preview", server.preview or ""))
    if "cluster_id" in values:
        server.cluster_id = values.get("cluster_id") or None


def save_servers(servers: list[dict[str, Any]]) -> None:
    """Compatibility upsert used by the one-time JSON import and tests."""
    if not isinstance(servers, list) or not all(isinstance(item, dict) for item in servers):
        raise ValueError("servers must be a list of objects")
    for values in servers:
        server_id = str(values.get("id", "")).strip()
        if not server_id:
            raise ValueError("Server ID không được để trống.")
        server = db.session.get(InfrastructureServer, server_id)
        if server is None:
            server = InfrastructureServer(id=server_id, name="", management_ip="", internal_ip="", ssh_user="")
            db.session.add(server)
        _apply_server_values(server, values)
    db.session.commit()


def make_server_id(name: str, ip: str) -> str:
    safe_name = "".join(ch.lower() if ch.isalnum() else "-" for ch in name).strip("-")
    safe_ip = ip.replace(".", "-")
    return safe_name or f"server-{safe_ip}"


def add_server(form: dict[str, Any]) -> dict[str, Any]:
    name = form.get("name", "").strip()
    ip = form.get("ip", "").strip()
    internal_ip = form.get("internal_ip", "").strip() or ip
    ssh_user = form.get("ssh_user", "").strip()
    role = form.get("role", "Worker").strip()
    try:
        ssh_port = int(form.get("ssh_port") or 22)
    except (TypeError, ValueError) as exc:
        raise ValueError("SSH port phải là số nguyên.") from exc
    if not 1 <= ssh_port <= 65535:
        raise ValueError("SSH port phải nằm trong khoảng 1-65535.")
    ssh_key_path = form.get("ssh_key_path", "~/.ssh/id_ed25519").strip()

    if not name or not ip or not ssh_user:
        raise ValueError("Tên máy, IP SSH và SSH user không được để trống.")
    if ssh_port < 1 or ssh_port > 65535:
        raise ValueError("SSH port phải nằm trong khoảng 1..65535.")
    server_id = make_server_id(name, ip)
    matches = InfrastructureServer.query.filter(
        or_(
            InfrastructureServer.id == server_id,
            InfrastructureServer.management_ip == ip,
        )
    ).all()
    if len(matches) > 1:
        raise ValueError("Tên máy và IP SSH đang thuộc hai server khác nhau.")
    model = matches[0] if matches else InfrastructureServer(
        id=server_id, name=name, management_ip=ip, internal_ip=internal_ip,
        ssh_user=ssh_user,
    )
    if not matches:
        db.session.add(model)
    _apply_server_values(model, {
        "name": name, "ip": ip, "internal_ip": internal_ip, "role": role,
        "status": "New", "cpu": "-", "ram": "-", "ssh_user": ssh_user,
        "ssh_port": ssh_port, "ssh_key_path": ssh_key_path, "last_check": "",
        "last_output": "", "ssh_status": "", "ansible_status": "",
        "sudo_status": "", "preview": "",
    })
    db.session.commit()

    return find_server(model.id) or _server_dict(model)


def find_server(server_id: str) -> dict[str, Any] | None:
    server = db.session.get(InfrastructureServer, server_id)
    return _server_dict(server) if server else None


def delete_server(server_id: str) -> dict[str, Any] | None:
    """Remove one server from Platform inventory without touching the host.

    The database delete is transactional. Any generated per-server Ansible
    inventory is local derived data and can be regenerated.
    """
    model = db.session.get(InfrastructureServer, server_id)
    if model is None:
        return None
    removed = _server_dict(model)
    db.session.delete(model)
    db.session.commit()

    # Server IDs created by this service are filename-safe. Do not attempt
    # cleanup for imported/legacy IDs that do not satisfy that invariant.
    if removed.get("id") == make_server_id(str(removed.get("id", "")), ""):
        inventory_file = DATA_DIR / f"ansible-{removed['id']}.ini"
        try:
            inventory_file.unlink(missing_ok=True)
        except OSError:
            # The inventory record has already been removed successfully. A
            # stale derived file is harmless and will never be executed by UI.
            pass

    return removed


def update_server(updated_server: dict[str, Any]) -> None:
    model = db.session.get(InfrastructureServer, updated_server["id"])
    if model is None:
        raise ValueError("Không tìm thấy server để cập nhật.")
    _apply_server_values(model, updated_server)
    model.updated_at = datetime.now(timezone.utc)
    db.session.commit()


def _ssh_key_args(server: dict[str, Any]) -> list[str]:
    key_path = server.get("ssh_key_path", "").strip()
    if not key_path:
        return []

    expanded_key_path = Path(key_path).expanduser()
    if not expanded_key_path.exists():
        return []

    return ["-i", str(expanded_key_path)]


def _ansible_inventory_content(server: dict[str, Any]) -> str:
    ansible_user = server["ssh_user"]
    ansible_port = server.get("ssh_port", 22)
    key_path = server.get("ssh_key_path", "").strip()
    expanded_key_path = Path(key_path).expanduser() if key_path else None

    inventory_parts = [
        f"{server['id']} ansible_host={server['ip']}",
        f"ansible_user={ansible_user}",
        f"ansible_port={ansible_port}",
        "ansible_ssh_common_args='-o StrictHostKeyChecking=accept-new'",
    ]

    if expanded_key_path and expanded_key_path.exists():
        inventory_key_path = (
            "/root/.ssh/id_ed25519"
            if sys.platform == "win32"
            else str(expanded_key_path)
        )
        inventory_parts.append(f"ansible_ssh_private_key_file={inventory_key_path}")

    return "[target]\n" + " ".join(inventory_parts) + "\n"


def _rebuild_preview(server: dict[str, Any]) -> None:
    parts: list[str] = []

    ssh_status = server.get("ssh_status", "")
    if ssh_status:
        parts.append(f"SSH {ssh_status}")

    ansible_status = server.get("ansible_status", "")
    if ansible_status:
        parts.append(f"Ansible {ansible_status}")

    sudo_status = server.get("sudo_status", "")
    if sudo_status:
        parts.append(f"Sudo {sudo_status}")

    last_check = server.get("last_check", "")
    if last_check:
        parts.append(last_check)

    server["preview"] = " · ".join(parts) if parts else "Chưa kiểm tra"


def test_ssh(server_id: str) -> tuple[bool, str]:
    server = find_server(server_id)
    if not server:
        return False, "Không tìm thấy server."

    destination = f"{server['ssh_user']}@{server['ip']}"
    command = [
        "ssh",
        *_ssh_key_args(server),
        "-p",
        str(server.get("ssh_port", 22)),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=accept-new",
        destination,
        "hostname",
    ]

    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
        raw_output = (completed.stdout + completed.stderr).strip()
        success = completed.returncode == 0
    except FileNotFoundError:
        success = False
        raw_output = "Không tìm thấy lệnh SSH trên máy chạy Platform. Cài OpenSSH Client hoặc chạy Platform bằng WSL."
    except OSError as exc:
        success = False
        raw_output = f"Không thể chạy lệnh SSH: {exc}"
    except subprocess.TimeoutExpired:
        success = False
        raw_output = "SSH timeout sau 15 giây."

    server["status"] = "Online" if success else "SSH Failed"
    server["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    server["last_output"] = raw_output
    server["ssh_status"] = "OK" if success else "Failed"
    _rebuild_preview(server)
    update_server(server)

    if success:
        hostname = completed.stdout.strip().splitlines()[0] if completed.stdout.strip() else server["name"]
        return True, f"SSH thành công tới {server['name']} ({server['ip']}). Hostname: {hostname}."

    return False, f"SSH thất bại tới {server['name']} ({server['ip']}). {raw_output}"


def bootstrap_sudo_nopasswd(server_id: str, sudo_password: str) -> tuple[bool, str]:
    server = find_server(server_id)
    if not server:
        return False, "Không tìm thấy server."

    # Kiểm tra xem sudo NOPASSWD đã hoạt động chưa — nếu rồi thì không cần bootstrap lại
    already_ready, ready_msg = test_sudo_nopasswd(server_id)
    if already_ready:
        return True, f"Sudo NOPASSWD đã sẵn sàng trên {server['name']} ({server['ip']}), không cần bootstrap lại. {ready_msg}"

    sudo_password = sudo_password.strip()
    if not sudo_password:
        return False, "Vui lòng nhập sudo password để bootstrap quyền sudo NOPASSWD."

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    inventory_file = DATA_DIR / f"ansible-{server['id']}.ini"
    inventory_file.write_text(_ansible_inventory_content(server), encoding="utf-8")

    sudoers_file = f"/etc/sudoers.d/luanvan-{server['ssh_user']}"
    sudoers_rule = f"{server['ssh_user']} ALL=(ALL) NOPASSWD:ALL"
    shell_script = (
        f"printf '%s\\n' '{sudoers_rule}' > {sudoers_file} && "
        f"chmod 440 {sudoers_file} && "
        f"visudo -cf {sudoers_file}"
    )

    with temporary_ansible_extra_vars(
        {"ansible_become_password": sudo_password}
    ) as extra_vars_file:
        command = [
            "ansible",
            "target",
            "-i",
            str(inventory_file),
            "-b",
            "-m",
            "shell",
            "-a",
            shell_script,
            "--extra-vars",
            f"@{extra_vars_file}",
        ]

        try:
            completed, controller_error = _run_ansible_command(command, inventory_file)
            if controller_error:
                raise OSError(controller_error)
            raw_output = (completed.stdout + completed.stderr).strip()
            success = completed.returncode == 0
        except FileNotFoundError:
            success = False
            raw_output = "Không tìm thấy lệnh Ansible trên máy chạy Platform. Cài Ansible hoặc chạy Platform bằng WSL."
        except OSError as exc:
            success = False
            raw_output = f"Không thể chạy lệnh Ansible: {exc}"
        except subprocess.TimeoutExpired:
            success = False
            raw_output = "Bootstrap sudo timeout sau 40 giây."

    if success:
        verify_success, verify_output = test_sudo_nopasswd(server_id)
        success = verify_success
        raw_output = f"{raw_output}\n\nVERIFY NOPASSWD:\n{verify_output}".strip()

    server = find_server(server_id) or server
    server["status"] = "Sudo Ready" if success else "Sudo Failed"
    server["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    server["last_output"] = raw_output
    server["sudo_status"] = "Ready" if success else "Failed"
    _rebuild_preview(server)
    update_server(server)

    if success:
        return True, f"Bootstrap sudo NOPASSWD thành công cho {server['name']} ({server['ip']}). Các lần install sau không cần nhập sudo password."
    return False, f"Bootstrap sudo NOPASSWD thất bại cho {server['name']} ({server['ip']}). {raw_output}"


def test_sudo_nopasswd(server_id: str) -> tuple[bool, str]:
    server = find_server(server_id)
    if not server:
        return False, "Không tìm thấy server."

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    inventory_file = DATA_DIR / f"ansible-{server['id']}.ini"
    inventory_file.write_text(_ansible_inventory_content(server), encoding="utf-8")

    command = [
        "ansible",
        "target",
        "-i",
        str(inventory_file),
        "-b",
        "-m",
        "command",
        "-a",
        "whoami",
        "-o",
    ]

    try:
        completed, controller_error = _run_ansible_command(command, inventory_file)
        if controller_error:
            raise OSError(controller_error)
        raw_output = (completed.stdout + completed.stderr).strip()
        success = completed.returncode == 0 and "root" in raw_output
    except FileNotFoundError:
        success = False
        raw_output = "Không tìm thấy lệnh Ansible trên máy chạy Platform. Cài Ansible hoặc chạy Platform bằng WSL."
    except OSError as exc:
        success = False
        raw_output = f"Không thể chạy lệnh Ansible: {exc}"
    except subprocess.TimeoutExpired:
        success = False
        raw_output = "Test sudo NOPASSWD timeout sau 25 giây."

    server["status"] = "Sudo Ready" if success else "Sudo Failed"
    server["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    server["last_output"] = raw_output
    server["sudo_status"] = "Ready" if success else "Failed"
    _rebuild_preview(server)
    update_server(server)

    if success:
        return True, f"Sudo NOPASSWD đã sẵn sàng trên {server['name']} ({server['ip']})."
    return False, f"Sudo NOPASSWD chưa sẵn sàng trên {server['name']} ({server['ip']}). {raw_output}"


def bootstrap_multiple_servers(server_ids: list[str], sudo_password: str) -> tuple[bool, str]:
    if not server_ids:
        return False, "Vui lòng chọn ít nhất 1 server để bootstrap sudo."

    results: list[str] = []
    all_success = True

    for server_id in server_ids:
        success, message = bootstrap_sudo_nopasswd(server_id, sudo_password)
        all_success = all_success and success
        status = "PASS" if success else "FAIL"
        results.append(f"[{status}] {message}")

    summary = "\n".join(results)
    if all_success:
        return True, f"Bootstrap sudo NOPASSWD thành công cho tất cả {len(server_ids)} server được chọn.\n{summary}"

    return False, f"Có server bootstrap sudo thất bại trong {len(server_ids)} server được chọn.\n{summary}"


def test_ansible_ping(server_id: str) -> tuple[bool, str]:
    server = find_server(server_id)
    if not server:
        return False, "Không tìm thấy server."

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    inventory_file = DATA_DIR / f"ansible-{server['id']}.ini"
    inventory_file.write_text(_ansible_inventory_content(server), encoding="utf-8")

    command = [
        "ansible",
        "target",
        "-i",
        str(inventory_file),
        "-m",
        "ping",
        "-o",
    ]

    try:
        completed, controller_error = _run_ansible_command(command, inventory_file)
        if controller_error:
            raise OSError(controller_error)
        raw_output = (completed.stdout + completed.stderr).strip()
        success = completed.returncode == 0 and "pong" in raw_output
    except FileNotFoundError:
        success = False
        raw_output = "Không tìm thấy lệnh Ansible trên máy chạy Platform. Cài Ansible hoặc chạy Platform bằng WSL."
    except OSError as exc:
        success = False
        raw_output = f"Không thể chạy lệnh Ansible: {exc}"
    except subprocess.TimeoutExpired:
        success = False
        raw_output = "Ansible ping timeout sau 25 giây."

    server["status"] = "Online" if success else "Ansible Failed"
    server["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    server["last_output"] = raw_output
    server["ansible_status"] = "OK (pong)" if success else "Failed"
    _rebuild_preview(server)
    update_server(server)

    if success:
        return True, f"Ansible ping thành công tới {server['name']} ({server['ip']}): pong."

    return False, f"Ansible ping thất bại tới {server['name']} ({server['ip']}). {raw_output}"


def test_multiple_servers(server_ids: list[str], test_type: str) -> tuple[bool, str]:
    if not server_ids:
        return False, "Vui lòng chọn ít nhất 1 server để kiểm tra."

    results: list[str] = []
    all_success = True

    for server_id in server_ids:
        if test_type == "ssh":
            success, message = test_ssh(server_id)
            label = "SSH"
        else:
            success, message = test_ansible_ping(server_id)
            label = "Ansible"

        all_success = all_success and success
        status = "PASS" if success else "FAIL"
        results.append(f"[{status}] {label}: {message}")

    summary = "\n".join(results)
    if all_success:
        return True, f"Tất cả {len(server_ids)} server được chọn đã kiểm tra thành công.\n{summary}"

    return False, f"Có server kiểm tra thất bại trong {len(server_ids)} server được chọn.\n{summary}"


# ---------------------------------------------------------------------------
# network scan — auto-discover servers on a subnet
# ---------------------------------------------------------------------------

def scan_network(
    subnet: str,
    ssh_user: str,
    ssh_key_path: str,
    ssh_port: int = 22,
    timeout: int = 5,
) -> list[dict[str, Any]]:
    """Scan a subnet range for reachable SSH servers.

    Parameters
    ----------
    subnet : str
        CIDR notation (e.g. ``10.0.0.0/24``) or explicit range (``10.0.0.1-10.0.0.254``).
    ssh_user : str
        SSH username to try on each host.
    ssh_key_path : str
        Path to SSH private key.
    ssh_port : int
        SSH port (default 22).
    timeout : int
        Seconds to wait per host.

    Returns list of discovered servers with ``ip``, ``hostname``, ``role``.
    """
    import ipaddress

    # --- resolve comma-list / CIDR / range → list of IPs ---
    if "," in subnet:
        ips = [ip.strip() for ip in subnet.split(",") if ip.strip()]
    elif "-" in subnet:
        start, end = subnet.split("-")
        start_ip = ipaddress.IPv4Address(start.strip())
        end_ip = ipaddress.IPv4Address(end.strip())
        ips = [str(ipaddress.IPv4Address(i)) for i in range(int(start_ip), int(end_ip) + 1)]
    elif "/" in subnet:
        net = ipaddress.IPv4Network(subnet, strict=False)
        ips = [str(ip) for ip in net.hosts()]
    else:
        ips = [subnet.strip()]

    discovered: list[dict[str, Any]] = []
    ssh_users = [u.strip() for u in ssh_user.split(",") if u.strip()]
    for ip in ips:
        found_user = ""
        found_hostname = ""
        for user in ssh_users:
            ok, hostname = _quick_ssh_check(ip, user, ssh_key_path, ssh_port, timeout)
            if ok:
                found_user = user
                found_hostname = hostname
                break
        if not found_user:
            continue
        role = "Worker"
        lower = found_hostname.lower()
        if "master" in lower or "control" in lower:
            role = "Master"
        discovered.append({
            "ip": ip,
            "hostname": found_hostname,
            "role": role,
            "ssh_user": found_user,
            "ssh_port": ssh_port,
        })
    return discovered


def ping_scan_network(subnet: str, timeout: int = 2) -> list[dict[str, Any]]:
    """Quick scan via ICMP ping — no SSH credentials needed.

    Returns list of live hosts with ``ip`` and ``hostname`` (empty if no reverse DNS).
    """
    import ipaddress

    if "," in subnet:
        ips = [ip.strip() for ip in subnet.split(",") if ip.strip()]
    elif "-" in subnet:
        start, end = subnet.split("-")
        start_ip = ipaddress.IPv4Address(start.strip())
        end_ip = ipaddress.IPv4Address(end.strip())
        ips = [str(ipaddress.IPv4Address(i)) for i in range(int(start_ip), int(end_ip) + 1)]
    elif "/" in subnet:
        net = ipaddress.IPv4Network(subnet, strict=False)
        ips = [str(ip) for ip in net.hosts()]
    else:
        ips = [subnet.strip()]

    discovered: list[dict[str, Any]] = []
    for ip in ips:
        try:
            result = subprocess.run(
                ["ping", "-c", "1", "-W", str(timeout), ip],
                capture_output=True, text=True, timeout=timeout + 2,
            )
            if result.returncode == 0:
                discovered.append({"ip": ip, "hostname": "", "role": "Unknown"})
        except Exception:
            pass
    return discovered


def _quick_ssh_check(ip: str, user: str, key: str, port: int, timeout: int) -> tuple[bool, str]:
    """Run ``hostname`` via SSH. Returns (ok, hostname)."""
    cmd = [
        "ssh",
        "-i", str(Path(key).expanduser()),
        "-p", str(port),
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=3",
        "-o", "BatchMode=yes",
        f"{user}@{ip}",
        "hostname",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, ""
    except Exception:
        return False, ""
