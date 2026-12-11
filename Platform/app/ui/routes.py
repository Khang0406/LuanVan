import json
from typing import Any

from flask import Blueprint, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from werkzeug.exceptions import HTTPException

from app.modules.applications.service import (
    add_activity,
    build_pipeline_steps,
    create_application,
    delete_application,
    find_accessible_application,
    load_accessible_applications,
    load_applications,
    save_application,
    summarize_runtime,
)
from app.modules.applications.deployed_catalog import deployed_catalog
from app.modules.applications.configuration import editable_env, update_service_configuration
from app.modules.clusters.service import (
    build_cluster_inventory,
    install_kubernetes,
    load_clusters,
    uninstall_kubernetes,
)
from app.modules.deployments.kubectl import (
    delete_application_workloads,
    deploy_application,
    get_application_log_options,
    get_application_logs,
    get_application_status,
    restart_application,
    scale_application,
)
from app.modules.deployments.service import (
    get_deployment,
    list_deployments,
    rollback_application,
)
from app.modules.servers.service import (
    add_server,
    bootstrap_multiple_servers,
    bootstrap_sudo_nopasswd,
    delete_server,
    display_node_name,
    find_server,
    load_servers,
    ping_scan_network,
    scan_network,
    test_ansible_ping,
    test_multiple_servers,
    test_ssh,
    test_sudo_nopasswd,
    update_server_management_ip,
)

from app.modules.pipeline.engine import (
    get_latest_pipeline_run,
    load_all_pipeline_events,
    load_pipeline_runs,
    retry_pipeline,
    trigger_pipeline,
)
from app.modules.monitoring.collector import (
    application_metrics,
    cluster_summary,
    get_cached_data,
    get_chart_history,
    node_metrics,
    record_snapshot,
    save_snapshot,
    start_background_collector,
)
from app.modules.monitoring.alerting import (
    acknowledge_alert,
    collect_and_persist,
    get_prometheus_app_metrics,
    get_prometheus_node_metrics,
    load_alerts,
)
from app.modules.monitoring.grafana import get_grafana_embed_url
from app.modules.monitoring.k8s_manifests import deploy_monitoring_stack
from app.modules.monitoring.scaling import load_scale_events, record_scale_events
from app.modules.auth.routes import role_required
from app.modules.authorization.service import (
    APPLICATION_CREATE,
    APPLICATION_DELETE,
    APPLICATION_READ,
    APPLICATION_UPDATE,
    AUDIT_READ,
    DEPLOYMENT_EXECUTE,
    DEPLOYMENT_ROLLBACK,
    MONITORING_READ,
    SERVICE_SCALE,
    has_permission,
)
from app.modules.projects.service import get_active_project, list_accessible_projects
from app.modules.quotas.service import (
    QuotaConfigurationError,
    QuotaExceeded,
    validate_application_replacement,
    build_quota_dashboard,
    validate_scale,
)
from app.modules.audit.service import load_audit_logs, record_audit
from app.modules.jobs.service import load_accessible_jobs, pipeline_run_to_job, record_completed_job
from app.registry_credentials import (
    PLATFORM_DEFAULT_REFERENCE,
    registry_credential_status,
    save_registry_credential,
)

from .mock_data import INSTALL_STEPS
from .activity_filters import matches, paginate, selected_filters
from .audit_actions import ACTION_GROUPS, action_group

ui_bp = Blueprint("ui", __name__)


def _get_authorized_application(
    application_id: str, permission: str = APPLICATION_READ
) -> dict[str, Any]:
    project = get_active_project(current_user)
    application = find_accessible_application(
        application_id,
        current_user,
        project_id=project.id if project else None,
    )
    if not application:
        abort(404)
    permission_project_id = int(application.get("project_id") or project.id)
    if not has_permission(current_user, permission, permission_project_id):
        record_audit(
            "ACCESS_DENIED",
            application_id,
            "FAILED",
            f"Thiếu permission {permission}.",
            metadata={"project_id": permission_project_id, "permission": permission},
        )
        abort(403)
    return application


def _require_active_project_permission(permission: str):
    project = get_active_project(current_user)
    if not project:
        abort(404)
    if not has_permission(current_user, permission, project.id):
        record_audit(
            "ACCESS_DENIED",
            request.path,
            "FAILED",
            f"Thiếu permission {permission}.",
            metadata={"project_id": project.id, "permission": permission},
        )
        abort(403)
    return project


def _result_label(success: bool) -> str:
    return "SUCCESS" if success else "FAILED"


def _server_output(server_id: str, fallback: str = "") -> str:
    server = find_server(server_id)
    return (server or {}).get("last_output", "") or fallback


@ui_bp.route("/servers")
@login_required
@role_required("Admin")
def servers():
    return render_template("servers/list.html", servers=load_servers())


@ui_bp.route("/servers/<server_id>")
@login_required
@role_required("Admin")
def server_detail(server_id):
    server = find_server(server_id)
    if not server:
        abort(404)
    return render_template("servers/detail.html", server=server)


@ui_bp.post("/servers/<server_id>/management-ip")
@login_required
@role_required("Admin")
def server_management_ip_update(server_id):
    server = find_server(server_id)
    if server is None:
        abort(404)
    new_ip = request.form.get("management_ip", "").strip()
    try:
        updated = update_server_management_ip(server_id, new_ip)
        if updated["ip"] != server["ip"]:
            record_audit(
                "SERVER_MANAGEMENT_IP_UPDATE", server_id, "SUCCESS",
                "Đã cập nhật địa chỉ SSH của máy chủ.",
                metadata={"old_ip": server["ip"], "new_ip": updated["ip"]},
            )
            flash("Đã cập nhật External IP. Hãy chạy lại Test SSH và Test Ansible.", "success")
        else:
            flash("External IP không thay đổi.", "info")
    except ValueError as exc:
        record_audit("SERVER_MANAGEMENT_IP_UPDATE", server_id, "FAILED", str(exc))
        flash(str(exc), "danger")
    return redirect(url_for("ui.server_detail", server_id=server_id))


@ui_bp.post("/servers/<server_id>/delete")
@login_required
@role_required("Admin")
def server_delete(server_id):
    server = find_server(server_id)
    if not server:
        abort(404)

    removed = delete_server(server_id)
    if not removed:
        abort(404)

    server_name = removed.get("name") or server_id
    record_audit(
        "SERVER_DELETE",
        server_name,
        "SUCCESS",
        f"Đã xóa server {server_name} khỏi inventory Platform.",
        metadata={
            "server_id": server_id,
            "role": removed.get("role", ""),
            "had_cluster_reference": bool(removed.get("cluster_id")),
        },
    )
    flash(
        f"Đã xóa server {server_name} khỏi inventory Platform. "
        "Platform không tắt máy và không thay đổi node Kubernetes.",
        "success",
    )
    return redirect(url_for("ui.servers"))


