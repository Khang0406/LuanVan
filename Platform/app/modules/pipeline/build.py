"""GitHub source build pipeline: clone → docker build → push to registry.

Uses Docker Hub credentials from environment variables or application-level
registry configuration. Falls back gracefully when credentials are missing.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import BASE_DIR
from app.json_store import mask_secrets
from app.log_format import clean_log, summarize_build_failure
from app.registry_credentials import resolve_registry_credential

BUILD_DIR = BASE_DIR / "app" / "data" / "builds"
DEFAULT_REGISTRY = "docker.io"
DEFAULT_NODE_MAJOR = 20


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ensure_build_dir() -> Path:
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    return BUILD_DIR


def _run_command(
    args: list[str],
    cwd: Path | None = None,
    timeout: int = 300,
    *,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> tuple[bool, str]:
    """Run a shell command and return (success, output)."""
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            cwd=str(cwd) if cwd else None,
            input=stdin,
            env=env,
        )
        output = mask_secrets((result.stdout + result.stderr).strip())
        return result.returncode == 0, output
    except subprocess.TimeoutExpired:
        return False, f"Command timed out after {timeout}s: {' '.join(args)}"
    except FileNotFoundError:
        return False, f"Command not found: {args[0]}"


def _get_registry_config(application: dict[str, Any]) -> dict[str, str]:
    """Extract registry configuration from application or environment variables.

    Priority:
    1. Shared Platform credential (default for every application)
    2. Explicit application override (only when inherit_platform=false)
    3. Environment variables
    4. Docker Hub anonymous (no push)
    """
    registry = application.get("registry") or {}
    stored, credential_source = resolve_registry_credential(application)
    config = {
        "registry": stored.get("registry") or registry.get("url") or os.getenv("DOCKER_REGISTRY", DEFAULT_REGISTRY),
        "username": stored.get("username") or registry.get("username") or os.getenv("DOCKER_USERNAME", ""),
        "password": stored.get("credential") or os.getenv("DOCKER_PASSWORD", ""),
        "token": os.getenv("DOCKER_TOKEN", ""),
        "credential_source": credential_source,
    }

    # If no explicit registry config, try to parse from docker_image if already prefixed
    docker_image = application.get("docker_image", "")
    if config["registry"] == DEFAULT_REGISTRY:
        # Check if docker_image has a registry prefix (e.g., docker.io/username/image)
        if docker_image and "/" in docker_image and "." in docker_image.split("/")[0]:
            parts = docker_image.split("/")
            config["registry"] = parts[0]

    return config


def _has_valid_registry_credentials(registry_config: dict[str, str]) -> bool:
    """Check if registry credentials appear to be valid (not placeholder/description text).

    Returns True only if there is a username AND a password/token that looks like
    a real credential (not a long Vietnamese description or placeholder text).
    """
    username = registry_config.get("username", "").strip()
    password = registry_config.get("password", "").strip()
    token = registry_config.get("token", "").strip()

    if not username:
        return False

    credential = password or token
    if not credential or credential == "***":
        return False

    # Password looks like a description (long Vietnamese text with spaces) → not real
    if len(credential) > 40 and " " in credential:
        return False

    # Password is too short to be a real token/password (< 4 chars)
    if len(credential) < 4:
        return False

    return True


def _image_tag(
    application: dict[str, Any],
    service_name: str,
    registry_config: dict[str, str],
    commit_sha: str,
) -> str:
    """Generate full image tag for the built image.

    Format: {registry}/{username}/{app_name}-{service_name}:{commit-sha}
    """
    registry = (registry_config["registry"] or DEFAULT_REGISTRY).removeprefix("https://").removeprefix("http://").rstrip("/")
    owner = (registry_config.get("username") or application.get("owner", "developer")).lower()
    app_name = application["id"]
    immutable_tag = commit_sha.lower()
    if not re.fullmatch(r"[0-9a-f]{7,64}", immutable_tag):
        raise ValueError("Commit SHA must contain 7-64 hexadecimal characters.")

    # Remove docker.io/ prefix for consistency with Docker Hub conventions
    if not registry or registry == DEFAULT_REGISTRY:
        # Docker Hub: use username/app-name format
        return f"{owner}/{app_name}-{service_name}:{immutable_tag}"
    else:
        return f"{registry}/{owner}/{app_name}-{service_name}:{immutable_tag}"


GITHUB_URL = re.compile(
    r"^(?:https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?|"
    r"git@github\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?)$"
)
GIT_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")


def validate_repository_url(value: str) -> str:
    url = value.strip()
    if not GITHUB_URL.fullmatch(url) or any(part in url for part in ("..", " ", "\n", "\r")):
        raise ValueError("GitHub repository URL không hợp lệ.")
    return url


def validate_git_ref(value: str, field: str = "Git ref") -> str:
    ref = value.strip()
    if not ref or not GIT_REF.fullmatch(ref) or ref.startswith(("-", ".")) or ".." in ref:
        raise ValueError(f"{field} không hợp lệ.")
    return ref


def validate_repository_path(value: str, field: str) -> str:
    raw = (value or ".").strip()
    candidate = Path(raw)
    if candidate.is_absolute() or ".." in candidate.parts or "\x00" in raw:
        raise ValueError(f"{field} phải là đường dẫn tương đối bên trong repository.")
    normalized = candidate.as_posix()
    return normalized or "."


def clone_repository(
    github_url: str,
    work_dir: Path,
    branch: str = "main",
    requested_ref: str = "",
) -> tuple[bool, str, str]:
    """Clone GitHub repository to work_dir.

    Returns (success, message).
    """
    try:
        github_url = validate_repository_url(github_url)
        branch = validate_git_ref(branch, "Branch")
        if requested_ref:
            validate_git_ref(requested_ref, "Commit/ref")
    except ValueError as exc:
        return False, str(exc), ""
    work_dir.mkdir(parents=True, exist_ok=True)

    # Remove existing contents if any
    for item in work_dir.iterdir():
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)

    # Clone the repository
    success, output = _run_command(
        ["git", "clone", "--depth", "1", "--branch", branch, "--single-branch", github_url, "."],
        cwd=work_dir,
        timeout=180,
    )

    if not success:
        return False, output, ""
    if requested_ref:
        success, checkout_output = _run_command(
            ["git", "fetch", "--depth", "1", "origin", requested_ref], cwd=work_dir, timeout=180
        )
        if success:
            success, checkout_output = _run_command(
                ["git", "checkout", "--detach", "FETCH_HEAD"], cwd=work_dir, timeout=60
            )
        output = f"{output}\n{checkout_output}".strip()
        if not success:
            return False, output, ""
    sha_ok, commit_sha = _run_command(["git", "rev-parse", "HEAD"], cwd=work_dir, timeout=30)
    if not sha_ok or not re.fullmatch(r"[0-9a-fA-F]{40}", commit_sha.strip()):
        return False, f"Không lấy được commit SHA: {commit_sha}", ""
    return True, output, commit_sha.strip().lower()


def find_dockerfile(work_dir: Path) -> Path | None:
    """Find Dockerfile in work_dir.

    Checks in order:
    1. {work_dir}/Dockerfile
    2. {work_dir}/docker/Dockerfile
    3. {work_dir}/.docker/Dockerfile
    """
    candidates = [
        work_dir / "Dockerfile",
        work_dir / "docker" / "Dockerfile",
        work_dir / ".docker" / "Dockerfile",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _read_package_json(work_dir: Path) -> dict[str, Any]:
    """Read bounded package metadata without crashing repository analysis."""
    path = work_dir / "package.json"
    try:
        if not path.is_file() or path.stat().st_size > 2_000_000:
            return {}
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}


def _is_static_astro_project(work_dir: Path) -> bool:
    """Use a static web server for Astro builds with the default dist output."""
    package = _read_package_json(work_dir)
    dependencies = {
        **(package.get("dependencies") if isinstance(package.get("dependencies"), dict) else {}),
        **(package.get("devDependencies") if isinstance(package.get("devDependencies"), dict) else {}),
    }
    if "astro" not in dependencies:
        return False
    for name in ("astro.config.mjs", "astro.config.js", "astro.config.ts"):
        config = work_dir / name
        if not config.is_file():
            continue
        try:
            if config.stat().st_size > 512_000:
                return False
            content = config.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        if re.search(r"\boutput\s*:\s*['\"](?:server|hybrid)['\"]", content):
            return False
        if re.search(r"\boutDir\s*:", content):
            return False
    return True


def _version_tuple(value: str) -> tuple[int, int, int] | None:
    """Extract the first semantic-looking Node version from a version/range."""
    match = re.search(r"(?<!\d)(\d{1,3})(?:\.(\d{1,3}))?(?:\.(\d{1,3}))?", value)
    if not match:
        return None
    return tuple(int(part or 0) for part in match.groups())


def detect_node_runtime(work_dir: Path) -> dict[str, Any]:
    """Resolve a Node image from version files, package engines and Next.js."""
    package = _read_package_json(work_dir)
    explicit = ""
    source = "platform default"
    for filename in (".nvmrc", ".node-version"):
        path = work_dir / filename
        try:
            if path.is_file() and path.stat().st_size <= 1_024:
                explicit = path.read_text(encoding="utf-8").strip()
                source = filename
                break
        except (OSError, UnicodeError):
            continue
    if not explicit:
        engines = package.get("engines", {})
        if isinstance(engines, dict) and isinstance(engines.get("node"), str):
            explicit = engines["node"].strip()
            source = "package.json#engines.node"

    requested = _version_tuple(explicit) if explicit else None
    pinned_runtime = source in {".nvmrc", ".node-version"} or (
        source == "package.json#engines.node"
        and not any(operator in explicit for operator in (">", "<", "||"))
    )
    minimum = requested or (DEFAULT_NODE_MAJOR, 0, 0)

    dependencies: dict[str, Any] = {}
    for key in ("dependencies", "devDependencies"):
        values = package.get(key, {})
        if isinstance(values, dict):
            dependencies.update(values)
    next_requirement = str(dependencies.get("next", "")).strip()
    if next_requirement:
        next_version = _version_tuple(next_requirement)
        if next_requirement.lower() in {"latest", "next", "*"} or (
            next_version and next_version[0] >= 16
        ):
            next_minimum = (20, 9, 0)
        else:
            next_minimum = (18, 18, 0)
        pinned_below_minimum = bool(
            requested
            and pinned_runtime
            and (
                requested[0] < next_minimum[0]
                or (
                    requested[0] == next_minimum[0]
                    and "." in explicit
                    and requested < next_minimum
                )
            )
        )
        if pinned_below_minimum:
            raise ValueError(
                "RUNTIME_VERSION_INCOMPATIBLE: "
                f"{source} yêu cầu Node {explicit}, nhưng Next.js "
                f"{next_requirement} cần Node >="
                f"{'.'.join(str(part) for part in next_minimum)}."
            )
        minimum = max(minimum, next_minimum)
        if not explicit:
            source = f"Next.js {next_requirement}"

    major = max(requested[0] if requested else DEFAULT_NODE_MAJOR, minimum[0])
    return {
        "major": major,
        "image": f"node:{major}-alpine",
        "requested": explicit,
        "source": source,
        "minimum": minimum,
        "next": next_requirement,
    }


def validate_node_dockerfile(work_dir: Path, dockerfile: Path) -> dict[str, Any] | None:
    """Fail before Docker build when a Node base image is below requirements."""
    if not (work_dir / "package.json").is_file():
        return None
    runtime = detect_node_runtime(work_dir)
    try:
        if dockerfile.stat().st_size > 1_000_000:
            return runtime
        content = dockerfile.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return runtime
    majors = [
        int(value)
        for value in re.findall(r"(?im)^\s*FROM\s+node:(\d+)(?:[.\-]|\s|$)", content)
    ]
    minimum = runtime["minimum"]
    if majors and min(majors) < minimum[0]:
        raise ValueError(
            "RUNTIME_VERSION_INCOMPATIBLE: "
            f"Dockerfile dùng Node {min(majors)}, nhưng source yêu cầu Node >="
            f"{'.'.join(str(part) for part in minimum)}. "
            f"Hãy đổi base image thành {runtime['image']} hoặc mới hơn."
        )
    return runtime


def _suggestion_slug(value: str, fallback: str = "service") -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", value.lower()).strip("-")
    return slug or fallback


def _profile_for_directory(directory: Path) -> str:
    if (directory / "composer.json").is_file() or any(
        path.is_file()
        and not any(part in {"vendor", "node_modules", ".git"} for part in path.relative_to(directory).parts)
        for path in directory.rglob("*.php")
    ):
        return "php"
    if (directory / "package.json").is_file():
        return "node"
    if (directory / "requirements.txt").is_file() or (directory / "pyproject.toml").is_file():
        return "python"
    if any((directory / name).is_file() for name in ("pom.xml", "build.gradle", "build.gradle.kts")):
        return "java"
    if (directory / "go.mod").is_file():
        return "go"
    if (directory / "index.html").is_file():
        return "static"
    return "custom"


def _dockerfile_port(path: Path, fallback: int) -> int:
    try:
        if path.stat().st_size > 512_000:
            return fallback
        content = path.read_text(encoding="utf-8", errors="ignore")
        matches = re.findall(r"(?im)^\s*EXPOSE\s+(\d{1,5})", content)
        if matches and 1 <= int(matches[-1]) <= 65535:
            return int(matches[-1])
    except OSError:
        pass
    return fallback


def _workload_type(name: str) -> str:
    lowered = name.lower()
    parts = {part for part in re.split(r"[-_.]+", lowered) if part}
    if parts.intersection({"db", "database", "mysql", "mariadb", "postgres", "postgresql", "redis", "cache"}):
        return "internal"
    return "worker" if any(token in lowered for token in ("worker", "consumer", "queue")) else "web"


def _suggested_port(value: Any, fallback: int = 80) -> int:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return fallback
    return port if 1 <= port <= 65535 else fallback


def analyze_repository(work_dir: Path) -> dict[str, Any]:
    """Return reviewable deployment suggestions without executing project code."""
    import yaml

    root = work_dir.resolve()
    dockerfiles = sorted(
        str(path.relative_to(root))
        for path in root.rglob("Dockerfile*")
        if path.is_file()
        and not any(part in {"node_modules", "vendor", ".git"} for part in path.relative_to(root).parts)
    )
    sql_files = sorted(
        str(path.relative_to(root))
        for path in root.rglob("*.sql")
        if path.is_file()
        and not any(part in {"node_modules", "vendor", ".git"} for part in path.relative_to(root).parts)
    )

    indicators = {
        "php": (root / "composer.json").exists() or any(root.rglob("*.php")),
        "node": (root / "package.json").exists(),
        "python": (root / "requirements.txt").exists() or (root / "pyproject.toml").exists(),
        "java": (root / "pom.xml").exists() or (root / "build.gradle").exists(),
        "go": (root / "go.mod").exists(),
        "static": (root / "index.html").exists(),
    }
    profile = "dockerfile" if dockerfiles else next(
        (name for name in ("php", "node", "python", "java", "go", "static") if indicators[name]),
        "custom",
    )
    default_ports = {
        "php": 80,
        "node": 3000,
        "python": 8000,
        "java": 8080,
        "go": 8080,
        "static": 80,
        "dockerfile": 80,
        "custom": 80,
    }

    services: list[dict[str, Any]] = []
    databases: list[dict[str, Any]] = []
    warnings: list[str] = []
    analysis_source = "heuristic"

    # An explicit platform descriptor is authoritative, but is still returned
    # as a reviewable suggestion rather than deployed immediately.
    descriptor_path = next(
        (path for path in (root / "platform.yaml", root / "platform.yml") if path.is_file()),
        None,
    )
    if descriptor_path and descriptor_path.stat().st_size <= 1_048_576:
        descriptor = yaml.safe_load(descriptor_path.read_text(encoding="utf-8")) or {}
        if isinstance(descriptor, dict):
            descriptor_services = descriptor.get("services", [])
            if not isinstance(descriptor_services, list):
                descriptor_services = []
            for item in descriptor_services[:50]:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                build = item.get("build") if isinstance(item.get("build"), dict) else {}
                workload = str(item.get("type", "web")).lower()
                workload = workload if workload in {"web", "worker", "internal"} else "web"
                context = str(build.get("context", "."))
                dockerfile = str(build.get("dockerfile", "Dockerfile"))
                dependencies = item.get("dependsOn", [])
                if not isinstance(dependencies, list):
                    dependencies = []
                services.append({
                    "name": _suggestion_slug(str(item["name"])),
                    "workload_type": workload,
                    "build_context": context,
                    "dockerfile_path": dockerfile,
                    "image": str(item.get("image", "")),
                    "build_required": bool(build) or not bool(item.get("image")),
                    "runtime_profile": str(item.get("profile", "dockerfile" if build else "auto")),
                    "port": _suggested_port(item.get("port"), 80),
                    "public": bool(item.get("public", workload == "web")) if workload == "web" else False,
                    "path": str(item.get("path", "/")),
                    "probe": str(item.get("probe", "tcp" if workload != "worker" else "off")),
                    "dependencies": [str(value) for value in dependencies],
                })
            descriptor_databases = descriptor.get("databases", [])
            if not isinstance(descriptor_databases, list):
                descriptor_databases = []
            for item in descriptor_databases[:20]:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                engine = str(item.get("engine", "mysql")).lower()
                if engine not in {"mysql", "postgresql"}:
                    continue
                databases.append({
                    "name": _suggestion_slug(str(item["name"]), engine),
                    "engine": engine,
                    "database": str(item.get("database", "")),
                    "username": str(item.get("username", "app")),
                    "storage": str(item.get("storage", "1Gi")),
                    "init_sql_path": str(item.get("initSql", "")),
                })
            if services:
                analysis_source = descriptor_path.name

    # Compose is the second strongest source. Database containers become
    # backing-service suggestions and are excluded from application services.
    compose_path = next(
        (path for path in (root / "docker-compose.yml", root / "docker-compose.yaml", root / "compose.yml", root / "compose.yaml") if path.is_file()),
        None,
    )
    if not services and compose_path and compose_path.stat().st_size <= 1_048_576:
        compose = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
        compose_services = compose.get("services", {}) if isinstance(compose, dict) else {}
        if isinstance(compose_services, dict):
            for name, item in list(compose_services.items())[:50]:
                if not isinstance(item, dict):
                    continue
                image = str(item.get("image", ""))
                image_lower = image.lower()
                engine = "postgresql" if "postgres" in image_lower else (
                    "mysql" if any(value in image_lower for value in ("mysql", "mariadb")) else ""
                )
                if engine:
                    databases.append({
                        "name": _suggestion_slug(str(name), engine),
                        "engine": engine,
                        "database": "",
                        "username": "app",
                        "storage": "1Gi",
                        "init_sql_path": sql_files[0] if sql_files else "",
                    })
                    continue
                if "redis" in image_lower:
                    services.append({
                        "name": _suggestion_slug(str(name), "redis"),
                        "workload_type": "internal",
                        "build_context": ".",
                        "dockerfile_path": "Dockerfile",
                        "image": image or "redis:7-alpine",
                        "build_required": False,
                        "runtime_profile": "auto",
                        "port": 6379,
                        "public": False,
                        "path": "/",
                        "probe": "tcp",
                        "dependencies": [],
                    })
                    continue
                if any(value in image_lower for value in ("mongo", "rabbitmq", "kafka")):
                    warnings.append(
                        f"Compose service '{name}' dùng backing service chưa được hỗ trợ: {image or name}."
                    )
                    continue
                if image and not item.get("build"):
                    warnings.append(
                        f"Compose service '{name}' chỉ có image {image} và không có build context; "
                        "luồng GitHub-only không tự nhận service ứng dụng này."
                    )
                    continue
                build = item.get("build", ".")
                if isinstance(build, dict):
                    context = str(build.get("context", "."))
                    dockerfile = str(build.get("dockerfile", "Dockerfile"))
                else:
                    context, dockerfile = str(build), "Dockerfile"
                ports = item.get("ports", [])
                port = 80
                if ports:
                    match = re.search(r"(\d{1,5})(?:/\w+)?$", str(ports[0]))
                    if match:
                        port = _suggested_port(match.group(1), 80)
                workload = _workload_type(str(name))
                depends_on = item.get("depends_on", [])
                if isinstance(depends_on, dict):
                    depends_on = list(depends_on)
                elif not isinstance(depends_on, list):
                    depends_on = []
                services.append({
                    "name": _suggestion_slug(str(name)),
                    "workload_type": workload,
                    "build_context": context,
                    "dockerfile_path": dockerfile,
                    "image": image,
                    "build_required": True,
                    "runtime_profile": "dockerfile" if item.get("build") else "auto",
                    "port": port,
                    "public": workload == "web" and bool(ports),
                    "path": "/",
                    "probe": "tcp" if workload == "web" else "off",
                    "dependencies": [str(value) for value in depends_on],
                })
            if services:
                analysis_source = compose_path.name

    if not services and dockerfiles:
        multiple = len(dockerfiles) > 1
        for index, relative in enumerate(dockerfiles[:50]):
            dockerfile = root / relative
            context_path = dockerfile.parent
            context = str(context_path.relative_to(root)) or "."
            name_source = context_path.name if context != "." else ("web" if not multiple else f"service-{index + 1}")
            service_profile = _profile_for_directory(context_path)
            workload = _workload_type(name_source)
            services.append({
                "name": _suggestion_slug(name_source),
                "workload_type": workload,
                "build_context": context,
                "dockerfile_path": relative,
                "image": "",
                "build_required": True,
                "runtime_profile": "dockerfile",
                "port": _dockerfile_port(dockerfile, default_ports.get(service_profile, 80)),
                "public": workload == "web" and index == 0,
                "path": "/",
                "probe": "tcp" if workload == "web" else "off",
                "dependencies": [],
            })

    if not services:
        marker_names = {
            "package.json", "requirements.txt", "pyproject.toml", "composer.json",
            "pom.xml", "build.gradle", "build.gradle.kts", "go.mod", "index.html",
        }
        directories = sorted({path.parent for path in root.rglob("*") if path.name in marker_names})
        directories = [path for path in directories if not any(part in {"node_modules", "vendor", ".git"} for part in path.relative_to(root).parts)]
        for index, directory in enumerate(directories[:50] or [root]):
            context = str(directory.relative_to(root)) or "."
            service_profile = _profile_for_directory(directory)
            name_source = directory.name if context != "." else "web"
            workload = _workload_type(name_source)
            services.append({
                "name": _suggestion_slug(name_source),
                "workload_type": workload,
                "build_context": context,
                "dockerfile_path": "Dockerfile",
                "image": "",
                "build_required": True,
                "runtime_profile": service_profile,
                "port": default_ports.get(service_profile, 80),
                "public": workload == "web" and index == 0,
                "path": "/",
                "probe": "tcp" if workload == "web" else "off",
                "dependencies": [],
            })

    database = ""
    searchable_files = [root / ".env.example", root / ".env", root / "docker-compose.yml", root / "compose.yml"]
    hints = ""
    for candidate in searchable_files:
        if candidate.is_file() and candidate.stat().st_size <= 512_000:
            hints += candidate.read_text(encoding="utf-8", errors="ignore").lower()
    if "postgres" in hints or "pgsql" in hints:
        database = "postgresql"
    elif "mysql" in hints or "mariadb" in hints or sql_files:
        database = "mysql"
    if not databases and database:
        databases.append({
            "name": database,
            "engine": database,
            "database": "",
            "username": "app",
            "storage": "1Gi",
            "init_sql_path": sql_files[0] if sql_files else "",
        })
    if databases:
        database = databases[0]["engine"]

    database_names = {item["name"] for item in databases}
    for service in services:
        service["database_binding"] = bool(
            database_names.intersection(
                _suggestion_slug(str(value))
                for value in service.get("dependencies", [])
            )
        )
    if databases and services and not any(item["database_binding"] for item in services):
        preferred = next(
            (
                item for item in services
                if any(token in item["name"] for token in ("api", "backend", "server", "service"))
                and item.get("workload_type") == "web"
            ),
            services[0],
        )
        preferred["database_binding"] = True

    seen_service_names: dict[str, int] = {}
    for service in services:
        base_name = service["name"]
        seen_service_names[base_name] = seen_service_names.get(base_name, 0) + 1
        if seen_service_names[base_name] > 1:
            service["name"] = f"{base_name}-{seen_service_names[base_name]}"

    return {
        "profile": profile,
        "port": default_ports[profile],
        "dockerfiles": dockerfiles[:20],
        "sql_files": sql_files[:20],
        "database": database,
        "detected": [name for name, present in indicators.items() if present],
        "has_dockerfile": bool(dockerfiles),
        "services": services,
        "databases": databases,
        "analysis_source": analysis_source,
        "warnings": warnings,
    }


def generate_default_dockerfile(work_dir: Path, service: dict[str, Any]) -> Path:
    """Generate a default Dockerfile for common project types.

    Detects language based on files present and creates appropriate Dockerfile.
    """
    dockerfile_path = work_dir / "Dockerfile"

    # Check for common project indicators
    has_package_json = (work_dir / "package.json").exists()
    has_requirements = (work_dir / "requirements.txt").exists()
    has_pyproject = (work_dir / "pyproject.toml").exists()
    has_go_mod = (work_dir / "go.mod").exists()
    has_pom = (work_dir / "pom.xml").exists()
    has_gradle = (work_dir / "build.gradle").exists() or (work_dir / "build.gradle.kts").exists()
    has_index_html = (work_dir / "index.html").exists()
    has_composer = (work_dir / "composer.json").exists()
    has_php_files = list(work_dir.rglob("*.php"))

    profile = service.get("runtime_profile", "auto")
    if profile in {"dockerfile", "custom"}:
        raise ValueError(
            "Profile Dockerfile/Custom yêu cầu Dockerfile hợp lệ trong build context."
        )

    if (profile == "php" and has_composer) or (profile == "auto" and has_composer):
        # PHP with Composer
        content = """FROM php:8.2-apache
