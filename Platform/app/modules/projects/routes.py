from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from app.db import db
from app.models import ProjectMembership, SubscriptionUpgradeRequest, User
from app.modules.audit.service import load_audit_logs, record_audit
from app.modules.authorization.service import (
    MEMBER_MANAGE,
    PERMISSIONS,
    PROJECT_MANAGE,
    QUOTA_MANAGE,
    SUBSCRIPTION_REQUEST,
    has_permission,
    permission_keys,
    role_options,
)
from app.modules.projects.service import (
    add_project_member,
    archive_project,
    can_delete_project,
    can_manage_project,
    create_project,
    get_accessible_project,
    list_accessible_projects,
    remove_project_member,
    select_active_project,
    set_membership_role,
    set_membership_status,
    transfer_project_ownership,
)


projects_bp = Blueprint("projects", __name__, url_prefix="/projects")


@projects_bp.get("")
@login_required
def project_list():
    projects = list_accessible_projects(current_user)
    creators = {}
    if current_user.is_admin:
        project_ids = {project.id for project in projects}
        for entry in load_audit_logs(limit=None):
            if entry.get("action") != "PROJECT_CREATE" or entry.get("result") != "SUCCESS":
                continue
            metadata = entry.get("metadata") or {}
            if not isinstance(metadata, dict):
                continue
            project_id = metadata.get("project_id")
            if project_id in project_ids:
                creators[project_id] = entry.get("user") or "Không rõ"
    return render_template(
        "projects/list.html",
        projects=projects,
        project_creators=creators,
        deletable_project_ids={
            project.id for project in projects if can_delete_project(current_user, project)
        },
    )


@projects_bp.route("/new", methods=["GET", "POST"])
@login_required
def project_create():
    if current_user.role not in {"Admin", "Developer"}:
        abort(403)
    owner_options = (
        User.query.filter_by(status=User.STATUS_ACTIVE, active=True)
        .filter(User.role.in_(("Admin", "Developer")))
        .order_by(User.username)
        .all()
        if current_user.is_admin else []
    )
    if request.method == "POST":
        try:
            owner = None
            if current_user.is_admin:
                owner_id = request.form.get("owner_user_id", type=int)
                owner = db.session.get(User, owner_id) if owner_id is not None else None
                if owner is None:
                    raise ValueError("Vui lòng chọn tài khoản chủ dự án hợp lệ.")
            project = create_project(
                request.form.get("name", ""),
                request.form.get("description", ""),
                current_user,
                owner=owner,
            )
        except ValueError as exc:
            record_audit("PROJECT_CREATE", request.form.get("name", ""), "FAILED", str(exc))
            flash(str(exc), "danger")
            return render_template("projects/form.html", form=request.form, owner_options=owner_options), 409
        select_active_project(current_user, project.id)
        record_audit(
            "PROJECT_CREATE",
            project.slug,
            "SUCCESS",
            f"Đã tạo project {project.name}.",
            metadata={"project_id": project.id},
        )
        from app.modules.quotas.kubernetes import (
            quota_sync_enabled,
            sync_project_quota,
        )

        if quota_sync_enabled():
            sync_result = sync_project_quota(project)
            record_audit(
                "KUBERNETES_QUOTA_SYNC",
                project.slug,
                "SUCCESS" if sync_result["status"] == "Synced" else "FAILED",
                sync_result["message"],
                metadata={"project_id": project.id, "status": sync_result["status"]},
            )
        flash(f"Đã tạo project {project.name}.", "success")
        return redirect(url_for("projects.project_detail", project_id=project.id))
    return render_template(
        "projects/form.html", form={"owner_user_id": current_user.id}, owner_options=owner_options
    )


@projects_bp.post("/select")
@login_required
def project_select():
    try:
        project_id = int(request.form.get("project_id", ""))
    except (TypeError, ValueError):
        abort(400)
    project = select_active_project(current_user, project_id)
    if not project:
        record_audit("PROJECT_SELECT", str(project_id), "FAILED", "Project không thuộc phạm vi user.")
        abort(403)
    record_audit(
        "PROJECT_SELECT",
        project.slug,
        "SUCCESS",
        f"Chuyển project hiện tại sang {project.name}.",
        metadata={"project_id": project.id},
    )
    return redirect(url_for("ui.applications"))


