import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import BASE_DIR
from app.delivery_store import list_applications as list_applications_from_db
from app.delivery_store import (
    database_path,
    migrate_default_json_state,
    replace_applications,
    upsert_application_record,
)
from app.json_store import is_list_of_dicts, mask_secrets, read_json, write_json
from app.registry_credentials import save_registry_credential
from app.webhook_secrets import save_webhook_secret

DATA_DIR = BASE_DIR / "app" / "data"
APPLICATIONS_FILE = DATA_DIR / "applications.json"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", value.lower().strip())
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug or "application"


def _default_applications() -> list[dict[str, Any]]:
    return [
        {
            "id": "demo-nginx",
            "project_id": 1,
            "name": "demo-nginx",
            "owner": "team-demo",
            "namespace": "demo-nginx",
            "source_type": "docker",
            "docker_image": "nginx:stable-alpine",
            "github_url": "",
            "description": "Demo application deployed from Docker Hub image.",
            "services": [
                {
                    "name": "web",
                    "image": "nginx:stable-alpine",
                    "container_port": 80,
                    "replicas": 1,
                    "service_type": "NodePort",
                    "node_port": "",
                    "env": [],
                    "cpu_request": "100m",
                    "cpu_limit": "500m",
                    "memory_request": "128Mi",
                    "memory_limit": "512Mi",
                    "min_replicas": 2,
                    "max_replicas": 5,
                    "autoscaling": False,
                    "cpu_threshold": 70,
                }
            ],
            "status": "Draft",
            "url": "",
            "last_deployed_at": "",
            "created_at": _now(),
            "updated_at": _now(),
            "activity_logs": [
                {
                    "time": _now(),
                    "type": "CREATE",
                    "message": "Application mẫu được tạo từ Docker image nginx:stable-alpine.",
                    "status": "Done",
                }
            ],
        }
    ]


def ensure_applications_file() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not APPLICATIONS_FILE.exists():
        save_applications(_default_applications())


def load_applications() -> list[dict[str, Any]]:
    migrate_default_json_state()
    applications = list_applications_from_db()
    return applications or _default_applications()


def save_applications(applications: list[dict[str, Any]]) -> None:
    if not is_list_of_dicts(applications):
        raise ValueError("applications must be a list of objects")
    migrate_default_json_state()
    replace_applications(applications)


def can_access_application(
    application: dict[str, Any], user: Any, project_id: int | None = None
) -> bool:
    """Authorize project-scoped apps, retaining legacy ownership compatibility."""
    application_project_id = application.get("project_id")
    if application_project_id is not None:
        try:
            application_project_id = int(application_project_id)
        except (TypeError, ValueError):
            return False
        if project_id is not None and application_project_id != int(project_id):
            return False
        return application_project_id in _accessible_project_ids(user)

    # Records from isolated unit tests or pre-A.4 SQLite stores have no project.
    # Runtime migration 0005 assigns every persisted application a project.
    if getattr(user, "role", "") in {"Admin", "Viewer"}:
        return True
    return application.get("user_id") == getattr(user, "id", None)


def load_accessible_applications(
    user: Any, project_id: int | None = None
) -> list[dict[str, Any]]:
    accessible_project_ids = _accessible_project_ids(user)
    applications: list[dict[str, Any]] = []
    for application in load_applications():
        application_project_id = application.get("project_id")
        if application_project_id is None:
            if can_access_application(application, user, project_id=project_id):
                applications.append(application)
            continue
        try:
            application_project_id = int(application_project_id)
        except (TypeError, ValueError):
            continue
        if project_id is not None and application_project_id != int(project_id):
            continue
        if application_project_id in accessible_project_ids:
            applications.append(application)
    return applications


def _accessible_project_ids(user: Any) -> set[int]:
    """Load the user's active project scope once to avoid per-app queries."""
    from app.db import db
    from app.models import Project, ProjectMembership

    query = db.session.query(Project.id).filter(Project.status == Project.STATUS_ACTIVE)
    if not getattr(user, "is_admin", False):
        query = query.join(ProjectMembership).filter(
            ProjectMembership.user_id == getattr(user, "id", None),
            ProjectMembership.status == ProjectMembership.STATUS_ACTIVE,
        )
    return {project_id for (project_id,) in query.all()}