WORKDIR /var/www/html
RUN apt-get update && apt-get install -y \\
    libzip-dev zip unzip git \\
    && docker-php-ext-install pdo pdo_mysql zip \\
    && a2enmod rewrite
COPY --from=composer:2 /usr/bin/composer /usr/bin/composer
COPY composer.json composer.lock ./
RUN composer install --no-dev --optimize-autoloader
COPY . .
RUN chown -R www-data:www-data /var/www/html
EXPOSE 80
"""
    elif profile == "php" or (profile == "auto" and has_php_files):
        # Plain PHP (no composer) - static/API PHP app
        # Some student/legacy repositories keep the public entrypoint under
        # frontend/ while Apache serves the repository root. Without a root
        # index Apache returns 403 (directory listing is disabled). Generate a
        # small redirect only in the isolated build checkout; never modify the
        # user's Git repository.
        if not (work_dir / "index.php").is_file() and not (work_dir / "index.html").is_file():
            nested_entrypoint = next(
                (
                    candidate for candidate in (
                        work_dir / "frontend" / "index.php",
                        work_dir / "web" / "index.php",
                    )
                    if candidate.is_file()
                ),
                None,
            )
            if nested_entrypoint is not None:
                relative_entrypoint = nested_entrypoint.relative_to(work_dir).as_posix()
                (work_dir / "index.php").write_text(
                    "<?php\n"
                    f"header('Location: /{relative_entrypoint}');\n"
                    "exit;\n",
                    encoding="utf-8",
                )
        content = """FROM php:8.2-apache