@projects_bp.get("/<int:project_id>")
@login_required
def project_detail(project_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    return render_template(
        "projects/detail.html",
        project=project,
        can_delete=can_delete_project(current_user, project),
        can_manage_members=has_permission(current_user, MEMBER_MANAGE, project.id),
        can_transfer_owner=can_manage_project(current_user, project),
        roles=role_options(),
        transfer_candidates=[
            membership
            for membership in project.memberships
            if membership.user_id != project.owner_user_id
            and membership.status == ProjectMembership.STATUS_ACTIVE
            and membership.user.active
        ],
    )


@projects_bp.post("/<int:project_id>/delete")
@login_required
def project_delete(project_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not can_delete_project(current_user, project):
        abort(403)
    try:
        project = archive_project(project_id, current_user)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id))
    if session.get("active_project_id") == project_id:
        session.pop("active_project_id", None)
    record_audit(
        "PROJECT_DELETE", project.slug, "SUCCESS", f"Đã xóa dự án {project.name}.",
        metadata={"project_id": project.id},
    )
    flash(f"Đã xóa dự án {project.name}.", "success")
    return redirect(url_for("projects.project_list"))


@projects_bp.route("/<int:project_id>/subscription", methods=["GET", "POST"])
@login_required
def project_subscription(project_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    from app.modules.subscriptions.service import (
        LIMIT_FIELDS,
        SubscriptionError,
        decode_limits,
        get_project_subscription,
        list_plans,
        list_project_requests,
        list_subscription_history,
        submit_upgrade_request,
    )

    can_request = has_permission(current_user, SUBSCRIPTION_REQUEST, project.id)
    if request.method == "POST":
        if not can_request:
            abort(403)
        try:
            item = submit_upgrade_request(
                project,
                current_user,
                request.form.get("plan", ""),
                request.form.get("reason", ""),
            )
        except SubscriptionError as exc:
            record_audit(
                "SUBSCRIPTION_REQUEST_CREATE",
                project.slug,
                "FAILED",
                str(exc),
                metadata={"project_id": project.id},
            )
            flash(str(exc), "danger")
        else:
            record_audit(
                "SUBSCRIPTION_REQUEST_CREATE",
                str(item.id),
                "SUCCESS",
                f"Đã gửi yêu cầu gói {item.requested_plan.name}.",
                metadata={
                    "project_id": project.id,
                    "request_id": item.id,
                    "requested_plan": item.requested_plan.key,
                },
            )
            flash("Đã gửi yêu cầu thay đổi gói để Platform Admin xem xét.", "success")
            return redirect(url_for("projects.project_subscription", project_id=project.id))

    subscription = get_project_subscription(project)
    from app.modules.quotas.service import build_quota_dashboard

    dashboard = build_quota_dashboard(project)
    project_requests = list_project_requests(project.id)
    pending_request = next(
        (item for item in project_requests if item.status == item.STATUS_PENDING),
        None,
    )

    return render_template(
        "projects/subscription.html",
        project=project,
        subscription=subscription,
        quota_resources=dashboard["resources"],
        quota_summary=dashboard["summary"],
        plans=list_plans(),
        decode_limits=decode_limits,
        limit_fields=LIMIT_FIELDS,
        requests=project_requests,
        pending_request=pending_request,
        history=list_subscription_history(project.id),
        can_request=can_request,
        can_cancel_request=bool(
            pending_request and can_request and (
                pending_request.requested_by_user_id == current_user.id
                or project.owner_user_id == current_user.id
            )
        ),
        can_sync=has_permission(current_user, QUOTA_MANAGE, project.id),
    )


@projects_bp.post(
    "/<int:project_id>/subscription/requests/<int:request_id>/cancel"
)
@login_required
def project_subscription_request_cancel(project_id: int, request_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not has_permission(current_user, SUBSCRIPTION_REQUEST, project.id):
        abort(403)
    upgrade_request = db.session.get(SubscriptionUpgradeRequest, request_id)
    if not upgrade_request or upgrade_request.project_id != project.id:
        abort(404)
    if (
        upgrade_request.requested_by_user_id != current_user.id
        and project.owner_user_id != current_user.id
    ):
        abort(403)

    from app.modules.subscriptions.service import (
        SubscriptionError,
        cancel_upgrade_request,
    )

    try:
        item = cancel_upgrade_request(request_id, current_user)
    except SubscriptionError as exc:
        record_audit(
            "SUBSCRIPTION_REQUEST_CANCEL",
            str(request_id),
            "FAILED",
            str(exc),
            metadata={"project_id": project.id, "request_id": request_id},
        )
        flash(str(exc), "danger")
    else:
        record_audit(
            "SUBSCRIPTION_REQUEST_CANCEL",
            str(item.id),
            "SUCCESS",
            "Đã rút yêu cầu thay đổi gói.",
            metadata={"project_id": project.id, "request_id": item.id},
        )
        flash("Đã rút yêu cầu thay đổi gói.", "success")
    return redirect(
        url_for("projects.project_subscription", project_id=project.id)
    )


@projects_bp.post("/<int:project_id>/subscription/quota-sync")
@login_required
def project_quota_sync(project_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not has_permission(current_user, QUOTA_MANAGE, project.id):
        abort(403)
    from app.modules.quotas.kubernetes import (
        inspect_project_quota,
        sync_project_quota,
    )

    action = request.form.get("action", "sync")
    result = (
        inspect_project_quota(project)
        if action == "inspect"
        else sync_project_quota(project)
    )
    record_audit(
        "KUBERNETES_QUOTA_INSPECT" if action == "inspect" else "KUBERNETES_QUOTA_SYNC",
        project.slug,
        "SUCCESS" if result["status"] == "Synced" else "FAILED",
        result["message"],
        metadata={
            "project_id": project.id,
            "namespace": project.kubernetes_namespace,
            "status": result["status"],
            "desired_hash": result.get("desired_hash", ""),
            "observed_hash": result.get("observed_hash", ""),
        },
    )
    flash(
        result["message"],
        "success" if result["status"] == "Synced" else "warning",
    )
    return redirect(
        url_for("projects.project_subscription", project_id=project.id)
    )


@projects_bp.route("/<int:project_id>/tokens", methods=["GET", "POST"])
@login_required
def project_tokens(project_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if current_user.is_admin:
        abort(403)
    from app.modules.api_tokens.service import (
        ApiTokenError,
        create_api_token,
        list_user_api_tokens,
        token_scopes,
    )

    new_token = None
    if request.method == "POST":
        try:
            token, new_token = create_api_token(
                current_user,
                project,
                request.form.get("name", ""),
                request.form.getlist("scopes"),
                expires_in_days=int(request.form.get("expires_in_days", "90")),
            )
        except (ApiTokenError, ValueError) as exc:
            record_audit(
                "API_TOKEN_CREATE",
                project.slug,
                "FAILED",
                str(exc),
                metadata={"project_id": project.id},
            )
            flash(str(exc), "danger")
        else:
            record_audit(
                "API_TOKEN_CREATE",
                str(token.id),
                "SUCCESS",
                f"Đã tạo API token {token.name}.",
                metadata={
                    "project_id": project.id,
                    "token_id": token.id,
                    "scopes": sorted(token_scopes(token)),
                    "expires_at": token.expires_at.isoformat(),
                },
            )
            flash("Đã tạo API token. Hãy sao chép ngay vì token chỉ hiển thị một lần.", "success")

    granted = permission_keys(current_user, project.id)
    return render_template(
        "projects/tokens.html",
        project=project,
        tokens=list_user_api_tokens(current_user, project.id),
        token_scopes=token_scopes,
        scope_options=[
            (key, description) for key, description in PERMISSIONS.items() if key in granted
        ],
        new_token=new_token,
    )


@projects_bp.post("/<int:project_id>/tokens/<int:token_id>/revoke")
@login_required
def project_token_revoke(project_id: int, token_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    from app.modules.api_tokens.service import ApiTokenError, revoke_api_token

    try:
        token = revoke_api_token(current_user, project.id, token_id)
    except ApiTokenError:
        abort(404)
    record_audit(
        "API_TOKEN_REVOKE",
        str(token.id),
        "SUCCESS",
        f"Đã thu hồi API token {token.name}.",
        metadata={"project_id": project.id, "token_id": token.id},
    )
    flash(f"Đã thu hồi API token {token.name}.", "success")
    return redirect(url_for("projects.project_tokens", project_id=project.id))


@projects_bp.post("/<int:project_id>/members")
@login_required
def project_member_add(project_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not has_permission(current_user, MEMBER_MANAGE, project.id):
        abort(403)
    try:
        membership = add_project_member(
            project,
            request.form.get("identity", ""),
            current_user,
            request.form.get("role", "developer"),
        )
    except ValueError as exc:
        record_audit("PROJECT_MEMBER_ADD", project.slug, "FAILED", str(exc))
        flash(str(exc), "danger")
    else:
        record_audit(
            "PROJECT_MEMBER_ADD",
            project.slug,
            "SUCCESS",
            f"Đã thêm {membership.user.username} vào project.",
            metadata={
                "project_id": project.id,
                "member_user_id": membership.user_id,
                "role": membership.role.key,
            },
        )
        flash(f"Đã thêm {membership.user.username} vào project.", "success")
    return redirect(url_for("projects.project_detail", project_id=project.id))


@projects_bp.post("/<int:project_id>/members/<int:membership_id>/role")
@login_required
def project_member_role(project_id: int, membership_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not has_permission(current_user, MEMBER_MANAGE, project.id):
        abort(403)
    membership = db.session.get(ProjectMembership, membership_id)
    if not membership or membership.project_id != project.id:
        abort(404)
    try:
        old_role, new_role = set_membership_role(
            project, membership, request.form.get("role", "")
        )
    except ValueError as exc:
        record_audit(
            "PROJECT_MEMBER_ROLE",
            project.slug,
            "FAILED",
            str(exc),
            metadata={"project_id": project.id, "member_user_id": membership.user_id},
        )
        flash(str(exc), "danger")
    else:
        record_audit(
            "PROJECT_MEMBER_ROLE",
            project.slug,
            "SUCCESS",
            f"Đổi role {membership.user.username}: {old_role} → {new_role}.",
            metadata={
                "project_id": project.id,
                "member_user_id": membership.user_id,
                "old_role": old_role,
                "new_role": new_role,
            },
        )
        flash(f"Đã đổi role thành {new_role}.", "success")
    return redirect(url_for("projects.project_detail", project_id=project.id))


@projects_bp.post("/<int:project_id>/transfer-ownership")
@login_required
def project_transfer_ownership(project_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not can_manage_project(current_user, project):
        abort(403)
    try:
        membership_id = int(request.form.get("membership_id", ""))
    except (TypeError, ValueError):
        abort(400)
    membership = db.session.get(ProjectMembership, membership_id)
    if not membership or membership.project_id != project.id:
        abort(404)

    if not current_user.check_password(request.form.get("password", "")):
        record_audit(
            "PROJECT_OWNER_TRANSFER",
            project.slug,
            "FAILED",
            "Mật khẩu xác nhận không đúng.",
            metadata={"project_id": project.id, "member_user_id": membership.user_id},
        )
        flash("Mật khẩu xác nhận không đúng.", "danger")
        return redirect(url_for("projects.project_detail", project_id=project.id))

    try:
        previous_owner, new_owner = transfer_project_ownership(
            project, membership, current_user
        )
    except ValueError as exc:
        record_audit(
            "PROJECT_OWNER_TRANSFER",
            project.slug,
            "FAILED",
            str(exc),
            metadata={"project_id": project.id, "member_user_id": membership.user_id},
        )
        flash(str(exc), "danger")
    else:
        record_audit(
            "PROJECT_OWNER_TRANSFER",
            project.slug,
            "SUCCESS",
            f"Chuyển Owner từ {previous_owner.username} sang {new_owner.username}.",
            metadata={
                "project_id": project.id,
                "previous_owner_user_id": previous_owner.id,
                "new_owner_user_id": new_owner.id,
            },
        )
        flash(f"Đã chuyển quyền Owner cho {new_owner.username}.", "success")
    return redirect(url_for("projects.project_detail", project_id=project.id))


@projects_bp.post("/<int:project_id>/members/<int:membership_id>/status")
@login_required
def project_member_status(project_id: int, membership_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not has_permission(current_user, MEMBER_MANAGE, project.id):
        abort(403)
    membership = db.session.get(ProjectMembership, membership_id)
    if not membership or membership.project_id != project.id:
        abort(404)
    status = request.form.get("status", "")
    try:
        set_membership_status(project, membership, status)
    except ValueError as exc:
        record_audit(
            "PROJECT_MEMBER_STATUS",
            project.slug,
            "FAILED",
            str(exc),
            metadata={"project_id": project.id, "member_user_id": membership.user_id},
        )
        flash(str(exc), "danger")
    else:
        record_audit(
            "PROJECT_MEMBER_STATUS",
            project.slug,
            "SUCCESS",
            f"Đổi trạng thái {membership.user.username} thành {status}.",
            metadata={"project_id": project.id, "member_user_id": membership.user_id},
        )
        flash("Đã cập nhật trạng thái thành viên.", "success")
    return redirect(url_for("projects.project_detail", project_id=project.id))


@projects_bp.post("/<int:project_id>/members/<int:membership_id>/remove")
@login_required
def project_member_remove(project_id: int, membership_id: int):
    project = get_accessible_project(current_user, project_id)
    if not project:
        abort(404)
    if not has_permission(current_user, MEMBER_MANAGE, project.id):
        abort(403)
    membership = db.session.get(ProjectMembership, membership_id)
    if not membership or membership.project_id != project.id:
        abort(404)
    username = membership.user.username
    user_id = membership.user_id
    try:
        remove_project_member(project, membership)
    except ValueError as exc:
        record_audit(
            "PROJECT_MEMBER_REMOVE",
            project.slug,
            "FAILED",
            str(exc),
            metadata={"project_id": project.id, "member_user_id": user_id},
        )
        flash(str(exc), "danger")
    else:
        record_audit(
            "PROJECT_MEMBER_REMOVE",
            project.slug,
            "SUCCESS",
            f"Đã xóa {username} khỏi project.",
            metadata={"project_id": project.id, "member_user_id": user_id},
        )
        flash(f"Đã xóa {username} khỏi project.", "success")
    return redirect(url_for("projects.project_detail", project_id=project.id))
