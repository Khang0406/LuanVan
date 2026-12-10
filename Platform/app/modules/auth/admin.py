from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func

from app.db import db
from app.modules.applications.deployed_catalog import deployed_catalog
from app.modules.applications.service import load_accessible_applications
from app.models import (
    EmailVerificationToken, PasswordResetToken, Project,
    SubscriptionUpgradeRequest, User,
)
from app.modules.audit.service import record_audit
from app.modules.auth.routes import role_required
from app.modules.auth.service import (
    clear_login_failures, dispatch_account_status_email, revoke_user_sessions, utcnow,
)
from app.security import generate_csrf_token

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def _sync_project_quota_after_plan_change(project):
    from app.modules.quotas.kubernetes import (
        quota_sync_enabled,
        sync_project_quota,
    )

    if not quota_sync_enabled():
        return None
    result = sync_project_quota(project)
    record_audit(
        "KUBERNETES_QUOTA_SYNC",
        project.slug,
        "SUCCESS" if result["status"] == "Synced" else "FAILED",
        result["message"],
        metadata={"project_id": project.id, "status": result["status"]},
    )
    return result


@admin_bp.route("/users")
@login_required
@role_required("Admin")
def user_list():
    users = User.query.order_by(User.created_at.desc()).all()
    project_counts = dict(
        db.session.query(Project.owner_user_id, func.count(Project.id))
        .filter(Project.status == Project.STATUS_ACTIVE)
        .group_by(Project.owner_user_id)
        .all()
    )
    return render_template("admin/users.html", users=users, project_counts=project_counts)


@admin_bp.get("/users/<int:user_id>/projects")
@login_required
@role_required("Admin")
def user_projects(user_id: int):
    user = db.session.get(User, user_id)
    if user is None:
        abort(404)
    projects = (
        Project.query.filter_by(owner_user_id=user.id, status=Project.STATUS_ACTIVE)
        .order_by(Project.name, Project.id)
        .all()
    )
    groups = deployed_catalog(projects, load_accessible_applications(current_user))
    return render_template("admin/user_projects.html", user=user, groups=groups)


@admin_bp.post("/users/<int:user_id>/status")
@login_required
@role_required("Admin")
def user_status(user_id):
    user = User.query.filter_by(id=user_id).with_for_update().first()
    if user is None:
        abort(404)
    if user.is_admin:
        abort(403)
    action = request.form.get("action", "").strip()
    if action == "disable" and user.status != User.STATUS_DISABLED:
        now = utcnow()
        user.status = User.STATUS_DISABLED
        user.status_changed_at = now
        revoke_user_sessions(user)
        PasswordResetToken.query.filter_by(user_id=user.id, used_at=None).update(
            {PasswordResetToken.used_at: now}, synchronize_session=False
        )
        EmailVerificationToken.query.filter_by(user_id=user.id, used_at=None).update(
            {EmailVerificationToken.used_at: now}, synchronize_session=False
        )
        message = f"Đã vô hiệu hóa tài khoản {user.username} và thu hồi các phiên, mã khôi phục hiện có."
        audit_action = "USER_DISABLE"
    elif action == "enable" and user.status == User.STATUS_DISABLED:
        now = utcnow()
        # Never bypass email verification when restoring a suspended account.
        user.status = (
            User.STATUS_ACTIVE
            if user.email_verified_at or user.confirmed_at or not user.email
            else User.STATUS_PENDING
        )
        user.status_changed_at = now
        clear_login_failures(user, commit=False)
        message = f"Đã kích hoạt lại tài khoản {user.username}." if user.status == User.STATUS_ACTIVE else f"Đã mở tài khoản {user.username}; cần xác minh email trước khi đăng nhập."
        audit_action = "USER_ENABLE"
    else:
        abort(400)
    db.session.commit()
    record_audit(
        audit_action,
        user.username,
        "SUCCESS",
        message,
        metadata={"user_id": user.id, "status": user.status},
    )
    queued, mail_status = dispatch_account_status_email(user, action)
    record_audit(
        "USER_STATUS_EMAIL", user.username,
        "SUCCESS" if queued else "FAILED", mail_status,
        metadata={"user_id": user.id, "action": action},
    )
    flash(message, "success")
    if not queued:
        flash(f"Email thông báo chưa gửi được: {mail_status}", "warning")
    return redirect(url_for("admin.user_list"))