def find_application(application_id: str) -> dict[str, Any] | None:
    return next((app for app in load_applications() if app["id"] == application_id), None)


def find_accessible_application(
    application_id: str, user: Any, project_id: int | None = None
) -> dict[str, Any] | None:
    application = find_application(application_id)
    if application and can_access_application(application, user, project_id=project_id):
        return application
    return None


def save_application(updated_application: dict[str, Any]) -> None:
    updated_application["updated_at"] = _now()
    migrate_default_json_state()
    upsert_application_record(updated_application)


def _project_delivery_connection():
    from app.db import db

    engine = db.session.get_bind()
    orm_database = engine.url.database
    if (
        engine.dialect.name == "sqlite"
        and orm_database
        and Path(orm_database).resolve() == database_path().resolve()
    ):
        # The route reservation already holds SQLite's write lock on this file.
        return db.session.connection().connection.driver_connection
    return None


def parse_env_map(raw_data: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in raw_data.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def parse_env_lines(raw_env: str) -> list[dict[str, str]]:
    env: list[dict[str, str]] = []
    for line in raw_env.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        env.append({"name": key.strip(), "value": value.strip()})
    return env

def _bounded_int(value: Any, field: str, default: int, minimum: int, maximum: int) -> int:
    raw = default if value in (None, "") else value
    try:
        parsed = int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} phải là số nguyên.") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{field} phải nằm trong khoảng {minimum}-{maximum}.")
    return parsed



def add_activity(application: dict[str, Any], event_type: str, message: str, status: str = "Done") -> None:
    application.setdefault("activity_logs", []).insert(
        0,
        {
            "time": _now(),
            "type": event_type,
            "message": mask_secrets(message),
            "status": status,
        },
    )