WORKDIR /var/www/html
RUN apt-get update && apt-get install -y \\
    libzip-dev zip \\
    && docker-php-ext-install pdo pdo_mysql zip mysqli \\
    && a2enmod rewrite
COPY . .
RUN chown -R www-data:www-data /var/www/html
EXPOSE 80
"""
    elif profile == "node" or (profile == "auto" and has_package_json):
        # Node.js / Next.js / React
        runtime = detect_node_runtime(work_dir)
        node_image = runtime["image"]
        port = _suggested_port(service.get("container_port"), 3000)
        if _is_static_astro_project(work_dir):
            # Astro's default start script may run a dev server on localhost:4321.
            # Serve the production build on the configured service/probe port.
            content = f"""FROM {node_image} AS builder
WORKDIR /app
COPY package*.json ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi
COPY . .
RUN npm run build

FROM nginx:1.27-alpine AS runner
RUN printf 'server {{ listen {port}; server_name _; root /usr/share/nginx/html; index index.html; location / {{ try_files $uri $uri/ =404; }} }}\\n' > /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist/ /usr/share/nginx/html/
EXPOSE {port}
"""
        else:
            content = f"""FROM {node_image} AS dependencies
WORKDIR /app
COPY package*.json ./
RUN if [ -f package-lock.json ]; then npm ci; else npm install; fi