@admin_bp.get("/subscriptions")
@login_required
@role_required("Admin")
def subscription_requests():
    from app.modules.subscriptions.service import (
        list_plans,
        list_upgrade_requests,
    )

    from app.modules.applications.service import load_applications
    from app.modules.quotas.service import build_quota_dashboard

    projects = Project.query.order_by(Project.name).all()
    applications = load_applications()
    project_dashboards = [
        {
            "project": project,
            "dashboard": build_quota_dashboard(project, applications=applications),
        }
        for project in projects
    ]
    project_dashboards.sort(
        key=lambda item: (
            item["dashboard"]["summary"]["exhausted_count"] == 0,
            item["dashboard"]["summary"]["critical_count"] == 0,
            item["project"].name.lower(),
        )
    )

    return render_template(
        "admin/subscriptions.html",
        requests=list_upgrade_requests(),
        projects=projects,
        project_dashboards=project_dashboards,
        plans=list_plans(),
    )


@admin_bp.get("/subscriptions/csrf-token")
@login_required
@role_required("Admin")
def subscription_csrf_token():
    """Refresh the token for a still-open Admin subscription page."""
    response = jsonify({"csrf_token": generate_csrf_token()})
    response.headers["Cache-Control"] = "no-store"
    return response


@admin_bp.post("/subscriptions/requests/<int:request_id>/review")
@login_required
@role_required("Admin")
def subscription_request_review(request_id: int):
    from app.modules.subscriptions.service import SubscriptionError, review_upgrade_request

    decision = request.form.get("decision", "")
    try:
        item = review_upgrade_request(
            request_id,
            current_user,
            decision,
            request.form.get("admin_note", ""),
        )
    except SubscriptionError as exc:
        record_audit(
            "SUBSCRIPTION_REQUEST_REVIEW",
            str(request_id),
            "FAILED",
            str(exc),
        )
        flash(str(exc), "danger")
    else:
        status_label = {
            SubscriptionUpgradeRequest.STATUS_APPROVED: "đã duyệt",
            SubscriptionUpgradeRequest.STATUS_REJECTED: "đã từ chối",
        }.get(item.status, item.status)
        record_audit(
            "SUBSCRIPTION_REQUEST_REVIEW",
            str(item.id),
            "SUCCESS",
            f"Yêu cầu {status_label}.",
            metadata={
                "project_id": item.project_id,
                "request_id": item.id,
                "decision": decision,
                "plan": item.requested_plan.key,
            },
        )
        flash(f"Yêu cầu {status_label}.", "success")
        if item.status == SubscriptionUpgradeRequest.STATUS_APPROVED:
            sync_result = _sync_project_quota_after_plan_change(item.project)
            if sync_result and sync_result["status"] != "Synced":
                flash(sync_result["message"], "warning")
    return redirect(url_for("admin.subscription_requests"))


@admin_bp.post("/subscriptions/projects/assign")
@login_required
@role_required("Admin")
def subscription_assign():
    try:
        project_id = int(request.form.get("project_id", ""))
    except (TypeError, ValueError):
        project_id = 0
    project = db.session.get(Project, project_id)
    if project is None:
        flash("Project không tồn tại.", "danger")
        return redirect(url_for("admin.subscription_requests"))
    from app.modules.subscriptions.service import (
        SubscriptionError,
        assign_plan,
        subscription_limits,
    )

    try:
        subscription = assign_plan(
            project,
            current_user,
            request.form.get("plan", ""),
        )
    except SubscriptionError as exc:
        record_audit(
            "SUBSCRIPTION_ADMIN_ASSIGN",
            project.slug,
            "FAILED",
            str(exc),
            metadata={"project_id": project.id},
        )
        flash(str(exc), "danger")
    else:
        record_audit(
            "SUBSCRIPTION_ADMIN_ASSIGN",
            project.slug,
            "SUCCESS",
            f"Admin gán gói {subscription.plan.name}.",
            metadata={
                "project_id": project.id,
                "plan": subscription.plan.key,
                "limits": subscription_limits(subscription),
            },
        )
        flash(f"Đã gán gói {subscription.plan.name} cho {project.name}.", "success")
        sync_result = _sync_project_quota_after_plan_change(project)
        if sync_result and sync_result["status"] != "Synced":
            flash(sync_result["message"], "warning")
    return redirect(url_for("admin.subscription_requests"))