@ui_bp.route("/servers/new", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def server_form():
    if request.method == "POST":
        required_fields = ["name", "ip", "ssh_user", "role"]
        missing_fields = [field for field in required_fields if not request.form.get(field, "").strip()]
        if missing_fields:
            flash("Vui lòng nhập đầy đủ tên máy, IP, SSH user và vai trò.", "danger")
            return render_template("servers/form.html", form=request.form)

        try:
            server = add_server(request.form)
        except ValueError as exc:
            flash(str(exc), "danger")
            return render_template("servers/form.html", form=request.form)
        except OSError as exc:
            current_app.logger.exception("Không thể ghi inventory server")
            flash(f"Không thể lưu server: {exc}", "danger")
            return render_template("servers/form.html", form=request.form)
        try:
            record_audit(
                "SERVER_CREATE",
                server["id"],
                "SUCCESS",
                f"Đã thêm server {server['name']} ({server['ip']}).",
            )
        except Exception:
            current_app.logger.exception("Không thể ghi audit log sau khi tạo server")
        flash(f"Đã lưu server {server['name']} ({server['ip']}).", "success")
        return redirect(url_for("ui.server_detail", server_id=server["id"]))

    return render_template("servers/form.html", form={})


@ui_bp.post("/servers/<server_id>/test-ssh")
@login_required
@role_required("Admin")
def server_test_ssh(server_id):
    success, message = test_ssh(server_id)
    server = find_server(server_id)
    target = server.get("name", server_id) if server else server_id
    record_completed_job("SSH", "Kiểm tra SSH", target, success, _server_output(server_id, message), command="ssh hostname")
    record_audit("SERVER_TEST_SSH", target, _result_label(success), message)
    flash(message, "success" if success else "danger")
    return redirect(request.referrer or url_for("ui.server_detail", server_id=server_id))


@ui_bp.post("/servers/<server_id>/test-ansible")
@login_required
@role_required("Admin")
def server_test_ansible(server_id):
    success, message = test_ansible_ping(server_id)
    server = find_server(server_id)
    target = server.get("name", server_id) if server else server_id
    record_completed_job("Ansible", "Kiểm tra Ansible ping", target, success, _server_output(server_id, message), command="ansible target -m ping")
    record_audit("SERVER_TEST_ANSIBLE", target, _result_label(success), message)
    flash(message, "success" if success else "danger")
    return redirect(request.referrer or url_for("ui.server_detail", server_id=server_id))


@ui_bp.post("/servers/<server_id>/bootstrap-sudo")
@login_required
@role_required("Admin")
def server_bootstrap_sudo(server_id):
    sudo_password = request.form.get("sudo_password", "")
    success, message = bootstrap_sudo_nopasswd(server_id, sudo_password)
    server = find_server(server_id)
    target = server.get("name", server_id) if server else server_id
    record_completed_job("Ansible", "Bootstrap sudo NOPASSWD", target, success, _server_output(server_id, message), command="ansible target -b -m shell")
    record_audit("SERVER_BOOTSTRAP_SUDO", target, _result_label(success), message)
    flash(message, "success" if success else "danger")
    return redirect(request.referrer or url_for("ui.server_detail", server_id=server_id))


@ui_bp.post("/servers/<server_id>/test-sudo")
@login_required
@role_required("Admin")
def server_test_sudo(server_id):
    success, message = test_sudo_nopasswd(server_id)
    server = find_server(server_id)
    target = server.get("name", server_id) if server else server_id
    record_completed_job("Ansible", "Kiểm tra sudo NOPASSWD", target, success, _server_output(server_id, message), command="ansible target -b -m command -a whoami")
    record_audit("SERVER_TEST_SUDO", target, _result_label(success), message)
    flash(message, "success" if success else "danger")
    return redirect(request.referrer or url_for("ui.server_detail", server_id=server_id))


@ui_bp.post("/servers/bulk-test")
@login_required
@role_required("Admin")
def servers_bulk_test():
    server_ids = request.form.getlist("server_ids")
    test_type = request.form.get("test_type", "ansible")
    success, message = test_multiple_servers(server_ids, test_type)
    record_completed_job("Ansible" if test_type != "ssh" else "SSH", f"Bulk {test_type} test", f"{len(server_ids)} server(s)", success, message, command=f"bulk {test_type} test")
    record_audit("SERVER_BULK_TEST", f"{len(server_ids)} server(s)", _result_label(success), message, metadata={"server_ids": server_ids, "test_type": test_type})
    flash(message, "success" if success else "danger")
    return redirect(url_for("ui.servers"))


@ui_bp.post("/servers/bulk-bootstrap-sudo")
@login_required
@role_required("Admin")
def servers_bulk_bootstrap_sudo():
    server_ids = request.form.getlist("server_ids")
    sudo_password = request.form.get("sudo_password", "")
    success, message = bootstrap_multiple_servers(server_ids, sudo_password)
    record_completed_job("Ansible", "Bulk bootstrap sudo", f"{len(server_ids)} server(s)", success, message, command="bulk ansible bootstrap sudo")
    record_audit("SERVER_BULK_BOOTSTRAP_SUDO", f"{len(server_ids)} server(s)", _result_label(success), message, metadata={"server_ids": server_ids})
    flash(message, "success" if success else "danger")
    return redirect(url_for("ui.servers"))


@ui_bp.route("/clusters")
@login_required
@role_required("Admin")
def clusters():
    return render_template(
        "clusters/list.html",
        servers=load_servers(),
        clusters_by_id={cluster["id"]: cluster for cluster in load_clusters()},
        steps=INSTALL_STEPS,
    )


def _cluster_install_context(result_message: str = "", result_output: str = "", selected_nodes=(), cluster_id=None) -> dict:
    servers = load_servers()
    clusters_by_id = {cluster["id"]: cluster for cluster in load_clusters()}
    join_targets = []
    for cluster in clusters_by_id.values():
        masters = [node for node in cluster["nodes"] if node["role"] == "Master"]
        if cluster["status"] == "active" and len(masters) == 1:
            join_targets.append((cluster["id"], cluster["name"], masters[0]["name"]))
    return {
        "servers": [server for server in servers if not server.get("cluster_id")],
        "installed_servers": [server for server in servers if server.get("cluster_id")],
        "clusters_by_id": clusters_by_id,
        "join_targets": join_targets,
        "selected_cluster_id": join_targets[0][0] if cluster_id is None and len(join_targets) == 1 else cluster_id,
        "selected_roles": {node["server_id"]: node["role"] for node in selected_nodes},
        "result_message": result_message,
        "result_output": result_output,
    }


@ui_bp.route("/clusters/install")
@login_required
@role_required("Admin")
def cluster_install():
    return render_template("clusters/install.html", **_cluster_install_context())


@ui_bp.post("/clusters/dry-run")
@login_required
@role_required("Admin")
def cluster_dry_run():
    cluster_id = request.form.get("cluster_id", "").strip()
    selected_nodes = [
        {"server_id": server_id, "role": request.form.get(f"role_{server_id}", "Worker")}
        for server_id in request.form.getlist("server_ids")
    ]
    success, message, output = build_cluster_inventory(selected_nodes, cluster_id=cluster_id)
    record_completed_job("Ansible", "Sinh inventory K3s", "cluster inventory", success, output or message, command="generate cluster.ini")
    record_audit("CLUSTER_DRY_RUN", "cluster inventory", _result_label(success), message, metadata={"nodes": selected_nodes})
    flash(message, "success" if success else "danger")
    return render_template("clusters/install.html", **_cluster_install_context(message, output, selected_nodes, cluster_id))


@ui_bp.post("/clusters/install")
@login_required
@role_required("Admin")
def cluster_install_submit():
    cluster_id = request.form.get("cluster_id", "").strip()
    selected_nodes = [
        {"server_id": server_id, "role": request.form.get(f"role_{server_id}", "Worker")}
        for server_id in request.form.getlist("server_ids")
    ]
    sudo_password = request.form.get("sudo_password", "")
    success, message, output = install_kubernetes(selected_nodes, sudo_password, cluster_id=cluster_id)
    title = "Thêm Worker vào cụm" if cluster_id else "Cài Kubernetes/K3s bằng Ansible"
    record_completed_job("K3s", title, cluster_id or "cluster", success, output or message, command="ansible-playbook install_k3s_cluster.yml")
    record_audit("CLUSTER_JOIN_WORKERS" if cluster_id else "CLUSTER_INSTALL", cluster_id or "cluster", _result_label(success), message, metadata={"nodes": selected_nodes})
    flash(message, "success" if success else "danger")
    return render_template("clusters/install.html", **_cluster_install_context(message, output, selected_nodes, cluster_id))


@ui_bp.post("/clusters/servers/<server_id>/uninstall")
@login_required
@role_required("Admin")
def cluster_uninstall(server_id):
    if request.form.get("confirm_uninstall") != "yes":
        flash("Cần xác nhận trước khi gỡ Kubernetes.", "danger")
        return redirect(url_for("ui.cluster_install"))

    success, message = uninstall_kubernetes(server_id)
    record_completed_job("K3s", "Gỡ Kubernetes/K3s", server_id, success, message, command="K3s uninstall")
    record_audit("CLUSTER_UNINSTALL", server_id, _result_label(success), message)
    flash(message, "success" if success else "danger")
    return redirect(url_for("ui.cluster_install"))


@ui_bp.route("/clusters/detail")
@login_required
@role_required("Admin")
def cluster_detail():
    return render_template("clusters/detail.html", servers=load_servers(), steps=INSTALL_STEPS)


@ui_bp.route("/applications")
@login_required
def applications():
    project = get_active_project(current_user)
    apps = load_accessible_applications(
        current_user, project_id=project.id if project else None
    ) if project else []
    from app.models import User

    creator_ids = {app.get("user_id") for app in apps if app.get("user_id") is not None}
    creators = {
        user.id: user.username
        for user in User.query.filter(User.id.in_(creator_ids)).all()
    } if creator_ids else {}
    apps = [
        {**app, "creator_username": creators.get(app.get("user_id"), "Không rõ")}
        for app in apps
    ]
    return render_template("applications/list.html", applications=apps, project=project)


@ui_bp.get("/applications/catalog")
@login_required
def application_catalog():
    projects = [
        project for project in list_accessible_projects(current_user)
        if has_permission(current_user, APPLICATION_READ, project.id)
    ]
    selected_id = request.args.get("project_id", "").strip()
    if selected_id:
        try:
            selected_project = next(
                project for project in projects if project.id == int(selected_id)
            )
        except (ValueError, StopIteration):
            abort(404)
        displayed_projects = [selected_project]
    else:
        displayed_projects = projects
    groups = deployed_catalog(
        displayed_projects, load_accessible_applications(current_user)
    )
    entries = [
        {"project": group["project"], **application}
        for group in groups for application in group["applications"]
    ]
    return render_template(
        "applications/catalog.html", entries=entries, projects=projects,
        selected_project_id=selected_id,
    )


@ui_bp.route("/applications/new", methods=["GET", "POST"])
@login_required
def application_form():
    project = get_active_project(current_user)
    if not project:
        flash("Bạn cần tạo hoặc tham gia một project trước khi tạo application.", "warning")
        return redirect(url_for("projects.project_list"))
    if not has_permission(current_user, APPLICATION_CREATE, project.id):
        abort(403)
    if request.method == "POST":
        form_data = request.form.copy()
        # New applications always start from GitHub. Direct Docker-image
        # applications remain supported only for existing legacy records.
        form_data["source_type"] = "github"
        form_data["docker_image"] = ""
        required_fields = ["name", "owner"]
        missing_fields = [
            field for field in required_fields
            if not form_data.get(field, "").strip()
        ]

        # multi-service: cần ít nhất 1 service có tên
        service_names = form_data.getlist("service_names")
        has_service = any(name.strip() for name in service_names)
        if not has_service:
            missing_fields.append("service_names")

        if not form_data.get("github_url", "").strip():
            missing_fields.append("github_url")

        if missing_fields:
            flash("Vui lòng nhập đủ thông tin application/source/runtime.", "danger")
            return render_template("applications/form.html", form=form_data)

        try:
            application = create_application(form_data, current_user, project.id)
        except QuotaExceeded as exc:
            record_audit(
                "APPLICATION_CREATE",
                form_data.get("name", ""),
                "FAILED",
                str(exc),
                metadata=exc.details,
            )
            flash(str(exc), "danger")
            return render_template("applications/form.html", form=form_data), 409
        except ValueError as exc:
            record_audit("APPLICATION_CREATE", form_data.get("name", ""), "FAILED", str(exc))
            flash(str(exc), "danger")
            return render_template("applications/form.html", form=form_data), 409
        record_audit("APPLICATION_CREATE", application["id"], "SUCCESS", f"Đã tạo application {application['name']}.")
        flash(f"Đã tạo application {application['name']}.", "success")
        return redirect(url_for("ui.application_detail", application_id=application["id"]))

    return render_template("applications/form.html", form={"source_type": "github"})


@ui_bp.post("/applications/analyze-repository")
@login_required
def application_analyze_repository():
    project = get_active_project(current_user)
    if not project or not has_permission(current_user, APPLICATION_CREATE, project.id):
        abort(403)

    payload = request.get_json(silent=True) or {}
    github_url = str(payload.get("github_url", "")).strip()
    branch = str(payload.get("branch", "main")).strip() or "main"
    requested_ref = str(payload.get("requested_ref", "")).strip()

    from tempfile import TemporaryDirectory
    from yaml import YAMLError

    from app.modules.pipeline.build import analyze_repository, clone_repository

    with TemporaryDirectory(prefix="platform-repository-analysis-") as temp_dir:
        from pathlib import Path

        success, output, commit_sha = clone_repository(
            github_url, Path(temp_dir), branch, requested_ref
        )
        if not success:
            return jsonify({
                "data": None,
                "error": {"code": "REPOSITORY_ANALYSIS_FAILED", "message": output[:1000]},
            }), 422
        try:
            analysis = analyze_repository(Path(temp_dir))
        except (OSError, UnicodeError, ValueError, YAMLError) as exc:
            return jsonify({
                "data": None,
                "error": {
                    "code": "REPOSITORY_CONFIGURATION_INVALID",
                    "message": f"Không đọc được cấu hình repository: {exc}",
                },
            }), 422
        analysis["commit_sha"] = commit_sha

    return jsonify({"data": analysis, "error": None})


@ui_bp.route("/applications/<application_id>", methods=["GET", "POST"])
@login_required
def application_detail(application_id):
    application = _get_authorized_application(
        application_id,
        APPLICATION_UPDATE if request.method == "POST" else APPLICATION_READ,
    )

    if request.method == "POST":
        if request.form.get("add_secret"):
            key = request.form.get("secret_key", "").strip()
            value = request.form.get("secret_value", "").strip()
            if key and value:
                from app.secret_store import save_secret as save_app_secret
                try:
                    save_app_secret(application_id, key, value)
                    application.setdefault("secrets", [])
                    if key not in application["secrets"]:
                        application["secrets"].append(key)
                    save_application(application)
                    flash(f"Secret '{key}' đã được lưu.", "success")
                except ValueError as exc:
                    flash(str(exc), "danger")
            return redirect(url_for("ui.application_detail", application_id=application_id))

        if request.form.get("delete_secret"):
            key = request.form.get("secret_key_delete", "").strip()
            if key:
                from app.secret_store import delete_secret as del_app_secret
                del_app_secret(application_id, key)
                if application.get("secrets") and key in application["secrets"]:
                    application["secrets"].remove(key)
                save_application(application)
                flash(f"Secret '{key}' đã được xoá.", "info")
            return redirect(url_for("ui.application_detail", application_id=application_id))

    runtime = summarize_runtime(application)
    scale_max_replicas = int(current_app.config.get("SCALE_MAX_REPLICAS", 100))
    service_scale_limits = {}
    for service in application.get("services", []):
        try:
            service_limit = int(
                service.get("max_replicas") or scale_max_replicas
            )
        except (TypeError, ValueError):
            service_limit = scale_max_replicas
        service_scale_limits[str(service.get("name", ""))] = max(
            0, min(service_limit, scale_max_replicas)
        )
    pipeline_steps = build_pipeline_steps(application)
    cluster_status = get_application_status(application)
    server_inventory = load_servers()
    for pod in cluster_status.get("pods", []):
        pod["display_node_name"] = display_node_name(
            (pod.get("spec") or {}).get("nodeName", ""),
            server_inventory,
            host_ip=(pod.get("status") or {}).get("hostIP", ""),
        )
    deployment_runtime = {}
    for deployment in cluster_status.get("deployments", []):
        name = str(deployment.get("metadata", {}).get("name", ""))
        deployment_runtime[name] = {
            "desired": int(deployment.get("spec", {}).get("replicas", 0) or 0),
            "ready": int(deployment.get("status", {}).get("readyReplicas", 0) or 0),
            "available": int(
                deployment.get("status", {}).get("availableReplicas", 0) or 0
            ),
        }
    current_deployment = (
        get_deployment(application.get("current_deployment_id"))
        if application.get("current_deployment_id") else None
    )
    latest_pipeline = get_latest_pipeline_run(application_id)
    registry_status = registry_credential_status(application)
    try:
        metrics = get_prometheus_app_metrics([application])
        application_metric = metrics[0] if metrics else application_metrics([application])[0]
    except Exception:
        application_metric = {}
    application_alerts = [
        alert for alert in load_alerts()
        if alert.get("application_id") == application_id
    ]
    from app.modules.networking.service import application_network_status

    network_status = application_network_status(application)
    return render_template(
        "applications/detail.html",
        app=application,
        runtime=runtime,
        pipeline_steps=pipeline_steps,
        cluster_status=cluster_status,
        deployment_runtime=deployment_runtime,
        scale_max_replicas=scale_max_replicas,
        service_scale_limits=service_scale_limits,
        current_deployment=current_deployment,
        latest_pipeline=latest_pipeline,
        registry_status=registry_status,
        application_metric=application_metric,
        application_alerts=application_alerts,
        network_status=network_status,
        scale_events=load_scale_events(application_id)[:20],
    )


@ui_bp.post("/applications/<application_id>/deploy")
@login_required
def application_deploy(application_id):
    application = _get_authorized_application(application_id, DEPLOYMENT_EXECUTE)
    try:
        pipeline_run = trigger_pipeline(application_id, actor=current_user)
        record_audit(
            "APPLICATION_DEPLOY", application["id"], "SUCCESS",
            f"Đã chuyển deploy sang pipeline versioned {pipeline_run['id']}.",
        )
        flash(
            f"Đã xếp pipeline versioned {pipeline_run['id']} vào hàng đợi; "
            "deployment chỉ được cập nhật sau VERIFY.",
            "info",
        )
    except QuotaExceeded as exc:
        record_audit(
            "APPLICATION_DEPLOY",
            application["id"],
            "FAILED",
            str(exc),
            metadata=exc.details,
        )
        flash(str(exc), "danger")
    except Exception as exc:
        record_audit("APPLICATION_DEPLOY", application["id"], "FAILED", str(exc))
        flash(f"Không thể khởi động deploy pipeline: {exc}", "danger")
    return redirect(url_for("ui.application_detail", application_id=application_id))


@ui_bp.route("/applications/<application_id>/services/<service_name>/edit", methods=["GET", "POST"])
@login_required
def application_service_edit(application_id, service_name):
    application = _get_authorized_application(application_id, APPLICATION_UPDATE)
    service = next(
        (item for item in application.get("services", []) if item.get("name") == service_name),
        None,
    )
    if service is None:
        abort(404)
    if request.method == "GET":
        return render_template(
            "applications/edit_service.html",
            app=application,
            service=service,
            env_text=editable_env(service),
        )
    try:
        from app.db import db

        proposed = update_service_configuration(application, service_name, request.form)
        validate_application_replacement(application, proposed)
        add_activity(proposed, "CONFIG_UPDATE", f"Đã sửa cấu hình service {service_name}.")
        save_application(proposed)
        db.session.commit()
        record_audit(
            "APPLICATION_CONFIG_UPDATE", application_id, "SUCCESS",
            f"Đã sửa cấu hình service {service_name}.",
            metadata={"project_id": application.get("project_id"), "service": service_name},
        )
        flash("Đã lưu cấu hình. Bấm Triển khai / Áp dụng để cập nhật trên Kubernetes.", "success")
        return redirect(url_for("ui.application_detail", application_id=application_id) + "#services")
    except (ValueError, QuotaConfigurationError, QuotaExceeded) as exc:
        from app.db import db

        db.session.rollback()
        record_audit("APPLICATION_CONFIG_UPDATE", application_id, "FAILED", str(exc))
        flash(str(exc), "danger")
        return redirect(url_for("ui.application_service_edit", application_id=application_id, service_name=service_name))


@ui_bp.post("/applications/<application_id>/network")
@login_required
def application_network_update(application_id):
    application = _get_authorized_application(application_id, APPLICATION_UPDATE)
    service_name = request.form.get("service", "").strip()
    hostname = request.form.get("hostname", "").strip()
    path = request.form.get("path", "/").strip() or "/"
    tls = request.form.get("tls") == "on"
    automatic = request.form.get("automatic") == "on"
    try:
        from app.modules.networking.service import configure_service_route

        configure_service_route(
            application, service_name, hostname, path, tls, automatic=automatic
        )
        action = "cập nhật" if hostname else "gỡ"
        record_audit(
            "APPLICATION_ROUTE_UPDATE",
            application_id,
            "SUCCESS",
            f"Đã {action} public route cho service {service_name}.",
            metadata={
                "service": service_name,
                "hostname": hostname,
                "path": path,
                "automatic": automatic,
            },
        )
        flash(
            "Đã lưu cấu hình route. Hãy chạy Deploy / Apply để đồng bộ lên Traefik.",
            "success",
        )
    except (QuotaExceeded, ValueError) as exc:
        from app.db import db

        db.session.rollback()
        record_audit(
            "APPLICATION_ROUTE_UPDATE", application_id, "FAILED", str(exc)
        )
        flash(str(exc), "danger")
    return redirect(url_for("ui.application_detail", application_id=application_id) + "#services")


@ui_bp.route("/applications/<application_id>/deployments/<deployment_id>")
@login_required
def application_deployment_detail(application_id, deployment_id):
    application = _get_authorized_application(application_id, APPLICATION_READ)
    deployment = get_deployment(deployment_id)
    if not deployment or deployment.get("application_id") != application_id:
        abort(404)
    return render_template(
        "applications/deployment_detail.html", app=application, deployment=deployment
    )


@ui_bp.post("/applications/<application_id>/deployments/<deployment_id>/rollback")
@login_required
def application_deployment_rollback(application_id, deployment_id):
    application = _get_authorized_application(application_id, DEPLOYMENT_ROLLBACK)
    success, message, rollback = rollback_application(
        application, deployment_id, actor=current_user
    )
    if success:
        flash(
            f"Rollback thành công; deployment hiện tại là v{rollback['version']}.", "success"
        )
    else:
        flash(f"Rollback thất bại: {message}", "danger")
    return redirect(url_for("ui.application_deployment_history", application_id=application_id))


@ui_bp.post("/applications/<application_id>/registry-credential")
@login_required
def application_registry_credential(application_id):
    application = _get_authorized_application(application_id, APPLICATION_UPDATE)
    registry_url = request.form.get("registry_url", "docker.io").strip() or "docker.io"
    username = request.form.get("registry_username", "").strip().lower()
    credential = request.form.get("registry_credential", "")
    if not username or not credential:
        flash("Registry username và token/password không được để trống.", "danger")
        return redirect(url_for("ui.application_detail", application_id=application_id) + "#environment")
    reference = f"user:{current_user.id}"
    try:
        save_registry_credential(reference, username, credential, registry_url)
        application["registry"] = {
            "url": registry_url,
            "username": username,
            "credential_ref": reference,
            "inherit_platform": False,
        }
        save_application(application)
        record_audit(
            "REGISTRY_CREDENTIAL_UPDATE", application_id, "SUCCESS",
            "Đã cập nhật registry credential.",
            metadata={"registry": registry_url, "username": username},
        )
        flash("Đã lưu registry credential an toàn. Có thể retry pipeline Failed.", "success")
    except ValueError as exc:
        record_audit(
            "REGISTRY_CREDENTIAL_UPDATE", application_id, "FAILED", str(exc),
            metadata={"registry": registry_url, "username": username},
        )
        flash(str(exc), "danger")
    return redirect(url_for("ui.application_detail", application_id=application_id) + "#environment")


@ui_bp.post("/applications/<application_id>/registry-use-platform")
@login_required
def application_registry_use_platform(application_id):
    application = _get_authorized_application(application_id, APPLICATION_UPDATE)
    application["registry"] = {"inherit_platform": True}
    save_application(application)
    record_audit(
        "REGISTRY_CREDENTIAL_INHERIT",
        application_id,
        "SUCCESS",
        "Application sử dụng registry credential mặc định của Platform.",
        metadata={"credential_source": "platform"},
    )
    flash(
        "Application sẽ tự động dùng registry credential chung của Platform.",
        "success",
    )
    return redirect(
        url_for("ui.application_detail", application_id=application_id)
        + "#environment"
    )


@ui_bp.post("/applications/<application_id>/restart")
@login_required
def application_restart(application_id):
    application = _get_authorized_application(application_id, DEPLOYMENT_EXECUTE)
    success, output = restart_application(application)
    record_completed_job("Kubectl", "Restart application", application["name"], success, output, command="kubectl rollout restart")
    record_audit("APPLICATION_RESTART", application["id"], _result_label(success), output[:500])
    flash(("Restart thành công. " if success else "Restart thất bại. ") + output, "success" if success else "danger")
    return redirect(url_for("ui.application_detail", application_id=application_id))


@ui_bp.post("/applications/<application_id>/scale")
@login_required
def application_scale(application_id):
    application = _get_authorized_application(application_id, SERVICE_SCALE)
    service_name = request.form.get("service", "").strip()
    direction = request.form.get("direction", "").strip().lower()
    raw_replicas = request.form.get("replicas", "").strip()
    if direction in {"up", "down"}:
        target = next(
            (
                service for service in application.get("services", [])
                if str(service.get("name", "")) == service_name
            ),
            None,
        )
        if target is None:
            raw_replicas = ""
        else:
            try:
                current_replicas = int(target.get("replicas", 1) or 0)
            except (TypeError, ValueError):
                current_replicas = -1
            raw_replicas = str(
                current_replicas + 1 if direction == "up"
                else max(0, current_replicas - 1)
            )
    try:
        replicas = int(raw_replicas)
    except (TypeError, ValueError):
        replicas = -1
    max_replicas = int(current_app.config.get("SCALE_MAX_REPLICAS", 100))
    if replicas < 0 or replicas > max_replicas:
        message = f"Replica phải là số nguyên từ 0 đến {max_replicas}."
        record_audit(
            "APPLICATION_SCALE",
            application["id"],
            "FAILED",
            message,
            metadata={"requested_replicas": raw_replicas},
        )
        flash(message, "danger")
        return redirect(url_for("ui.application_detail", application_id=application_id))
    try:
        validate_scale(application, replicas, service_name=service_name)
        success, output = scale_application(
            application, replicas, service_name=service_name
        )
        from app.db import db

        db.session.commit()
    except QuotaExceeded as exc:
        from app.db import db

        db.session.rollback()
        record_audit(
            "APPLICATION_SCALE",
            application["id"],
            "FAILED",
            str(exc),
            metadata={
                **exc.details, "requested_replicas": replicas,
                "service": service_name or None,
            },
        )
        flash(str(exc), "danger")
        return redirect(url_for("ui.application_detail", application_id=application_id))
    except QuotaConfigurationError as exc:
        from app.db import db

        db.session.rollback()
        record_audit(
            "APPLICATION_SCALE",
            application["id"],
            "FAILED",
            str(exc),
            metadata={
                "requested_replicas": replicas,
                "service": service_name or None,
            },
        )
        flash(str(exc), "danger")
        return redirect(url_for("ui.application_detail", application_id=application_id))
    except Exception:
        from app.db import db

        db.session.rollback()
        raise
    target_label = service_name or "tất cả service"
    record_completed_job(
        "Kubectl", f"Scale {target_label} lên {replicas}",
        application["name"], success, output,
        command=f"kubectl scale --replicas={replicas}",
        metadata={"application_id": application["id"], "service": service_name},
    )
    record_audit(
        "APPLICATION_SCALE", application["id"], _result_label(success),
        output[:500], metadata={"replicas": replicas, "service": service_name or None},
    )
    flash(("Scale thành công. " if success else "Scale thất bại. ") + output, "success" if success else "danger")
    return redirect(
        url_for("ui.application_detail", application_id=application_id) + "#services"
    )


@ui_bp.post("/applications/<application_id>/delete-workloads")
@login_required
def application_delete_workloads(application_id):
    application = _get_authorized_application(application_id, APPLICATION_DELETE)
    success, output = delete_application_workloads(application)
    record_completed_job("Kubectl", "Xóa workloads application", application["name"], success, output, command="kubectl delete workloads")
    record_audit("APPLICATION_DELETE_WORKLOADS", application["id"], _result_label(success), output[:500])
    flash(output if not success else "Đã xóa workloads.", "success" if success else "danger")
    return redirect(url_for("ui.application_detail", application_id=application_id))


@ui_bp.post("/applications/<application_id>/delete")
@login_required
def application_delete(application_id):
    """Xóa application khỏi hệ thống và dọn dẹp namespace K8s."""
    application = _get_authorized_application(application_id, APPLICATION_DELETE)
    success = delete_application(application_id)
    if success:
        record_audit(
            "APPLICATION_DELETE",
            application_id,
            "SUCCESS",
            f"Đã xóa application '{application['name']}'.",
            metadata={"project_id": application["project_id"]},
        )
        flash(f"Đã xóa application '{application['name']}'.", "success")
    else:
        record_audit("APPLICATION_DELETE", application_id, "FAILED", f"Không tìm thấy application '{application_id}'.")
        flash(f"Không tìm thấy application '{application_id}'.", "danger")
    return redirect(url_for("ui.applications"))


@ui_bp.post("/applications/<application_id>/pipeline")
@login_required
def application_pipeline_trigger(application_id):
    """Trigger CI/CD pipeline for a specific application."""
    application = _get_authorized_application(application_id, DEPLOYMENT_EXECUTE)
    try:
        pipeline_run = trigger_pipeline(application_id, actor=current_user)
        record_audit(
            "PIPELINE_TRIGGER", application["id"], "SUCCESS",
            f"Pipeline {pipeline_run['id']} đã được xếp hàng.",
        )
        flash(
            f"Pipeline {pipeline_run['id']} đã được xếp vào hàng đợi (6 stages). "
            "Worker sẽ tự nhận task.",
            "info",
        )
    except QuotaExceeded as exc:
        record_audit(
            "PIPELINE_TRIGGER",
            application["id"],
            "FAILED",
            str(exc),
            metadata=exc.details,
        )
        flash(str(exc), "danger")
    except Exception as exc:
        record_audit("PIPELINE_TRIGGER", application["id"], "FAILED", str(exc))
        flash(f"Không thể khởi động pipeline: {exc}", "danger")
    return redirect(url_for("ui.application_detail", application_id=application_id))


@ui_bp.route("/applications/<application_id>/pipeline-history")
@login_required
def application_pipeline_history(application_id):
    """View pipeline run history for an application."""
    application = _get_authorized_application(application_id)
    runs = load_pipeline_runs(application_id)
    return render_template("applications/pipeline.html", app=application, runs=runs)


@ui_bp.get("/applications/<application_id>/deployment-history")
@login_required
def application_deployment_history(application_id):
    application = _get_authorized_application(application_id)
    deployments = list_deployments(application_id)
    rollback_available = any(
        deployment.get("rollback_eligible")
        and deployment.get("deployment_mode") == "Production"
        and deployment.get("status") == "Ready"
        and deployment.get("manifest")
        and deployment.get("id") != application.get("current_deployment_id")
        for deployment in deployments
    )
    return render_template(
        "applications/deployment_history.html", app=application,
        deployments=deployments, rollback_available=rollback_available,
    )


@ui_bp.get("/applications/<application_id>/activity-history")
@login_required
def application_activity_history(application_id):
    application = _get_authorized_application(application_id)
    status = request.args.get("status", "").strip()
    event_type = request.args.get("type", "").strip()
    logs = application.get("activity_logs", [])
    statuses = sorted({str(log.get("status", "")) for log in logs if log.get("status")})
    event_types = sorted({str(log.get("type", "")) for log in logs if log.get("type")})
    if status not in statuses:
        status = ""
    if event_type not in event_types:
        event_type = ""
    logs = [log for log in logs if (not status or log.get("status") == status)
            and (not event_type or log.get("type") == event_type)]
    logs, page, pages, total = paginate(logs)
    return render_template(
        "applications/activity_history.html", app=application, logs=logs,
        statuses=statuses, event_types=event_types, status=status,
        event_type=event_type, page=page, pages=pages, total=total,
    )


@ui_bp.get("/applications/<application_id>/manifest")
@login_required
def application_manifest_preview(application_id):
    application = _get_authorized_application(application_id)
    from app.modules.deployments.manifest import build_manifest
    from app.json_store import mask_secrets
    manifest = build_manifest(application, include_secret_values=False)
    redacted = mask_secrets(manifest)
    return jsonify({"manifest": redacted})


@ui_bp.get("/applications/<application_id>/secrets")
@login_required
def application_secrets_list(application_id):
    _get_authorized_application(application_id, APPLICATION_UPDATE)
    from app.secret_store import list_secret_keys
    keys = list_secret_keys(application_id)
    return jsonify({"keys": keys})


@ui_bp.post("/applications/<application_id>/pipeline/<pipeline_run_id>/retry")
@login_required
def application_pipeline_retry(application_id, pipeline_run_id):
    application = _get_authorized_application(application_id, DEPLOYMENT_EXECUTE)
    original = next(
        (run for run in load_pipeline_runs(application_id) if run.get("id") == pipeline_run_id),
        None,
    )
    if not original:
        abort(404)
    try:
        run = retry_pipeline(pipeline_run_id, actor=current_user)
        record_audit(
            "PIPELINE_RETRY", application["id"], "SUCCESS",
            f"Retry {pipeline_run_id} as {run['id']}.",
        )
        flash(f"Đã retry pipeline dưới run mới {run['id']}.", "info")
    except QuotaExceeded as exc:
        record_audit(
            "PIPELINE_RETRY",
            application["id"],
            "FAILED",
            str(exc),
            metadata=exc.details,
        )
        flash(str(exc), "danger")
    except ValueError as exc:
        record_audit("PIPELINE_RETRY", application["id"], "FAILED", str(exc))
        flash(str(exc), "danger")
    return redirect(url_for("ui.application_pipeline_history", application_id=application_id))


@ui_bp.route("/applications/<application_id>/logs")
@login_required
def application_logs(application_id):
    application = _get_authorized_application(application_id, MONITORING_READ)
    options = get_application_log_options(application)
    service = request.args.get("service", "").strip()
    pod = request.args.get("pod", "").strip()
    container = request.args.get("container", "").strip()
    since = request.args.get("since", "1h").strip()
    try:
        tail = int(request.args.get("tail", "120"))
    except ValueError:
        tail = 120
    success, logs = get_application_logs(
        application, tail=tail, service=service, pod=pod,
        container=container, since=since,
    )
    record_completed_job("Kubectl", "Lấy pod logs", application["name"], success, logs, command="kubectl logs")
    record_audit("APPLICATION_LOGS_VIEW", application["id"], _result_label(success), "Người dùng truy vấn pod logs.")
    return render_template(
        "deployments/logs.html", app=application, logs=logs, success=success,
        options=options, selected_service=service, selected_pod=pod,
        selected_container=container, selected_since=since, selected_tail=tail,
    )


@ui_bp.route("/deployments/service-form")
@login_required
def service_form():
    return redirect(url_for("ui.application_form"))


@ui_bp.route("/deployments")
@ui_bp.route("/deployments/detail")
@login_required
def deployment_detail():
    return redirect(url_for("ui.applications"))


@ui_bp.route("/deployments/logs")
@login_required
def deployment_logs():
    project = get_active_project(current_user)
    applications = load_accessible_applications(
        current_user, project_id=project.id if project else None
    ) if project else []
    if applications:
        return redirect(url_for("ui.application_logs", application_id=applications[0]["id"]))
    flash("Chưa có application để xem logs.", "warning")
    return redirect(url_for("ui.applications"))


def _activity_project_id(filters: dict[str, str], project: Any, projects: list[Any]) -> int | None:
    """Resolve a project filter only within the caller's allowed scope."""
    if not current_user.is_admin:
        filters["project_id"] = str(project.id) if project else ""
        return project.id if project else -1
    allowed = {str(item.id): item.id for item in projects}
    project_id = allowed.get(filters["project_id"])
    filters["project_id"] = str(project_id) if project_id is not None else ""
    return project_id


@ui_bp.route("/jobs")
@login_required
def jobs():
    project = get_active_project(current_user)
    filters = selected_filters(statuses={"Success", "Failed", "Running", "Queued", "Interrupted", "DevelopmentFallback"})
    projects = list_accessible_projects(current_user)
    selected_project_id = _activity_project_id(filters, project, projects)
    applications = load_accessible_applications(current_user, project_id=selected_project_id) if selected_project_id is not None else load_accessible_applications(current_user)
    application_ids = {app["id"] for app in applications}
    app_project_ids = {app["id"]: str(app.get("project_id") or "") for app in applications}
    project_names = {str(item.id): item.name for item in projects}
    pipeline_jobs = [pipeline_run_to_job(run) for run in load_pipeline_runs()]
    pipeline_jobs = [job for job in pipeline_jobs if job.get("metadata", {}).get("application_id") in application_ids]
    stored_jobs = load_accessible_jobs(
        current_user, limit=None, application_ids=application_ids
    )
    jobs_data = stored_jobs + pipeline_jobs
    jobs_data = sorted(jobs_data, key=lambda item: item.get("created_at", ""), reverse=True)
    if selected_project_id is not None:
        jobs_data = [job for job in jobs_data if (
            app_project_ids.get(job.get("metadata", {}).get("application_id")) == str(selected_project_id)
            or (not job.get("metadata", {}).get("application_id") and not current_user.is_admin and project and project.id == selected_project_id)
        )]
    jobs_data = [{**job, "project_name": project_names.get(
        app_project_ids.get(job.get("metadata", {}).get("application_id"), ""), "Hệ thống"
    )} for job in jobs_data]
    actors = sorted({str(job.get("actor") or "") for job in jobs_data if job.get("actor")})
    job_types = sorted({str(job.get("type") or "") for job in jobs_data if job.get("type")})
    jobs_data = [job for job in jobs_data if (
        (not filters["job_type"] or job.get("type") == filters["job_type"])
        and matches(
            filters, status=str(job.get("status") or ""), actor=str(job.get("actor") or ""),
            timestamp=str(job.get("created_at") or ""),
            application_id=str(job.get("metadata", {}).get("application_id") or ""),
        )
    )]
    jobs_data, page, pages, total = paginate(jobs_data)
    selected_id = request.args.get("job")
    selected_job = next((job for job in jobs_data if job.get("id") == selected_id), None) if selected_id else None
    selected_job = selected_job or (jobs_data[0] if jobs_data else None)
    return render_template("jobs/detail.html", jobs=jobs_data, selected_job=selected_job,
                           filters=filters, projects=projects, applications=applications,
                           actors=actors, job_types=job_types, page=page, pages=pages, total=total)


@ui_bp.route("/cicd")
@login_required
def cicd():
    project = get_active_project(current_user)
    filters = selected_filters(statuses={"Success", "Failed", "Running", "Queued", "Interrupted", "DevelopmentFallback"})
    projects = list_accessible_projects(current_user)
    selected_project_id = _activity_project_id(filters, project, projects)
    applications = load_accessible_applications(current_user, project_id=selected_project_id) if selected_project_id is not None else load_accessible_applications(current_user)
    application_ids = {app["id"] for app in applications}
    project_names = {str(item.id): item.name for item in projects}
    app_project_ids = {app["id"]: str(app.get("project_id") or "") for app in applications}
    runs = [
        {**run, "project_name": project_names.get(app_project_ids.get(run.get("application_id"), ""), "Hệ thống")}
        for run in load_pipeline_runs()
        if run.get("application_id") in application_ids
    ]
    actors = sorted({str(run.get("actor") or "") for run in runs if run.get("actor")})
    runs = [run for run in runs if matches(
        filters, status=str(run.get("status") or ""), actor=str(run.get("actor") or ""),
        timestamp=str(run.get("created_at") or ""), application_id=str(run.get("application_id") or ""),
    )]
    filtered_run_ids = {run.get("id") for run in runs}
    events = [event for event in load_all_pipeline_events(application_ids)
              if event.get("run_id") in filtered_run_ids]
    events = events[:20]
    stats = {
        "total": len(runs),
        "running": sum(run.get("status") in {"Running", "Queued"} for run in runs),
        "failed": sum(run.get("status") == "Failed" for run in runs),
        "success": sum(run.get("status") == "Success" for run in runs),
    }
    runs, page, pages, total = paginate(runs)
    return render_template(
        "cicd.html",
        events=events,
        runs=runs,
        stats=stats,
        filters=filters, projects=projects, applications=applications,
        actors=actors, page=page, pages=pages, total=total,
    )


@ui_bp.get("/admin/registry")
@login_required
@role_required("Admin")
def platform_registry_settings():
    return render_template(
        "admin/registry.html",
        platform_registry=registry_credential_status({}),
    )


@ui_bp.post("/cicd/registry-credential")
@ui_bp.post("/admin/registry")
@login_required
@role_required("Admin")
def platform_registry_credential():
    registry_url = (
        request.form.get("registry_url", "docker.io").strip() or "docker.io"
    )
    username = request.form.get("registry_username", "").strip().lower()
    credential = request.form.get("registry_credential", "")
    if not username or not credential:
        flash("Tên người dùng Registry và PAT/token không được để trống.", "danger")
        return redirect(url_for("ui.platform_registry_settings") + "#platform-registry")
    try:
        save_registry_credential(
            PLATFORM_DEFAULT_REFERENCE,
            username,
            credential,
            registry_url,
        )
        record_audit(
            "PLATFORM_REGISTRY_CREDENTIAL_UPDATE",
            "platform-registry",
            "SUCCESS",
            "Đã cập nhật registry credential mặc định của Platform.",
            metadata={"registry": registry_url, "username": username},
        )
        flash(
            "Đã lưu credential chung. Mọi application đang kế thừa sẽ tự "
            "động dùng credential này ở pipeline tiếp theo.",
            "success",
        )
    except ValueError as exc:
        record_audit(
            "PLATFORM_REGISTRY_CREDENTIAL_UPDATE",
            "platform-registry",
            "FAILED",
            str(exc),
            metadata={"registry": registry_url, "username": username},
        )
        flash(str(exc), "danger")
    return redirect(url_for("ui.platform_registry_settings") + "#platform-registry")


def _get_monitoring_data(user: Any | None = None) -> dict[str, Any]:
    """Return live monitoring data from Prometheus (primary) and kubectl (fallback).

    Prometheus queries are fast (<1s) when the cluster is healthy.
    Falls back to kubectl only when Prometheus has no data.
    """
    from datetime import datetime

    actor = user or current_user
    project = get_active_project(actor)
    if not project or not has_permission(actor, MONITORING_READ, project.id):
        abort(403)

    apps: list[dict[str, Any]] = []
    try:
        apps = load_accessible_applications(
            actor, project_id=project.id
        ) if project else []
    except Exception:
        pass

    # --- node metrics: Prometheus (node_exporter) → kubectl ---
    nodes: list[dict[str, Any]] = []
    if actor.is_admin:
        try:
            nodes = get_prometheus_node_metrics()
        except Exception:
            pass
        if not nodes:
            try:
                nodes = node_metrics()
            except Exception:
                pass
        server_inventory = load_servers()
        for node in nodes:
            node["display_name"] = display_node_name(node.get("name", ""), server_inventory)

    # --- app metrics: Prometheus (kube-state-metrics) → kubectl ---
    app_metrics_list: list[dict[str, Any]] = []
    try:
        app_metrics_list = get_prometheus_app_metrics(apps)
    except Exception:
        pass
    if not app_metrics_list:
        try:
            app_metrics_list = application_metrics(apps)
        except Exception:
            pass

    # --- summary from fetched data ---
    total_pods = sum(a.get("total_pods", 0) for a in app_metrics_list)
    ready_pods = sum(a.get("ready_pods", 0) for a in app_metrics_list)
    summary: dict[str, Any] = {
        "nodes": len(nodes),
        "node_cpu_pct": round(sum(n.get("cpu_percent", 0) for n in nodes) / max(len(nodes), 1), 1),
        "node_ram_pct": round(sum(n.get("memory_percent", 0) for n in nodes) / max(len(nodes), 1), 1),
        "apps": len(apps),
        "total_pods": total_pods,
        "ready_pods": ready_pods,
        "pod_health_pct": round(ready_pods / max(total_pods, 1) * 100, 1),
    }
    runtime_usage = {
        "cpu_millicores": round(sum(a.get("cpu_millicores", 0) for a in app_metrics_list), 2),
        "memory_mib": round(sum(a.get("memory_bytes", 0) for a in app_metrics_list) / (1024 * 1024), 1),
    }

    # --- alerts ---
    all_alerts: list[dict[str, Any]] = []
    try:
        all_alerts = collect_and_persist(
            apps, nodes=nodes, app_metrics=app_metrics_list, project_id=project.id
        )
        record_scale_events(app_metrics_list)
    except Exception:
        pass

    application_ids = {app["id"] for app in apps}
    all_alerts = [
        alert for alert in all_alerts
        if alert.get("application_id") in application_ids
        or alert.get("project_id") == project.id
        or (actor.is_admin and not alert.get("application_id"))
    ]

    alert_counts: dict[str, int] = {"total": 0, "active": 0, "critical": 0, "warning": 0}
    try:
        latest: dict[str, dict[str, Any]] = {}
        for alert in all_alerts:
            latest.setdefault(alert.get("fingerprint", str(id(alert))), alert)
        active_alerts = [
            alert for alert in latest.values()
            if alert.get("state", "Firing") == "Firing"
            and not alert.get("acknowledged")
        ]
        alert_counts = {
            "total": len(all_alerts),
            "active": len(active_alerts),
            "critical": sum(a.get("severity") == "CRITICAL" for a in active_alerts),
            "warning": sum(a.get("severity") == "WARNING" for a in active_alerts),
        }
    except Exception:
        pass

    # A Grafana dashboard can query cluster-wide metrics. Project members use
    # the scoped application and quota data below instead.
    grafana_embed: str = ""
    if actor.is_admin:
        try:
            grafana_embed = get_grafana_embed_url() or ""
        except Exception:
            pass

    quota = build_quota_dashboard(project, applications=apps) if not actor.is_admin else None

    # --- ring buffer ---
    try:
        record_snapshot(apps, nodes=nodes)
    except Exception:
        pass

    return {
        "nodes": nodes,
        "app_metrics": app_metrics_list,
        "applications": apps,
        "summary": summary,
        "runtime_usage": runtime_usage,
        "alerts": all_alerts,
        "alert_counts": alert_counts,
        "grafana_embed": grafana_embed,
        "project": {"id": project.id, "name": project.name},
        "quota": quota,
        "fetched_at": datetime.now().strftime("%H:%M:%S"),
    }


@ui_bp.route("/monitoring")
@login_required
def monitoring():
    data = _get_monitoring_data()
    if not current_user.is_admin:
        return render_template("monitoring_project.html", **data)
    return render_template(
        "monitoring.html",
        servers=load_servers() if current_user.is_admin else [],
        applications=data.get("applications", []),
        nodes=data["nodes"],
        app_metrics=data["app_metrics"],
        summary=data["summary"],
        alerts=data["alerts"],
        alert_counts=data["alert_counts"],
        grafana_embed=data["grafana_embed"],
    )


@ui_bp.get("/monitoring/applications/<application_id>/pods")
@login_required
def monitoring_application_pods(application_id):
    application = _get_authorized_application(application_id, MONITORING_READ)
    from app.modules.monitoring.pods import collect_application_pods

    observations = collect_application_pods(application)
    server_inventory = load_servers()
    for pod in observations["pods"]:
        pod["node_display_name"] = display_node_name(
            pod["node"], server_inventory, host_ip=pod.get("host_ip", "")
        )
    return render_template(
        "monitoring_pods.html", application=application, **observations
    )


@ui_bp.route("/monitoring/api/metrics")
@login_required
def monitoring_api_metrics():
    """JSON endpoint for real-time AJAX polling. Always returns valid JSON."""
    try:
        return jsonify(_get_monitoring_data())
    except HTTPException:
        raise
    except Exception as exc:
        current_app.logger.exception("monitoring_api_metrics failed")
        return jsonify({"error": str(exc), "fetched_at": ""}), 500


@ui_bp.route("/monitoring/api/charts")
@login_required
def monitoring_api_charts():
    """JSON endpoint for chart time-series data (last 30 min).

    Tries Prometheus range queries first; falls back to the kubectl
    ring-buffer maintained by _get_monitoring_data().
    Always returns valid JSON.
    """
    import time

    empty = {"cpu": [], "memory": [], "network": [], "fetched_at": time.strftime("%H:%M:%S")}
    _require_active_project_permission(MONITORING_READ)

    # These series describe shared cluster nodes, not a project workload.
    # Keep them Platform Admin-only until per-project Prometheus queries are
    # introduced with monitoring:read in A.4.2.
    if not current_user.is_admin:
        return jsonify(empty)

    # --- try Prometheus first ---
    try:
        from app.modules.monitoring.prometheus import get_prometheus_client

        now = int(time.time())
        start = str(now - 1800)
        end = str(now)
        step = "30s"

        client = get_prometheus_client()
        if client.is_available():
            cpu_series = client.range_query(
                'avg(rate(node_cpu_seconds_total{mode!="idle"}[5m])) by (instance) * 100',
                start=start, end=end, step=step,
            )
            mem_series = client.range_query(
                "(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100",
                start=start, end=end, step=step,
            )
            net_series = client.range_query(
                "sum(rate(node_network_receive_bytes_total[5m])) by (instance) * 8 / 1e6",
                start=start, end=end, step=step,
            )
            # If we got *any* data, return it
            if cpu_series or mem_series or net_series:
                return jsonify({
                    "cpu": cp2chart(cpu_series),
                    "memory": cp2chart(mem_series),
                    "network": cp2chart(net_series),
                    "fetched_at": time.strftime("%H:%M:%S"),
                })
    except Exception:
        pass

    # --- fallback: kubectl ring buffer ---
    try:
        history = get_chart_history()
        cpu_rows = history.get("cpu", [])
        mem_rows = history.get("memory", [])
        net_rows = history.get("network_rx", [])

        def _build_kubectl_series(samples: list[dict[str, Any]]) -> list[dict[str, Any]]:
            """Convert ring-buffer samples → Chart.js compatible series."""
            series: dict[str, list[dict[str, Any]]] = {}  # instance → [{x: ts, y: val}]
            for snap in samples:
                ts = snap["ts"]
                for d in snap["data"]:
                    inst = d.get("instance", "?")
                    series.setdefault(inst, []).append({"x": ts, "y": d.get("value", 0)})
            return [{"label": inst, "points": pts} for inst, pts in series.items()]

        return jsonify({
            "cpu": _build_kubectl_series(cpu_rows),
            "memory": _build_kubectl_series(mem_rows),
            "network": _build_kubectl_series(net_rows),
            "fetched_at": time.strftime("%H:%M:%S"),
        })
    except Exception as exc:
        current_app.logger.exception("monitoring_api_charts fallback failed")
        return jsonify(empty), 500


def cp2chart(prom_result: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Prometheus range-query result to Chart.js-friendly format."""
    import re

    series: list[dict[str, Any]] = []
    seen = set()
    for r in prom_result:
        metric = r.get("metric", {})
        raw_label = metric.get("node") or metric.get("instance") or metric.get("nodename") or "?"
        label = re.sub(r":\d+$", "", raw_label)
        label = re.sub(r":.*$", "", label) if ":" in label else label
        if label in seen:
            continue
        seen.add(label)
        values = r.get("values", [])
        points = [{"x": v[0], "y": float(v[1])} for v in values]
        series.append({"label": label, "points": points})
    return series


@ui_bp.post("/monitoring/refresh")
@login_required
@role_required("Admin")
def monitoring_refresh():
    """Force refresh metrics snapshot."""
    project = get_active_project(current_user)
    apps = load_accessible_applications(
        current_user, project_id=project.id if project else None
    ) if project else []
    save_snapshot(apps)
    collect_and_persist(apps)
    record_audit("MONITORING_REFRESH", "monitoring", "SUCCESS", "Đã làm mới metrics.")
    flash("Đã làm mới metrics thành công.", "success")
    return redirect(url_for("ui.monitoring"))


@ui_bp.route("/monitoring/grafana")
@login_required
def monitoring_grafana():
    """Render Grafana embedded iframe page."""
    if not current_user.is_admin:
        return redirect(url_for("ui.monitoring"))
    data = _get_monitoring_data()
    grafana_embed = get_grafana_embed_url() or data.get("grafana_embed", "")
    return render_template(
        "monitoring.html",
        servers=load_servers() if current_user.is_admin else [],
        applications=data.get("applications", []),
        nodes=data["nodes"],
        app_metrics=data["app_metrics"],
        summary=data["summary"],
        alerts=data["alerts"],
        alert_counts=data["alert_counts"],
        grafana_embed=grafana_embed,
    )


@ui_bp.route("/monitoring/install-stack", methods=["POST"])
@login_required
@role_required("Admin")
def monitoring_install_stack():
    """Install Prometheus+Grafana monitoring stack on the K3s cluster."""
    result = deploy_monitoring_stack()
    success_all = all(result.values())
    record_completed_job("Kubectl", "Deploy monitoring stack", "monitoring", success_all, json.dumps(result, ensure_ascii=False, indent=2), command="kubectl apply monitoring manifests")
    record_audit("MONITORING_INSTALL_STACK", "monitoring", _result_label(success_all), json.dumps(result, ensure_ascii=False))
    flash(
        f"Deploy monitoring stack: "
        f"{'tất cả thành công' if success_all else 'có lỗi - kiểm tra log'} — {result}",
        "success" if success_all else "warning",
    )
    return redirect(url_for("ui.monitoring"))


@ui_bp.route("/monitoring/proxy/prometheus", defaults={"rest": ""}, methods=["GET", "POST"])
@ui_bp.route("/monitoring/proxy/prometheus/<path:rest>", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def monitoring_proxy_prometheus(rest=""):
    """Proxy requests to Prometheus API (frontend query endpoint)."""
    from flask import Response
    import urllib.request
    import urllib.error

    prom_url = current_app.config.get("PROMETHEUS_URL", "http://localhost:30900")
    target = f"{prom_url}/api/v1/{rest}?{request.query_string.decode()}"
    try:
        body = request.get_data()
        req = urllib.request.Request(target, data=body if body else None, method=request.method)
        if "Content-Type" in request.headers:
            req.add_header("Content-Type", request.headers["Content-Type"])
        resp = urllib.request.urlopen(req, timeout=10)
        return Response(resp.read(), status=resp.status, content_type=resp.headers.get("Content-Type", "application/json"))
    except urllib.error.HTTPError as e:
        return Response(e.read(), status=e.code)
    except Exception as e:
        return Response(json.dumps({"status": "error", "error": str(e)}), status=502, content_type="application/json")


def _proxy_to_grafana(target_path: str, _redirects: int = 0) -> Any:
    """Forward a request to Grafana and return a Flask Response.

    Authenticate server-side so the Admin dashboard needs no second login.
    """
    from flask import Response

    import requests as _requests

    from app.modules.monitoring.grafana import grafana_admin_auth, resolve_grafana_url

    if _redirects > 5:
        return Response("Too many Grafana redirects", status=502)

    # Grafana uses a platform-managed admin credential, but the proxy exposes
    # only dashboard reads and datasource queries to signed-in platform Admins.
    if request.method not in {"GET", "HEAD"} and not (
        request.method == "POST"
        and target_path in {"/grafana/api/ds/query", "/grafana/api/tsdb/query"}
    ):
        return Response("Grafana proxy chỉ hỗ trợ xem dashboard.", status=405)

    auth = grafana_admin_auth()
    if not auth:
        return Response("Chưa cấu hình xác thực Grafana cho proxy.", status=503)

    graf_url = resolve_grafana_url()
    qs = request.query_string.decode()
    target = f"{graf_url}{target_path}"
    if qs:
        target = f"{target}?{qs}"

    forward_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() in ("accept", "accept-encoding", "accept-language",
                         "content-type", "user-agent", "x-requested-with")
    }

    try:
        resp = _requests.request(
            method=request.method,
            url=target,
            headers=forward_headers,
            auth=auth,
            data=request.get_data() or None,
            allow_redirects=False,
            timeout=30,
        )
        ct = resp.headers.get("Content-Type", "text/html")
        response = Response(resp.content, status=resp.status_code, content_type=ct)

        if resp.status_code in (301, 302, 303, 307, 308):
            from urllib.parse import urlsplit

            location = resp.headers.get("Location", "")
            if location:
                parsed = urlsplit(location)
                if parsed.scheme and parsed.netloc:
                    location = parsed.path or "/grafana/"
                    if parsed.query:
                        location = f"{location}?{parsed.query}"
                if location.startswith("/") and not location.startswith("/grafana"):
                    location = f"/grafana{location}"
                response.headers["Location"] = location

        return response
    except _requests.RequestException as e:
        current_app.logger.error("Grafana proxy error: %s", e)
        return Response(f"Grafana proxy error: {e}", status=502)


@ui_bp.route("/monitoring/proxy/grafana/", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@ui_bp.route("/monitoring/proxy/grafana/<path:rest>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@login_required
@role_required("Admin")
def monitoring_proxy_grafana(rest=""):
    target_path = f"/grafana/{rest}" if rest else "/grafana/"
    return _proxy_to_grafana(target_path)


@ui_bp.route("/grafana/", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@ui_bp.route("/grafana/<path:rest>", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"])
@login_required
@role_required("Admin")
def monitoring_grafana_static_proxy(rest=""):
    target_path = f"/grafana/{rest}" if rest else "/grafana/"
    return _proxy_to_grafana(target_path)


@ui_bp.route("/monitoring/alerts")
@login_required
def monitoring_alerts():
    """View all alert history."""
    data = _get_monitoring_data()
    return render_template("monitoring.html", servers=load_servers() if current_user.is_admin else [], applications=data.get("applications", []),
                           nodes=data["nodes"], app_metrics=data["app_metrics"],
                           summary=data["summary"], alerts=data["alerts"], alert_counts=data["alert_counts"])


@ui_bp.post("/monitoring/alerts/<int:alert_id>/ack")
@login_required
@role_required("Admin")
def monitoring_ack_alert(alert_id):
    """Acknowledge an alert."""
    success = acknowledge_alert(alert_id)
    if success:
        record_audit("ALERT_ACK", f"alert-{alert_id}", "SUCCESS", "Đã acknowledge alert.")
        flash("Đã acknowledge alert.", "success")
    else:
        record_audit("ALERT_ACK", f"alert-{alert_id}", "FAILED", "Alert không tồn tại.")
        flash("Alert không tồn tại.", "warning")
    return redirect(url_for("ui.monitoring"))


@ui_bp.route("/audit")
@login_required
def audit():
    project = _require_active_project_permission(AUDIT_READ)
    filters = selected_filters(statuses={"SUCCESS", "FAILED", "WARNING"})
    group = request.args.get("action_group", "").strip()
    filters["action_group"] = group if group in {key for key, _ in ACTION_GROUPS} else ""
    projects = list_accessible_projects(current_user)
    selected_project_id = _activity_project_id(filters, project, projects)
    project_names = {str(item.id): item.name for item in projects}
    logs = load_audit_logs(limit=None)
    if not current_user.is_admin:
        logs = [
            log for log in logs
            if str(log.get("metadata", {}).get("project_id")) == str(project.id)
        ]
    elif selected_project_id is not None:
        logs = [log for log in logs if str(log.get("metadata", {}).get("project_id")) == str(selected_project_id)]
    logs = [{**log, "project_name": project_names.get(
        str(log.get("metadata", {}).get("project_id")), "Hệ thống"
    )} for log in logs]
    actors = sorted({str(log.get("user") or "") for log in logs if log.get("user")})
    action = request.args.get("action", "").strip()[:100]
    logs = [log for log in logs if (
        (not action or log.get("action") == action)
        and (not filters["action_group"] or action_group(str(log.get("action") or "")) == filters["action_group"])
        and matches(filters, status=str(log.get("result") or ""),
                    actor=str(log.get("user") or ""),
                    timestamp=str(log.get("created_at") or log.get("time") or ""))
    )]
    logs, page, pages, total = paginate(logs)
    return render_template("audit.html", logs=logs, project=project,
                           filters=filters, projects=projects, actors=actors,
                           action_groups=ACTION_GROUPS, action=action,
                           page=page, pages=pages, total=total)


# ---------------------------------------------------------------------------
# network scan
# ---------------------------------------------------------------------------

@ui_bp.route("/servers/scan", methods=["GET", "POST"])
@login_required
@role_required("Admin")
def servers_scan():
    if request.method == "POST":
        subnet = request.form.get("subnet", "").strip()
        mode = request.form.get("mode", "ssh").strip()
        ssh_user = request.form.get("ssh_user", "").strip()
        ssh_key = request.form.get("ssh_key_path", "~/.ssh/id_ed25519").strip()
        ssh_port = int(request.form.get("ssh_port", 22))
        selected = request.form.getlist("selected_ips")

        if not subnet:
            flash("Vui lòng nhập dãy IP (VD: 10.0.0.0/24 hoặc 10.0.0.1-10.0.0.254).", "warning")
            return render_template("servers/scan.html", servers=[], subnet=subnet, mode=mode,
                                  ssh_user=ssh_user, ssh_key=ssh_key, ssh_port=ssh_port)

        # Scan
        if mode == "ping":
            discovered = ping_scan_network(subnet)
        else:
            if not ssh_user:
                flash("Vui lòng nhập SSH User cho chế độ SSH scan.", "warning")
                return render_template("servers/scan.html", servers=[], subnet=subnet, mode=mode,
                                      ssh_user=ssh_user, ssh_key=ssh_key, ssh_port=ssh_port)
            discovered = scan_network(subnet, ssh_user, ssh_key, ssh_port)

        # Add selected
        if selected:
            added = 0
            for d in discovered:
                if d["ip"] in selected:
                    # Check if already exists
                    existing = load_servers()
                    if any(s["ip"] == d["ip"] for s in existing):
                        continue
                    form_data = {
                        "name": d["hostname"],
                        "ip": d["ip"],
                        "ssh_user": d["ssh_user"],
                        "ssh_port": str(d["ssh_port"]),
                        "ssh_key_path": ssh_key,
                        "role": d["role"],
                    }
                    add_server(form_data)
                    added += 1
            record_audit("SERVER_SCAN_ADD", subnet, "SUCCESS", f"Đã thêm {added} server mới vào hệ thống.", metadata={"mode": mode, "selected_ips": selected})
            flash(f"Đã thêm {added} server mới vào hệ thống.", "success")
            return redirect(url_for("ui.servers"))

        if not discovered:
            flash(f"Không tìm thấy server nào trong dãy {subnet}.", "warning")
        else:
            flash(f"Tìm thấy {len(discovered)} server trong dãy {subnet}. Chọn server muốn thêm.", "info")
        record_completed_job("Network", f"Scan network ({mode})", subnet, True, json.dumps(discovered, ensure_ascii=False, indent=2), command=f"{mode} scan {subnet}")
        record_audit("SERVER_SCAN", subnet, "SUCCESS", f"Tìm thấy {len(discovered)} server.", metadata={"mode": mode})

        return render_template("servers/scan.html", servers=discovered, subnet=subnet, mode=mode,
                               ssh_user=ssh_user, ssh_key=ssh_key, ssh_port=ssh_port)

    return render_template("servers/scan.html", servers=[], subnet="", mode="ssh",
                           ssh_user="", ssh_key="~/.ssh/id_ed25519", ssh_port=22)