FROM dependencies AS builder
COPY . .
RUN npm run build --if-present
RUN npm prune --omit=dev

FROM {node_image} AS runner
WORKDIR /app
ENV NODE_ENV=production
COPY --from=builder /app /app
EXPOSE {port}
CMD ["npm", "start"]
"""
    elif profile == "python" or (profile == "auto" and (has_requirements or has_pyproject)):
        # Python
        if has_requirements:
            install_cmd = "pip install --no-cache-dir -r requirements.txt"
        else:
            install_cmd = "pip install --no-cache-dir ."
        content = f"""FROM python:3.11-slim
WORKDIR /app
COPY . .
RUN {install_cmd}
EXPOSE 8000
CMD ["python", "app.py"]
"""
    elif profile == "go" or (profile == "auto" and has_go_mod):
        content = """FROM golang:1.21-alpine AS builder
WORKDIR /app
COPY go.mod go.sum ./
RUN go mod download
COPY . .
RUN go build -o app .

FROM alpine:3.18
WORKDIR /app
COPY --from=builder /app/app .
EXPOSE 8080
CMD ["./app"]
"""
    elif profile == "java" or (profile == "auto" and (has_pom or has_gradle)):
        if has_gradle:
            content = """FROM gradle:8-jdk17 AS builder
WORKDIR /app
COPY . .
RUN gradle build -x test --no-daemon