def _parse_services_from_form(form: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse danh sách services từ form multi-service.

    Form gửi các field dạng array:
      service_names[], service_images[], service_ports[], service_replicas[],
      service_types[], service_node_ports[], service_envs[]

    Fallback: nếu không có service_names[] thì parse single-service cũ.
    """
    application_id = slugify(form.get("name", ""))
    names = form.getlist("service_names")
    if not names:
        # fallback single-service form cũ
        default_image = form.get("docker_image", "").strip()
        image = default_image or f"{slugify(form.get('owner', '').strip())}/{slugify(form.get('name', '').strip())}:latest"
        raw_cmd = form.get("service_command", "").strip()
        raw_args = form.get("service_args", "").strip()
        return [
            {
                "name": slugify(form.get("service_name", "web").strip() or "web"),
                "image": image,
                "container_port": _bounded_int(form.get("container_port"), "Container port", 80, 1, 65535),
                "replicas": _bounded_int(form.get("replicas"), "Replicas", 1, 1, 100),
                "service_type": form.get("service_type", "NodePort").strip(),
                "node_port": form.get("node_port", "").strip(),
                "env": parse_env_lines(form.get("env", "")),
                "command": [c.strip() for c in raw_cmd.split(",") if c.strip()],
                "args": [c.strip() for c in raw_args.split(",") if c.strip()],
                "public": form.get("service_public", "on") == "on",
                "workload_type": form.get("service_workload_type", "web").strip() or "web",
                "runtime_profile": form.get("runtime_profile", "auto").strip() or "auto",
                "build_context": form.get("build_context", ".").strip() or ".",
                "dockerfile_path": form.get("dockerfile_path", "Dockerfile").strip() or "Dockerfile",
                "cpu_request": form.get("cpu_request", "100m").strip() or "100m",
                "cpu_limit": form.get("cpu_limit", "500m").strip() or "500m",
                "memory_request": form.get("memory_request", "128Mi").strip() or "128Mi",
                "memory_limit": form.get("memory_limit", "512Mi").strip() or "512Mi",
                "min_replicas": _bounded_int(form.get("min_replicas"), "Min replicas", 2, 1, 100),
                "max_replicas": _bounded_int(form.get("max_replicas"), "Max replicas", 5, 1, 100),
                "autoscaling": form.get("autoscaling") == "on",
                "cpu_threshold": _bounded_int(form.get("cpu_threshold"), "CPU threshold", 50, 1, 100),
            }
        ]

    images = form.getlist("service_images")
    ports = form.getlist("service_ports")
    replicas_list = form.getlist("service_replicas")
    types = form.getlist("service_types")
    node_ports = form.getlist("service_node_ports")
    envs = form.getlist("service_envs")
    commands = form.getlist("service_commands")
    args_list = form.getlist("service_args")
    publics = form.getlist("service_publics")
    workload_types = form.getlist("service_workload_types")
    runtime_profiles = form.getlist("service_runtime_profiles")
    database_bindings = form.getlist("service_database_bindings")
    ingress_hosts = form.getlist("service_ingress_hosts")
    ingress_paths = form.getlist("service_ingress_paths")
    ingress_tls_values = form.getlist("service_ingress_tls")
    auto_route_values = form.getlist("service_auto_routes")
    build_contexts = form.getlist("service_build_contexts")
    dockerfile_paths = form.getlist("service_dockerfile_paths")
    build_required_values = form.getlist("service_build_required")
    probe_modes = form.getlist("service_probe_modes")
    health_paths = form.getlist("service_health_paths")
    runtime_profile = form.get("runtime_profile", "auto").strip().lower() or "auto"
    allowed_profiles = {
        "auto", "dockerfile", "static", "php", "node", "python", "java", "go", "custom"
    }
    if runtime_profile not in allowed_profiles:
        raise ValueError("Deployment profile không hợp lệ.")

    services: list[dict[str, Any]] = []
    for i, name_raw in enumerate(names):
        name = slugify(name_raw.strip() or f"svc-{i+1}")
        image = images[i].strip() if i < len(images) else ""
        if not image:
            default_img = form.get("docker_image", "").strip()
            image = default_img or f"{slugify(form.get('owner', '').strip())}/{slugify(form.get('name', '').strip())}:latest"
        port = _bounded_int(ports[i] if i < len(ports) else None, f"Service {i + 1} port", 80, 1, 65535)
        replicas = _bounded_int(replicas_list[i] if i < len(replicas_list) else None, f"Service {i + 1} replicas", 1, 1, 100)
        svc_type = types[i].strip() if i < len(types) and types[i] else "ClusterIP"
        node_port = node_ports[i].strip() if i < len(node_ports) else ""
        env_raw = envs[i].strip() if i < len(envs) else ""
        workload_type = (
            workload_types[i].strip().lower()
            if i < len(workload_types) and workload_types[i]
            else "web"
        )
        role_tokens = {
            token for token in re.split(r"[^a-z0-9]+", f"{name} {image}".lower())
            if token
        }
        if role_tokens.intersection({
            "db", "database", "mysql", "mariadb", "postgres", "postgresql",
            "redis", "cache",
        }):
            workload_type = "internal"
        if workload_type not in {"web", "worker", "internal"}:
            raise ValueError(f"Loại workload của service {name} không hợp lệ.")
        service_runtime_profile = (
            runtime_profiles[i].strip().lower()
            if i < len(runtime_profiles) and runtime_profiles[i]
            else runtime_profile
        )
        if service_runtime_profile not in allowed_profiles:
            raise ValueError(f"Runtime profile của service {name} không hợp lệ.")
        build_context = (
            build_contexts[i].strip()
            if i < len(build_contexts) and build_contexts[i].strip()
            else form.get("build_context", ".").strip() or "."
        )
        dockerfile_path = (
            dockerfile_paths[i].strip()
            if i < len(dockerfile_paths) and dockerfile_paths[i].strip()
            else form.get("dockerfile_path", "Dockerfile").strip() or "Dockerfile"
        )
        ingress_host = (
            ingress_hosts[i].strip() if i < len(ingress_hosts) else ""
        )
        ingress_path = (
            ingress_paths[i].strip() if i < len(ingress_paths) else "/"
        )
        ingress_tls = (
            ingress_tls_values[i] != "off"
            if i < len(ingress_tls_values)
            else True
        )
        ingress = None
        requested_public = (
            workload_type == "web"
            and (publics[i] == "on" if i < len(publics) else False)
        )
        automatic_route = (
            i < len(auto_route_values) and auto_route_values[i] == "on"
        )
        if ingress_host or (requested_public and automatic_route):
            from app.modules.networking.service import (
                automatic_hostname,
                build_ingress,
                validate_custom_domain,
            )

            if ingress_host:
                selected_hostname = validate_custom_domain(ingress_host)
                route_mode = "custom"
            else:
                selected_hostname = automatic_hostname(application_id, name)
                route_mode = "auto"
            ingress = build_ingress(
                selected_hostname,
                ingress_path,
                ingress_tls,
                os.getenv("CERT_MANAGER_CLUSTER_ISSUER", "letsencrypt-prod"),
                route_mode,
            )
            # Traefik reaches the Service inside the cluster; exposing a second
            # NodePort is unnecessary and consumes an avoidable public port.
            svc_type = "ClusterIP"
            node_port = ""
        if workload_type in {"worker", "internal"}:
            svc_type = "ClusterIP"
            node_port = ""
            ingress = None
        if workload_type == "internal":
            requested_public = False
        is_public = requested_public
        if ingress:
            is_public = True
        build_required = not (
            i < len(build_required_values)
            and build_required_values[i] == "off"
        )
        if not build_required and not image:
            raise ValueError(
                f"Service nội bộ {name} không build từ source nên phải có image nền."
            )
        probe_mode = (
            probe_modes[i].strip().lower()
            if i < len(probe_modes) and probe_modes[i]
            else ("tcp" if workload_type in {"web", "internal"} else "off")
        )
        if probe_mode not in {"off", "tcp", "http"}:
            raise ValueError(f"Kiểu health probe của service {name} không hợp lệ.")
        health_path = (
            health_paths[i].strip()
            if i < len(health_paths) and health_paths[i].strip()
            else ingress_path
        )
        if probe_mode == "http":
            from app.modules.networking.service import normalize_path

            health_path = normalize_path(health_path)
        probes: dict[str, Any] = {}
        if probe_mode in {"tcp", "http"}:
            probe_action = (
                {"type": "httpGet", "path": health_path, "port": port}
                if probe_mode == "http"
                else {"type": "tcpSocket", "port": port}
            )
            probes = {
                "startupProbe": {
                    **probe_action,
                    "periodSeconds": 3,
                    "timeoutSeconds": 2,
                    "failureThreshold": 40,
                },
                "readinessProbe": {
                    **probe_action,
                    "periodSeconds": 5,
                    "timeoutSeconds": 2,
                    "failureThreshold": 6,
                },
                "livenessProbe": {
                    **probe_action,
                    "initialDelaySeconds": 15,
                    "periodSeconds": 10,
                    "timeoutSeconds": 2,
                    "failureThreshold": 3,
                },
            }
        services.append({
            "name": name,
            "image": image,
            "container_port": port,
            "replicas": replicas,
            "service_type": svc_type,
            "node_port": node_port,
            "public": is_public,
            "workload_type": workload_type,
            "runtime_profile": service_runtime_profile,
            "build_context": build_context,
            "dockerfile_path": dockerfile_path,
            "build_required": build_required,
            "probe_mode": probe_mode,
            "health_path": health_path if probe_mode == "http" else "",
            "database_binding": (
                database_bindings[i] == "on" if i < len(database_bindings) else False
            ),
            "env": parse_env_lines(env_raw),
            "command": [c.strip() for c in (commands[i].split(",") if i < len(commands) and commands[i] else "") if c.strip()],
            "args": [c.strip() for c in (args_list[i].split(",") if i < len(args_list) and args_list[i] else "") if c.strip()],
            "cpu_request": form.get("cpu_request", "100m").strip() or "100m",
            "cpu_limit": form.get("cpu_limit", "500m").strip() or "500m",
            "memory_request": form.get("memory_request", "128Mi").strip() or "128Mi",
            "memory_limit": form.get("memory_limit", "512Mi").strip() or "512Mi",
            "min_replicas": _bounded_int(form.get("min_replicas"), "Min replicas", max(replicas, 2), 1, 100),
            "max_replicas": _bounded_int(form.get("max_replicas"), "Max replicas", max(replicas, 5), 1, 100),
            "autoscaling": form.get("autoscaling") == "on",
            "cpu_threshold": _bounded_int(form.get("cpu_threshold"), "CPU threshold", 50, 1, 100),
            **probes,
            **({"ingress": ingress} if ingress else {}),
        })

    return services


def _parse_database_from_form(
    form: dict[str, Any], application_id: str
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Build an optional managed database without persisting plaintext secrets.

    The returned secret map is written to the application secret store only
    after quota validation succeeds. Database configuration persisted with the
    application contains secret references, never the submitted password.
    """
    if form.get("database_enabled") != "on":
        return [], {}

    engine = form.get("database_engine", "mysql").strip().lower()
    if engine not in {"mysql", "postgresql"}:
        raise ValueError("Database chỉ hỗ trợ MySQL hoặc PostgreSQL.")

    service_name = slugify(
        form.get("database_service_name", "").strip()
        or ("mysql" if engine == "mysql" else "postgresql")
    )
    default_database_name = application_id.replace("-", "_")
    if default_database_name and default_database_name[0].isdigit():
        default_database_name = f"app_{default_database_name}"
    database_name = form.get("database_name", "").strip() or default_database_name
    username = form.get("database_username", "").strip() or "app"
    password = form.get("database_password", "")
    storage_size = form.get("database_storage_size", "1Gi").strip() or "1Gi"
    init_sql_path = form.get("database_init_sql_path", "").strip()

    import re

    identifier_pattern = r"[A-Za-z_][A-Za-z0-9_]{0,62}"
    if not service_name:
        raise ValueError("Tên service database không hợp lệ.")
    if not re.fullmatch(identifier_pattern, database_name):
        raise ValueError(
            "Tên database chỉ gồm chữ, số, dấu gạch dưới và không bắt đầu bằng số."
        )
    if not re.fullmatch(identifier_pattern, username):
        raise ValueError(
            "Database username chỉ gồm chữ, số, dấu gạch dưới và không bắt đầu bằng số."
        )
    if len(password) < 8:
        raise ValueError("Mật khẩu database phải có ít nhất 8 ký tự.")
    if not re.fullmatch(r"[1-9]\d*(?:Ki|Mi|Gi|Ti)", storage_size):
        raise ValueError("Dung lượng database phải có dạng Kubernetes, ví dụ 1Gi.")
    if init_sql_path:
        from app.modules.pipeline.build import validate_repository_path

        init_sql_path = validate_repository_path(init_sql_path, "File SQL khởi tạo")
        if not init_sql_path.lower().endswith(".sql"):
            raise ValueError("File khởi tạo database phải có phần mở rộng .sql.")

    database: dict[str, Any] = {
        "name": service_name,
        "engine": engine,
        "kind": "StatefulSet",
        "replicas": 1,
        "storage_size": storage_size,
        "service_type": "ClusterIP",
        "public": False,
        "cpu_request": "100m",
        "cpu_limit": "500m",
        "memory_request": "256Mi",
        "memory_limit": "512Mi",
        "init_sql_path": init_sql_path,
    }
    secrets = {"DB_PASSWORD": password}
    if engine == "mysql":
        database.update({
            "image": "mysql:8.0",
            "port": 3306,
            "mount_path": "/var/lib/mysql",
            "env": [
                {"name": "MYSQL_DATABASE", "value": database_name},
                {"name": "MYSQL_USER", "value": username},
            ],
            "secret_refs": [
                {"name": "MYSQL_PASSWORD", "key": "DB_PASSWORD"},
                {"name": "MYSQL_ROOT_PASSWORD", "key": "DB_ROOT_PASSWORD"},
            ],
        })
        secrets["DB_ROOT_PASSWORD"] = password
    else:
        database.update({
            "image": "postgres:16-alpine",
            "port": 5432,
            "mount_path": "/var/lib/postgresql/data",
            "env": [
                {"name": "POSTGRES_DB", "value": database_name},
                {"name": "POSTGRES_USER", "value": username},
            ],
            "secret_refs": [
                {"name": "POSTGRES_PASSWORD", "key": "DB_PASSWORD"},
            ],
        })

    return [database], secrets


def create_application(
    form: dict[str, Any], user: Any, project_id: int | None = None
) -> dict[str, Any]:
    if project_id is None:
        return _create_application(form, user, project_id)
    from app.modules.projects.service import project_lifecycle_lock

    with project_lifecycle_lock():
        return _create_application(form, user, project_id)


def _create_application(
    form: dict[str, Any], user: Any, project_id: int | None
) -> dict[str, Any]:
    name = form.get("name", "").strip()
    application_id = slugify(name)
    requested_namespace = form.get("namespace", "").strip()
    if project_id is not None:
        from app.db import db
        from app.models import Project
        from app.modules.projects.service import project_namespace

        project = db.session.get(Project, int(project_id))
        if project is None:
            raise ValueError("Project không tồn tại.")
        namespace = project_namespace(project)
    elif getattr(user, "is_admin", False):
        namespace = requested_namespace or application_id
    else:
        namespace = f"user-{user.id}-{application_id}"
    owner = form.get("owner", "").strip() or "developer"
    source_type = form.get("source_type", "docker").strip()
    docker_image = form.get("docker_image", "").strip()
    github_url = form.get("github_url", "").strip()
    if not name:
        raise ValueError("Tên application không được để trống.")
    if source_type not in {"docker", "github"}:
        raise ValueError("Source type chỉ có thể là docker hoặc github.")
    if source_type == "github":
        from app.modules.pipeline.build import (
            validate_git_ref,
            validate_repository_path,
            validate_repository_url,
        )

        github_url = validate_repository_url(github_url)
        validate_git_ref(form.get("default_branch", "main"), "Default branch")
        if form.get("requested_ref", "").strip():
            validate_git_ref(form.get("requested_ref", ""), "Commit/ref")
        validate_repository_path(form.get("build_context", "."), "Build context")
        validate_repository_path(form.get("dockerfile_path", "Dockerfile"), "Dockerfile path")

    services = _parse_services_from_form(form)
    if not services:
        raise ValueError("Application phải có ít nhất một service.")
    service_names = [service["name"] for service in services]
    if len(service_names) != len(set(service_names)):
        raise ValueError("Tên các service trong application không được trùng nhau.")
    for service in services:
        if service["min_replicas"] > service["max_replicas"]:
            raise ValueError("Min replicas không được lớn hơn max replicas.")
        if service.get("node_port"):
            _bounded_int(service["node_port"], "NodePort", 30000, 30000, 32767)
        if source_type == "github":
            from app.modules.pipeline.build import validate_repository_path

            validate_repository_path(
                service.get("build_context", "."),
                f"Build context ({service['name']})",
            )
            validate_repository_path(
                service.get("dockerfile_path", "Dockerfile"),
                f"Dockerfile path ({service['name']})",
            )
    image = docker_image or services[0]["image"]
    databases, database_secrets = _parse_database_from_form(form, application_id)

    if databases:
        database = databases[0]
        if any(service.get("name") == database["name"] for service in services):
            raise ValueError("Tên service database không được trùng với service ứng dụng.")
        connection_env = {
            "DB_HOST": f"{application_id}-{database['name']}",
            "DB_PORT": str(database["port"]),
            "DB_NAME": next(
                item["value"] for item in database["env"]
                if item["name"] in {"MYSQL_DATABASE", "POSTGRES_DB"}
            ),
            "DB_USER": next(
                item["value"] for item in database["env"]
                if item["name"] in {"MYSQL_USER", "POSTGRES_USER"}
            ),
        }
        bound_services = [service for service in services if service.get("database_binding")]
        if not bound_services:
            bound_services = [services[0]]
            services[0]["database_binding"] = True
        for bound_service in bound_services:
            existing_env_names = {
                item.get("name") for item in bound_service.get("env", [])
            }
            bound_service.setdefault("env", []).extend(
                {"name": name, "value": value}
                for name, value in connection_env.items()
                if name not in existing_env_names
            )
            existing_secret_names = {
                item.get("name") for item in bound_service.get("secret_refs", [])
            }
            if "DB_PASSWORD" not in existing_env_names | existing_secret_names:
                bound_service.setdefault("secret_refs", []).append({
                    "name": "DB_PASSWORD",
                    "key": "DB_PASSWORD",
                })
    else:
        for service in services:
            service["database_binding"] = False

    # Registry config for GitHub source builds
    # GitHub builds inherit the Platform-managed registry credential by
    # default. Legacy form fields remain accepted as an explicit override.
    registry: dict[str, Any] = {"inherit_platform": True}
    registry_url = form.get("registry_url", "").strip()
    registry_username = form.get("registry_username", "").strip()
    registry_password = form.get("registry_password", "").strip()
    if registry_url or registry_username or registry_password:
        registry = {
            "url": registry_url or "docker.io",
            "username": registry_username,
            "inherit_platform": False,
        }

    applications = load_applications()
    if any(app.get("id") == application_id for app in applications):
        raise ValueError(f"Application '{application_id}' đã tồn tại.")

    application = {
        "id": application_id,
        **({"project_id": int(project_id)} if project_id is not None else {}),
        "name": name,
        "owner": owner,
        "user_id": user.id,
        "namespace": namespace,
        "source_type": source_type,
        "docker_image": docker_image,
        "github_url": github_url,
        "default_branch": form.get("default_branch", "main").strip() or "main",
        "requested_ref": form.get("requested_ref", "").strip(),
        "build_context": form.get("build_context", ".").strip() or ".",
        "dockerfile_path": form.get("dockerfile_path", "Dockerfile").strip() or "Dockerfile",
        "deployment_mode": form.get("deployment_mode", "production").strip() or "production",
        "runtime_profile": form.get("runtime_profile", "auto").strip() or "auto",
        "development_fallback_enabled": form.get("development_fallback_enabled") == "on",
        "registry": registry,
        "description": form.get("description", "").strip(),
        "config_data": parse_env_map(form.get("config_data", "")),
        "secrets": [],
        "services": services,
        "databases": databases,
        "status": "Draft",
        "url": "",
        "last_deployed_at": "",
        "created_at": _now(),
        "updated_at": _now(),
        "activity_logs": [],
    }

    # Quota validation deliberately runs before writing credentials/secrets.
    # The locked project row remains locked until the application is persisted,
    # preventing two concurrent creates from both observing the same free quota
    # on PostgreSQL.
    try:
        if project_id is not None:
            from app.modules.quotas.service import validate_application_creation

            validate_application_creation(int(project_id), application)
            from app.modules.networking.service import reserve_application_routes

            reserve_application_routes(int(project_id), application_id, services)

        # The first lookup happened before the project lock. Reload after the
        # lock so a request that waited for another create cannot overwrite the
        # application list using a stale snapshot.
        applications = load_applications()
        if any(app.get("id") == application_id for app in applications):
            raise ValueError(f"Application '{application_id}' đã tồn tại.")

        if registry_password:
            registry["credential_ref"] = save_registry_credential(
                f"user:{user.id}",
                registry_username,
                registry_password,
                registry_url or "docker.io",
            )

        secret_keys_raw = form.get("secret_keys", "").strip()
        secret_values_raw = form.get("secret_values", "").strip()
        if secret_keys_raw and secret_values_raw:
            from app.secret_store import save_secret
            keys_list = [k.strip() for k in secret_keys_raw.split(",") if k.strip()]
            vals_list = [v.strip() for v in secret_values_raw.split(",") if v.strip()]
            for i, key in enumerate(keys_list):
                val = vals_list[i] if i < len(vals_list) else ""
                if key and val:
                    save_secret(application_id, key, val)
                    application["secrets"].append(key)
        if database_secrets:
            from app.secret_store import save_secret

            for key, value in database_secrets.items():
                save_secret(application_id, key, value)
                if key not in application["secrets"]:
                    application["secrets"].append(key)
        webhook_secret = form.get("webhook_secret", "").strip()
        if source_type == "github" and webhook_secret:
            application["webhook_secret_ref"] = save_webhook_secret(
                application_id, webhook_secret
            )

        if source_type == "github":
            add_activity(
                application,
                "CREATE",
                f"Tạo application từ GitHub repository {github_url}.",
                "Ready",
            )
            if registry:
                add_activity(
                    application,
                    "CONFIG",
                    f"Đã cấu hình Docker registry {registry.get('url', 'docker.io')} cho build/push.",
                    "Done",
                )
            add_activity(
                application,
                "PIPELINE",
                "Chờ build Docker image từ GitHub source.",
                "Pending",
            )
        else:
            add_activity(
                application,
                "CREATE",
                f"Tạo application từ Docker image {image}.",
                "Ready",
            )

        sqlite_connection = _project_delivery_connection() if project_id is not None else None
        if not upsert_application_record(
            application, insert_only=True, sqlite_connection=sqlite_connection
        ):
            raise ValueError(f"Application '{application_id}' đã tồn tại.")
        if project_id is not None:
            from app.db import db

            db.session.commit()
        return application
    except Exception:
        if project_id is not None:
            from app.db import db

            db.session.rollback()
        raise


def build_pipeline_steps(application: dict[str, Any]) -> list[dict[str, str]]:
    """Build pipeline steps from latest pipeline run data (real) or fallback to static view."""
    try:
        from app.modules.pipeline.engine import get_latest_pipeline_run

        latest = get_latest_pipeline_run(application["id"])
        if latest and latest.get("stages"):
            steps: list[dict[str, str]] = []
            for stage in latest["stages"]:
                steps.append({
                    "name": stage["name"],
                    "status": stage["status"],
                    "note": stage.get("message", ""),
                })
            return steps
    except Exception:
        pass  # fallback to static view below

    source_type = application.get("source_type", "docker")
    status = application.get("status", "Draft")
    deployed = status in {"Running", "Deployed"}
    failed = "Failed" in status

    steps = []
    if source_type == "github":
        steps.extend(
            [
                {"name": "SOURCE", "status": "Done", "note": application.get("github_url", "")},
                {"name": "BUILD", "status": "Planned", "note": "Docker build/push sẽ được mở rộng ở phase sau"},
                {"name": "TEST", "status": "Planned", "note": "Container health check"},
                {"name": "PUSH", "status": "Planned", "note": "Docker Hub hoặc private registry"},
            ]
        )
    else:
        steps.append({"name": "SOURCE", "status": "Done", "note": application["services"][0]["image"]})

    steps.extend(
        [
            {"name": "DEPLOY", "status": "Done" if deployed else ("Failed" if failed else "Pending"), "note": "kubectl apply lên K3s cluster"},
            {"name": "VERIFY", "status": "Running" if deployed else ("Failed" if failed else "Waiting"), "note": "Pods, Service, health check"},
        ]
    )
    return steps


def build_github_image(application: dict[str, Any]) -> tuple[bool, str]:
    """Placeholder-ready GitHub build step.

    The project can later add Docker Hub credentials and run clone/build/push here.
    For now this records an explainable pipeline state instead of pretending to deploy source directly.
    """
    if application.get("source_type") != "github":
        return True, "Application dùng Docker image, không cần build từ GitHub."

    github_url = application.get("github_url", "")
    if not github_url:
        return False, "Thiếu GitHub repository URL."

    add_activity(application, "BUILD", "GitHub build image chưa bật: cần Docker Hub token/registry để build và push image.", "Planned")
    save_application(application)
    return False, "GitHub build image đang ở trạng thái planned. Hãy dùng Docker image để deploy thật trong phase hiện tại."


def delete_application(application_id: str) -> bool:
    """Xóa application và workload có label của app, không xóa namespace project."""
    applications = load_applications()
    application = next((a for a in applications if a["id"] == application_id), None)
    if not application:
        return False

    # Namespace được dùng chung ở A.5.3. Chỉ xóa workload mang label/tên của
    # application; tuyệt đối không xóa namespace vì sẽ ảnh hưởng app cùng project.
    try:
        from app.modules.deployments.kubectl import delete_application_workloads

        delete_application_workloads(application)
    except Exception:
        pass  # Cluster có thể không chạy

    # Xóa khỏi applications.json
    applications = [a for a in applications if a["id"] != application_id]
    save_applications(applications)

    try:
        from app.modules.networking.service import release_application_routes

        release_application_routes(application_id)
    except Exception:
        from app.db import db

        db.session.rollback()

    # Xóa build artifacts nếu có
    builds_dir = DATA_DIR / "builds"
    if builds_dir.exists():
        import shutil
        for build_dir in builds_dir.iterdir():
            if build_dir.name.startswith(f"{application_id}-"):
                shutil.rmtree(build_dir, ignore_errors=True)
    return True


def summarize_runtime(application: dict[str, Any]) -> dict[str, Any]:
    services = application.get("services", [])
    total_replicas = sum(int(service.get("replicas", 0)) for service in services)
    return {
        "services": len(services),
        "replicas": total_replicas,
        "cpu_limit": ", ".join(service.get("cpu_limit", "-") for service in services),
        "memory_limit": ", ".join(service.get("memory_limit", "-") for service in services),
    }