FROM eclipse-temurin:17-jre-alpine
WORKDIR /app
COPY --from=builder /app/build/libs/*.jar app.jar
EXPOSE 8080
CMD ["java", "-jar", "app.jar"]
"""
        else:
            content = """FROM maven:3.8-openjdk-17 AS builder
WORKDIR /app
COPY pom.xml .
RUN mvn dependency:go-offline
COPY src ./src
RUN mvn package -DskipTests

FROM openjdk:17-slim
WORKDIR /app
COPY --from=builder /app/target/*.jar app.jar
EXPOSE 8080
CMD ["java", "-jar", "app.jar"]
"""
    else:
        # Generic: serve static files or simple web app
        port = service.get("container_port", 80)
        content = f"""FROM nginx:stable-alpine
COPY . /usr/share/nginx/html
EXPOSE {port}
"""

    dockerfile_path.write_text(content, encoding="utf-8")
    return dockerfile_path


def _docker_available() -> bool:
    """Check if Docker daemon is reachable."""
    import subprocess
    for bin_name in ["docker", "docker.exe"]:
        try:
            result = subprocess.run(
                [bin_name, "version", "--format", "{{.Server.Version}}"],
                capture_output=True, text=True, timeout=10,
            )
            if result.returncode == 0 and result.stdout.strip():
                return True
        except (FileNotFoundError, subprocess.TimeoutExpired):
            continue
    return False


def scan_source_code(work_dir: Path) -> list[dict]:
    """Scan source code for common deployment anti-patterns.

    Returns a list of issues, each with keys:
      file, line, pattern, message, suggestion
    """
    import re

    issues: list[dict] = []

    # Patterns that cause failures when deployed to Kubernetes
    SCAN_RULES = [
        {
            "id": "localhost_url",
            "regex": re.compile(
                r'(https?://(localhost|127\.0\.0\.1)(:\d+)?(/[^\s\'"`)]*)?)',
                re.IGNORECASE,
            ),
            "extensions": {".js", ".html", ".php", ".ts", ".jsx", ".tsx"},
            "message": "URL hardcoded trỏ vào localhost — sẽ lỗi khi deploy lên Kubernetes",
            "suggestion": "Dùng relative path (vd: '../backend/api.php') hoặc biến môi trường thay vì URL tuyệt đối localhost",
        },
        {
            "id": "empty_db_password",
            "regex": re.compile(
                r'''\$password\s*=\s*['"]{2}''',
                re.IGNORECASE,
            ),
            "extensions": {".php"},
            "message": "Mật khẩu MySQL để trống ('') — kết nối sẽ thất bại nếu MySQL trên Kubernetes yêu cầu password",
            "suggestion": "Dùng getenv('DB_PASSWORD') ?: '' để đọc password từ biến môi trường được inject khi deploy",
        },
        {
            "id": "db_localhost",
            "regex": re.compile(
                r'''\$host\s*=\s*['"]localhost['"]''',
                re.IGNORECASE,
            ),
            "extensions": {".php"},
            "message": "Host MySQL hardcoded là 'localhost' — trong Kubernetes MySQL chạy pod riêng, không thể dùng localhost",
            "suggestion": "Dùng getenv('DB_HOST') ?: 'localhost' để nhận host từ biến môi trường (platform tự inject)",
        },
    ]

    scan_extensions = {ext for rule in SCAN_RULES for ext in rule["extensions"]}

    # ── Extra check: SQL tables referenced in PHP but no schema/init SQL file ──
    sql_files = list(work_dir.rglob("*.sql"))
    has_sql_init = any(
        f for f in sql_files
        if not any(
            p.startswith(".") or p in {"node_modules", "vendor"}
            for p in f.relative_to(work_dir).parts
        )
    )
    if not has_sql_init:
        import re as _re
        table_pattern = _re.compile(
            r"(?:FROM|INTO|UPDATE|TABLE)\s+`?([A-Za-z_][A-Za-z0-9_]+)`?",
            _re.IGNORECASE,
        )
        tables_found: dict[str, dict] = {}  # table_name -> {file, line, snippet}
        for php_file in work_dir.rglob("*.php"):
            rel_parts = php_file.relative_to(work_dir).parts
            if any(p.startswith(".") or p in {"node_modules", "vendor"} for p in rel_parts):
                continue
            try:
                text = php_file.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                for m in table_pattern.finditer(line):
                    tname = m.group(1)
                    if tname.upper() in {"SELECT", "WHERE", "SET", "FROM", "TABLE", "JOIN"}:
                        continue
                    if tname not in tables_found:
                        tables_found[tname] = {
                            "file": str(php_file.relative_to(work_dir)),
                            "line": lineno,
                            "snippet": line.strip()[:120],
                        }
        if tables_found:
            for tname, loc in tables_found.items():
                issues.append({
                    "file": loc["file"],
                    "line": loc["line"],
                    "rule": "missing_sql_schema",
                    "message": (
                        f"Bảng MySQL '{tname}' được dùng trong code nhưng không có file schema SQL (.sql) nào trong repo — "
                        f"bảng sẽ không tồn tại khi deploy, dẫn đến lỗi 'Table doesn't exist'"
                    ),
                    "suggestion": (
                        "Thêm file init.sql (hoặc schema.sql) vào repo chứa lệnh CREATE TABLE cho tất cả các bảng. "
                        "Platform sẽ tự động mount và chạy file này khi khởi động MySQL container."
                    ),
                    "snippet": loc["snippet"],
                })

    for file_path in work_dir.rglob("*"):
        # Skip hidden dirs (.git, .env), node_modules, vendor
        rel_parts = file_path.relative_to(work_dir).parts
        if any(p.startswith(".") or p in {"node_modules", "vendor", "__pycache__"} for p in rel_parts):
            continue

        if not file_path.is_file():
            continue

        suffix = file_path.suffix.lower()
        if suffix not in scan_extensions:
            continue

        try:
            text = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        for rule in SCAN_RULES:
            if suffix not in rule["extensions"]:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                # Skip pure comment lines
                stripped = line.strip()
                if stripped.startswith("//") or stripped.startswith("#") or stripped.startswith("*"):
                    continue
                if rule["regex"].search(line):
                    issues.append({
                        "file": str(file_path.relative_to(work_dir)),
                        "line": lineno,
                        "rule": rule["id"],
                        "message": rule["message"],
                        "suggestion": rule["suggestion"],
                        "snippet": line.strip()[:120],
                    })

    return issues


def build_docker_image(
    work_dir: Path,
    image_tag: str,
    dockerfile: Path | None = None,
    build_context: Path | None = None,
    timeout: int = 600,
) -> tuple[bool, str]:
    """Build Docker image from work_dir.

    Args:
        work_dir: Directory containing source code and Dockerfile
        image_tag: Full image tag (e.g., username/app:tag)
        dockerfile: Path to Dockerfile (auto-detected if None)

    Returns (success, output).
    """
    if not _docker_available():
        return False, "Docker is not available — cannot build image"
    args = ["docker", "build"]

    context = build_context or work_dir
    generated_dockerfile = None
    temporary_context = None
    build_directory = context
    if dockerfile and dockerfile.is_file():
        generated = _maven_build_dockerfile(dockerfile, context, work_dir)
        if generated:
            generated_dockerfile, build_directory, temporary_context = generated

    selected_dockerfile = generated_dockerfile or dockerfile
    if selected_dockerfile and selected_dockerfile.exists():
        args.extend(["-f", str(selected_dockerfile)])

    args.extend(["-t", image_tag, str(build_directory)])

    try:
        success, output = _run_command(args, cwd=work_dir, timeout=timeout)
    finally:
        if generated_dockerfile:
            generated_dockerfile.unlink(missing_ok=True)
        if temporary_context:
            shutil.rmtree(temporary_context, ignore_errors=True)
    output = clean_log(output)
    if generated_dockerfile:
        output = "Maven: tự biên dịch JAR trong Docker trước khi tạo image.\n" + output
    return success, output


def _maven_local_dependencies(context: Path, repository_root: Path) -> list[Path]:
    """Return sibling Maven modules required by this service, in build order."""
    context = context.resolve()
    repository_root = repository_root.resolve()
    if context == repository_root or repository_root not in context.parents:
        return []

    def module_info(directory: Path):
        try:
            root = ET.parse(directory / "pom.xml").getroot()
        except (ET.ParseError, OSError):
            return None
        namespace = "{http://maven.apache.org/POM/4.0.0}" if root.tag.startswith("{") else ""
        parent = root.find(f"{namespace}parent")

        def value(element, name):
            return (element.findtext(f"{namespace}{name}") or "").strip() if element is not None else ""

        coordinates = (
            value(root, "groupId") or value(parent, "groupId"),
            value(root, "artifactId"),
            value(root, "version") or value(parent, "version"),
        )
        dependencies = {
            (value(dependency, "groupId"), value(dependency, "artifactId"), value(dependency, "version"))
            for dependency in root.findall(f"{namespace}dependencies/{namespace}dependency")
        }
        return coordinates, dependencies

    modules = {}
    for sibling in context.parent.iterdir():
        try:
            if not sibling.is_dir() or not (sibling / "pom.xml").is_file():
                continue
        except OSError:
            continue
        info = module_info(sibling)
        if info:
            modules[info[0]] = (sibling, info[1])

    target = module_info(context)
    if target is None:
        return []
    ordered = []
    visited = set()

    def visit(coordinates):
        if coordinates in visited:
            return
        visited.add(coordinates)
        for dependency in modules.get(coordinates, (None, ()))[1]:
            if dependency in modules:
                visit(dependency)
        module = modules.get(coordinates)
        if module and module[0] != context:
            ordered.append(module[0])

    for dependency in target[1]:
        if dependency in modules:
            visit(dependency)
    return ordered


def _maven_build_dockerfile(
    dockerfile: Path, context: Path, repository_root: Path
) -> tuple[Path, Path, Path | None] | None:
    """Build an uncommitted Maven JAR for Dockerfiles that copy target/*.jar.

    The generated Dockerfile lives outside the build context and is discarded
    after the build. The repository Dockerfile remains untouched.
    """
    if not (context / "pom.xml").is_file() or list((context / "target").glob("*.jar")):
        return None
    content = dockerfile.read_text(encoding="utf-8")
    copy_jar = re.compile(r"^\s*COPY\s+(target/[^\s]+\.jar)\s+([^\r\n]+)$", re.MULTILINE | re.IGNORECASE)
    if not copy_jar.search(content):
        return None

    local_dependencies = _maven_local_dependencies(context, repository_root)
    temporary_context = None
    build_context = context
    if local_dependencies:
        temporary_context = Path(tempfile.mkdtemp(prefix="platform-maven-context-"))
        try:
            for module in [*local_dependencies, context]:
                shutil.copytree(
                    module, temporary_context / module.name, symlinks=True,
                    ignore=shutil.ignore_patterns(".git", "node_modules", "target"),
                )
        except OSError:
            shutil.rmtree(temporary_context, ignore_errors=True)
            raise
        build_context = temporary_context
    module_prefix = f"{context.name}/" if local_dependencies else ""

    def use_built_jar(match: re.Match[str]) -> str:
        return f"COPY --from=platform-maven-build /platform-build/{module_prefix}{match.group(1)} {match.group(2)}"

    transformed = copy_jar.sub(use_built_jar, content)
    builder = (
        "FROM maven:3.9-eclipse-temurin-21 AS platform-maven-build\n"
        "WORKDIR /platform-build\n"
        "COPY . .\n"
    )
    for dependency in local_dependencies:
        builder += f"RUN mvn -B -f {dependency.name}/pom.xml -DskipTests install\n"
    builder += (
        f"RUN mvn -B -f {context.name}/pom.xml -DskipTests package\n\n"
        if local_dependencies else "RUN mvn -B -DskipTests package\n\n"
    )
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".Dockerfile", prefix="platform-maven-", encoding="utf-8", delete=False
    ) as generated:
        generated.write(builder + transformed)
        return Path(generated.name), build_context, temporary_context


def push_docker_image(
    image_tag: str,
    registry_config: dict[str, str],
) -> tuple[bool, str]:
    """Push Docker image to registry.

    Handles Docker Hub login if credentials provided.

    Returns (success, output).
    """
    if not _docker_available():
        return False, "Docker is not available — cannot push image"
    # Login to registry if credentials available
    username = registry_config.get("username", "")
    password = registry_config.get("password", "") or registry_config.get("token", "")
    registry = registry_config.get("registry", DEFAULT_REGISTRY)

    docker_config_dir = tempfile.mkdtemp(prefix="platform-docker-config-")
    docker_env = {**os.environ, "DOCKER_CONFIG": docker_config_dir}
    if username and password:
        login_success, login_output = _run_command(
            [
                "docker", "login", registry,
                "--username", username,
                "--password-stdin",
            ],
            timeout=60,
            stdin=password,
            env=docker_env,
        )
        if not login_success:
            shutil.rmtree(docker_config_dir, ignore_errors=True)
            return False, f"Docker login failed: {login_output}"

    # Push image
    success, output = _run_command(["docker", "push", image_tag], timeout=300, env=docker_env)

    shutil.rmtree(docker_config_dir, ignore_errors=True)

    return success, output


def test_docker_image(
    application: dict[str, Any],
    service: dict[str, Any],
    image_tag: str,
) -> tuple[bool, str]:
    """Start, inspect and optionally health-check an image; always remove it."""
    if not _docker_available():
        return False, "Docker is not available — container test cannot run"
    container_name = (
        f"test-{application['id']}-{service['name']}-{uuid.uuid4().hex[:10]}"
    )
    try:
        # Tests run on the isolated Build Worker, but still receive hard limits
        # so an untrusted image cannot exhaust the worker host.
        memory_limit = os.getenv("TEST_CONTAINER_MEMORY_LIMIT", "512m")
        cpu_limit = os.getenv("TEST_CONTAINER_CPU_LIMIT", "1.0")
        pids_limit = os.getenv("TEST_CONTAINER_PIDS_LIMIT", "256")
        started, start_output = _run_command(
            [
                "docker", "run",
                "--name", container_name,
                "--detach",
                "--memory", memory_limit,
                "--cpus", cpu_limit,
                "--pids-limit", pids_limit,
                "--security-opt", "no-new-privileges",
                image_tag,
            ],
            timeout=90,
        )
        if not started:
            return False, f"Container failed to start: {start_output}"
        time.sleep(float(application.get("test_startup_delay_seconds", 2)))
        inspected, inspect_output = _run_command(
            ["docker", "inspect", container_name, "--format", "{{.State.Status}}"],
            timeout=15,
        )
        if not inspected or inspect_output.strip().lower() != "running":
            logs_ok, logs_output = _run_command(
                ["docker", "logs", container_name], timeout=15
            )
            return False, (
                f"Container is not running (status={inspect_output}). "
                f"Logs: {logs_output if logs_ok else 'unavailable'}"
            )
        health_path = service.get("health_path", "")
        if health_path:
            port = int(service.get("container_port", 80))
            health_timeout = int(service.get("health_timeout_seconds", 15))
            probe_image = os.getenv(
                "CONTAINER_HEALTH_PROBE_IMAGE",
                "curlimages/curl:8.10.1",
            )
            health_ok, health_output = _run_command(
                [
                    "docker", "run", "--rm",
                    "--network", f"container:{container_name}",
                    probe_image,
                    "--fail", "--silent", "--show-error",
                    "--max-time", str(health_timeout),
                    f"http://127.0.0.1:{port}/{health_path.lstrip('/')}",
                ],
                # Allow the isolated Build Worker to pull the small probe image
                # on first use without weakening the HTTP request timeout.
                timeout=health_timeout + 60,
            )
            if not health_ok:
                return False, f"Health check {health_path} failed: {health_output}"
            return True, f"running; health {health_path} passed"
        return True, "running"
    finally:
        _run_command(["docker", "rm", "-f", container_name], timeout=20)


def build_from_github(
    application: dict[str, Any],
    pipeline_run: dict[str, Any],
) -> dict[str, Any]:
    """Full GitHub source build pipeline: clone → build → test → push.

    Updates pipeline_run stages in-place with real status and messages.

    Returns updated pipeline_run.
    """
    from app.modules.pipeline.engine import _update_stage, _save_pipeline_run
    from app.modules.applications.service import add_activity, save_application

    github_url = application.get("github_url", "")
    branch = application.get("default_branch", "main")
    requested_ref = pipeline_run.get("requested_ref") or application.get("requested_ref", "")
    registry_config = _get_registry_config(application)
    build_id = f"{application['id']}-{pipeline_run['id'][-8:]}"
    work_dir = _ensure_build_dir() / build_id

    # === CLONE ================================================================
    _update_stage(
        pipeline_run, "SOURCE", "Running",
        f"Cloning repository={github_url} branch={branch} ref={requested_ref or branch}...",
    )
    clone_success, clone_output, commit_sha = clone_repository(
        github_url, work_dir, branch, requested_ref
    )

    if not clone_success:
        _update_stage(pipeline_run, "SOURCE", "Failed", f"Git clone failed: {clone_output[:200]}")
        add_activity(application, "PIPELINE", f"Git clone thất bại: {clone_output[:200]}", "Failed")
        _save_pipeline_run(pipeline_run)
        return pipeline_run

    pipeline_run.update({
        "repository": github_url,
        "branch": branch,
        "commit_sha": commit_sha,
        "source_output": clone_output,
    })
    _update_stage(
        pipeline_run, "SOURCE", "Done",
        f"repository={github_url}\nbranch={branch}\ncommit={commit_sha}",
    )
    add_activity(
        application, "PIPELINE",
        f"SOURCE: repository={github_url}, branch={branch}, commit={commit_sha}", "Done",
    )

    # === SCAN =================================================================
    _update_stage(pipeline_run, "BUILD", "Running", "Đang quét mã nguồn để phát hiện lỗi phổ biến...")
    scan_issues = scan_source_code(work_dir)
    if scan_issues:
        # Group by rule to create a compact summary
        by_rule: dict[str, list[dict]] = {}
        for issue in scan_issues:
            by_rule.setdefault(issue["rule"], []).append(issue)

        warning_lines: list[str] = []
        for rule_id, rule_issues in by_rule.items():
            for iss in rule_issues:
                warning_lines.append(
                    f"WARNING [{iss['file']}:{iss['line']}] {iss['message']}\n"
                    f"   Code: {iss['snippet']}\n"
                    f"   → {iss['suggestion']}"
                )

        summary = f"Phát hiện {len(scan_issues)} vấn đề trong mã nguồn:\n" + "\n".join(warning_lines)
        add_activity(application, "PIPELINE", summary, "Warning")
        # Log each issue individually so developer sees them clearly in activity feed
        for iss in scan_issues:
            add_activity(
                application,
                "SCAN",
                f"[{iss['file']}:{iss['line']}] {iss['message']} | Code: {iss['snippet']} | Gợi ý: {iss['suggestion']}",
                "Warning",
            )
    else:
        add_activity(application, "PIPELINE", "SCAN: Không phát hiện vấn đề nào trong mã nguồn", "Done")

    # === BUILD ================================================================
    services = application.get("services", [])
    built_images: list[tuple[str, str]] = []  # [(service_name, image_tag)]
    prebuilt_images: list[tuple[str, str]] = []
    build_outputs: dict[str, str] = {}

    for service in services:
        service_name = service["name"]
        if service.get("build_required", True) is False:
            image = str(service.get("image", "")).strip()
            if not image:
                _update_stage(
                    pipeline_run,
                    "BUILD",
                    "Failed",
                    f"Service nội bộ {service_name} thiếu image nền.",
                )
                _save_pipeline_run(pipeline_run)
                return pipeline_run
            prebuilt_images.append((service_name, image))
            add_activity(
                application,
                "BUILD",
                f"Service nội bộ {service_name}: dùng image nền {image}, không build từ source.",
                "Done",
            )
            continue
        image_tag = _image_tag(application, service_name, registry_config, commit_sha)

        _update_stage(pipeline_run, "BUILD", "Running", f"Building {service_name} → {image_tag}...")

        try:
            context_value = validate_repository_path(
                service.get("build_context", application.get("build_context", ".")),
                f"Build context ({service_name})",
            )
            dockerfile_value = validate_repository_path(
                service.get("dockerfile_path", application.get("dockerfile_path", "Dockerfile")),
                f"Dockerfile path ({service_name})",
            )
        except ValueError as exc:
            _update_stage(pipeline_run, "BUILD", "Failed", str(exc))
            _save_pipeline_run(pipeline_run)
            return pipeline_run

        build_context = (work_dir / context_value).resolve()
        repository_root = work_dir.resolve()
        if repository_root not in (build_context, *build_context.parents) or not build_context.is_dir():
            _update_stage(
                pipeline_run, "BUILD", "Failed",
                f"Build context không tồn tại hoặc nằm ngoài repository: {context_value}",
            )
            _save_pipeline_run(pipeline_run)
            return pipeline_run

        configured_dockerfile = (work_dir / dockerfile_value).resolve()
        dockerfile = configured_dockerfile if configured_dockerfile.is_file() else None
        # The public RealWorld docs repository has a Dockerfile that runs
        # ``astro dev`` on localhost:4321 while the selected service targets
        # port 3000. For static Astro sites, use the production static-server
        # Dockerfile so the generated image matches the configured probe port.
        if _is_static_astro_project(build_context):
            dockerfile = None
        if dockerfile is None and dockerfile_value == "Dockerfile":
            dockerfile = find_dockerfile(work_dir)
        if not dockerfile:
            explicit_path = service.get("dockerfile_path") or application.get("dockerfile_path")
            if explicit_path and explicit_path != "Dockerfile":
                _update_stage(
                    pipeline_run, "BUILD", "Failed",
                    f"Dockerfile được cấu hình không tồn tại: {dockerfile_value}",
                )
                _save_pipeline_run(pipeline_run)
                return pipeline_run
            generation_service = service
            application_profile = application.get("runtime_profile", "auto")
            if (
                service.get("runtime_profile") == "custom"
                and application_profile in {"static", "php", "node", "python", "java", "go"}
            ):
                generation_service = {**service, "runtime_profile": application_profile}
                add_activity(
                    application,
                    "BUILD",
                    f"Service {service_name}: dùng profile {application_profile} được phát hiện ở cấp application.",
                    "Done",
                )
            try:
                dockerfile = generate_default_dockerfile(build_context, generation_service)
            except ValueError as exc:
                _update_stage(pipeline_run, "BUILD", "Failed", str(exc))
                _save_pipeline_run(pipeline_run)
                return pipeline_run
            add_activity(
                application,
                "BUILD",
                f"Development fallback: không tìm thấy Dockerfile; đã auto-generate cho {service_name}",
                "Warning",
            )

        try:
            runtime = validate_node_dockerfile(build_context, dockerfile)
        except ValueError as exc:
            _update_stage(pipeline_run, "BUILD", "Failed", str(exc))
            add_activity(application, "BUILD", str(exc), "Failed")
            _save_pipeline_run(pipeline_run)
            return pipeline_run
        if runtime:
            add_activity(
                application,
                "BUILD",
                f"Node runtime: {runtime['image']} (nguồn: {runtime['source']}).",
                "Done",
            )

        build_timeout = int(application.get("build_timeout_seconds", 600))
        build_success, build_output = build_docker_image(
            work_dir, image_tag, dockerfile, build_context, build_timeout
        )
        build_outputs[service_name] = build_output
        if not build_success:
            pipeline_run["build_outputs"] = build_outputs
            failure_summary = summarize_build_failure(service_name, build_output)
            _update_stage(
                pipeline_run, "BUILD", "Failed",
                failure_summary,
            )
            add_activity(application, "PIPELINE", failure_summary, "Failed")
            _save_pipeline_run(pipeline_run)
            return pipeline_run

        built_images.append((service_name, image_tag))
        add_activity(application, "BUILD", f"Đã build Docker image {image_tag} cho {service_name}", "Done")

    _update_stage(
        pipeline_run, "BUILD", "Done",
        f"Built {len(built_images)} image(s)"
        + (f": {', '.join(tag for _, tag in built_images)}" if built_images else "")
        + (f"; reused {len(prebuilt_images)} internal image(s)" if prebuilt_images else ""),
    )
    pipeline_run["build_outputs"] = build_outputs
    pipeline_run["service_images"] = [
        {"service": service_name, "image": image_tag, "digest": ""}
        for service_name, image_tag in built_images
    ]
    add_activity(application, "PIPELINE", f"BUILD: Đã build {len(built_images)} image thành công", "Done")

    # === TEST =================================================================
    _update_stage(pipeline_run, "TEST", "Running", "Testing built images...")
    test_results: list[str] = []
    all_tests_passed = True
    for service_name, image_tag in [*built_images, *prebuilt_images]:
        service = next(item for item in services if item["name"] == service_name)
        test_ok, test_output = test_docker_image(application, service, image_tag)
        all_tests_passed = all_tests_passed and test_ok
        test_results.append(f"{service_name}: {test_output}")

    if not all_tests_passed:
        _update_stage(pipeline_run, "TEST", "Failed", "; ".join(test_results))
        add_activity(application, "PIPELINE", f"TEST: {'; '.join(test_results)}", "Failed")
        _save_pipeline_run(pipeline_run)
        return pipeline_run
    _update_stage(pipeline_run, "TEST", "Done", "; ".join(test_results))
    add_activity(application, "PIPELINE", f"TEST: {'; '.join(test_results)}", "Done")

    # === PUSH =================================================================
    # Check registry credentials only when at least one source-built image must
    # be pushed. Official internal images such as Redis are pulled directly.
    if built_images and not _has_valid_registry_credentials(registry_config):
        fallback_allowed = (
            application.get("deployment_mode") == "development"
            and application.get("development_fallback_enabled") is True
        )
        if fallback_allowed:
            _update_stage(
                pipeline_run, "PUSH", "Skipped",
                "Development fallback: registry credential unavailable; deployment is not production/versioned.",
            )
            pipeline_run["deployment_mode"] = "Development fallback"
            pipeline_run["_work_dir"] = str(work_dir)
            add_activity(
                application, "PIPELINE",
                "Development fallback: PUSH skipped; deployment cannot be rolled back by image.",
                "Warning",
            )
        else:
            _update_stage(
                pipeline_run, "PUSH", "Failed",
                "Production mode requires a valid registry credential.",
            )
            add_activity(
                application, "PIPELINE",
                "PUSH failed: production mode requires registry credentials.", "Failed",
            )
        return pipeline_run

    if not built_images:
        _update_stage(
            pipeline_run, "PUSH", "Skipped",
            "Không có image source-built; các internal service dùng image nền.",
        )
        pipeline_run["push_outputs"] = {}
    else:
        _update_stage(pipeline_run, "PUSH", "Running", "Pushing images to registry...")
    push_results: list[str] = []
    push_outputs: dict[str, str] = {}
    all_pushed = True
    digests: dict[str, str] = {}

    for service_name, image_tag in built_images:
        push_success, push_output = push_docker_image(image_tag, registry_config)
        push_outputs[service_name] = push_output
        if push_success:
            digest_match = re.search(r"\bdigest:\s*(sha256:[0-9a-f]{64})", push_output, re.IGNORECASE)
            digest = digest_match.group(1).lower() if digest_match else ""
            if not digest:
                inspect_ok, inspect_output = _run_command(
                    ["docker", "image", "inspect", image_tag, "--format", "{{index .RepoDigests 0}}"],
                    timeout=30,
                )
                if inspect_ok and "@sha256:" in inspect_output:
                    digest = inspect_output.rsplit("@", 1)[1].strip().lower()
            digests[service_name] = digest
            push_results.append(f"{service_name}: pushed {image_tag} digest={digest or 'unavailable'}")
        else:
            push_results.append(f"{service_name}: push failed — {push_output}")
            all_pushed = False

    if built_images and all_pushed:
        _update_stage(pipeline_run, "PUSH", "Done", "; ".join(push_results))
        add_activity(application, "PIPELINE", "PUSH: Đã push tất cả images thành công", "Done")
        pipeline_run["push_outputs"] = push_outputs
    elif built_images:
        pipeline_run["push_outputs"] = push_outputs
        _update_stage(pipeline_run, "PUSH", "Failed", "; ".join(push_results))
        add_activity(application, "PIPELINE", f"PUSH: Có image push thất bại: {'; '.join(push_results)}", "Failed")
        _save_pipeline_run(pipeline_run)
        return pipeline_run

    # Update application services with built image tags
    for service_name, image_tag in built_images:
        for svc in application["services"]:
            if svc["name"] == service_name:
                svc["image"] = image_tag
                svc["image_digest"] = digests.get(service_name, "")

    all_images = [*built_images, *prebuilt_images]
    pipeline_run["image"] = all_images[0][1] if all_images else ""
    pipeline_run["deployment_mode"] = "Production"
    pipeline_run["service_images"] = [
        {"service": service_name, "image": image_tag, "digest": digests.get(service_name, "")}
        for service_name, image_tag in built_images
    ]
    application["docker_image"] = all_images[0][1] if all_images else application.get("docker_image", "")
    save_application(application)

    # Store work_dir on pipeline_run so _run_pipeline can sync to worker if needed
    pipeline_run["_work_dir"] = str(work_dir)

    return pipeline_run
