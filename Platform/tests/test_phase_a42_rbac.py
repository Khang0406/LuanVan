"""Acceptance tests for project-scoped RBAC shared by Web and API."""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def test_config(root: Path):
    class TestConfig:
        TESTING = True
        SECRET_KEY = "phase-a42-test"
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{root / 'users.db'}"
        SQLALCHEMY_TRACK_MODIFICATIONS = False

    return TestConfig


def application(project_id: int) -> dict:
    return {
        "id": "alpha-app",
        "name": "alpha-app",
        "project_id": project_id,
        "owner": "alpha",
        "namespace": "alpha-app",
        "source_type": "docker",
        "docker_image": "nginx:stable-alpine",
        "services": [{
            "name": "web", "image": "nginx:stable-alpine",
            "container_port": 80, "replicas": 1, "service_type": "ClusterIP",
        }],
        "status": "Running",
        "created_at": "2026-09-18 00:00:00",
        "updated_at": "2026-09-18 00:00:00",
    }


class ProjectRBACTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.environment = patch.dict(os.environ, {
            "DELIVERY_DATABASE_PATH": str(self.root / "delivery.db"),
            "PLATFORM_DATA_DIR": str(self.root),
        })
        self.environment.start()

        from app import create_app
        from app.db import db
        from app.models import Project, ProjectMembership, RBACRole, User

        self.app = create_app(test_config(self.root))
        with self.app.app_context():
            users = {}
            for username in ("owner", "developer", "operator", "viewer", "auditor"):
                user = User(
                    username=f"rbac-{username}",
                    email=f"rbac-{username}@example.com",
                    role="Developer",
                    status=User.STATUS_ACTIVE,
                    active=True,
                )
                user.set_password("password-123")
                db.session.add(user)
                users[username] = user
            db.session.flush()
            alpha = Project(name="Alpha RBAC", slug="alpha-rbac", owner_user_id=users["owner"].id)
            beta = Project(name="Beta RBAC", slug="beta-rbac", owner_user_id=users["owner"].id)
            db.session.add_all([alpha, beta])
            db.session.flush()
            roles = {role.key: role for role in RBACRole.query.all()}
            assignments = {
                "owner": "project_admin",
                "developer": "developer",
                "operator": "operator",
                "viewer": "viewer",
                "auditor": "auditor",
            }
            for username, role_key in assignments.items():
                db.session.add(ProjectMembership(
                    project_id=alpha.id,
                    user_id=users[username].id,
                    role_id=roles[role_key].id,
                    invited_by_user_id=users["owner"].id,
                ))
            # One identity can be Operator in Alpha but Viewer in Beta.
            db.session.add(ProjectMembership(
                project_id=beta.id,
                user_id=users["operator"].id,
                role_id=roles["viewer"].id,
                invited_by_user_id=users["owner"].id,
            ))
            db.session.commit()
            self.project_id = alpha.id
            self.beta_id = beta.id
            self.owner_id = users["owner"].id
            self.memberships = {
                item.user.username.removeprefix("rbac-"): item.id
                for item in ProjectMembership.query.filter_by(project_id=alpha.id)
            }
            self.sessions = {name: user.fs_uniquifier for name, user in users.items()}
            self.sessions["admin"] = User.query.filter_by(role="Admin").first().fs_uniquifier

        from app.delivery_store import replace_applications
        app_record = application(self.project_id)
        app_record["user_id"] = self.owner_id
        replace_applications([app_record])

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()

    def client_for(self, username: str):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session["_user_id"] = self.sessions[username]
            session["_fresh"] = True
            session["active_project_id"] = self.project_id
        return client

    @staticmethod
    def csrf(client) -> str:
        client.get("/applications")
        with client.session_transaction() as session:
            return session["_csrf_token"]

    def test_application_alert_email_is_project_scoped_and_not_repeated(self):
        from app.modules.applications.service import find_application
        from app.modules.monitoring.alerting import collect_and_persist

        saved = []

        def save(alerts):
            saved[:] = alerts

        with self.app.app_context(), patch.dict(os.environ, {"SMTP_TO": "ops@example.com"}), \
             patch("app.modules.monitoring.alerting.load_alerts", side_effect=lambda: list(saved)), \
             patch("app.modules.monitoring.alerting.save_alerts", side_effect=save), \
             patch("app.modules.monitoring.alerting._project_quota_alerts", return_value=[]), \
             patch("app.modules.monitoring.alerting.dispatch_alert_email", return_value=(True, "sent")) as send:
            application = find_application("alpha-app")
            metric = {
                "app_id": application["id"], "namespace": application["namespace"],
                "total_pods": 1, "ready_pods": 0, "restarts": 0,
                "pods": [], "hpas": [],
            }
            collect_and_persist([application], nodes=[], app_metrics=[metric])
            collect_and_persist([application], nodes=[], app_metrics=[metric])

        self.assertEqual(send.call_count, 1)
        self.assertIn("rbac-owner@example.com", send.call_args.kwargs["recipients"])
        self.assertIn("ops@example.com", send.call_args.kwargs["recipients"])
        self.assertEqual(saved[0]["project_id"], self.project_id)

    def test_quota_warning_is_addressed_to_project_owner(self):
        from app.db import db
        from app.models import Project
        from app.modules.applications.service import find_application
        from app.modules.monitoring.alerting import _alert_recipients, _project_quota_alerts
        from app.modules.subscriptions.service import assign_initial_subscription

        with self.app.app_context(), patch.dict(os.environ, {"SMTP_TO": "ops@example.com"}):
            project = db.session.get(Project, self.project_id)
            assign_initial_subscription(project, project.owner)
            application = find_application("alpha-app")
            application["services"][0].update({
                "cpu_request": "100000m", "cpu_limit": "100000m",
            })
            alerts = _project_quota_alerts([application], {self.project_id})
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["type"], "PROJECT_QUOTA_HIGH")
            self.assertEqual(alerts[0]["project_id"], self.project_id)
            self.assertIn("rbac-owner@example.com", _alert_recipients(alerts[0]))

    def test_admin_account_status_email_goes_to_account_holder(self):
        from app.models import User

        self.app.config["MAIL_BACKEND"] = "locmem"
        with self.app.app_context():
            user = User.query.filter_by(username="rbac-developer").one()
            user_id = user.id

        admin = self.client_for("admin")
        csrf = self.csrf(admin)
        with patch("app.modules.auth.service.EmailMultiAlternatives") as message:
            response = admin.post(f"/admin/users/{user_id}/status", data={
                "csrf_token": csrf, "action": "disable",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(message.call_args.kwargs["to"], ["rbac-developer@example.com"])
        self.assertIn("vô hiệu hóa", message.call_args.args[0])
        message.return_value.send.assert_called_once()
        with self.app.app_context():
            self.assertEqual(User.query.filter_by(id=user_id).one().status, User.STATUS_DISABLED)
        with patch("app.modules.auth.service.EmailMultiAlternatives") as message:
            response = admin.post(f"/admin/users/{user_id}/status", data={
                "csrf_token": csrf, "action": "enable",
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(message.call_args.kwargs["to"], ["rbac-developer@example.com"])
        self.assertIn("kích hoạt lại", message.call_args.args[0])
        with self.app.app_context():
            self.assertEqual(User.query.filter_by(id=user_id).one().status, User.STATUS_PENDING)

    def test_account_status_email_uses_worker_when_redis_is_ready(self):
        from app.models import User
        from app.modules.auth.service import dispatch_account_status_email

        with self.app.app_context():
            user = User.query.filter_by(username="rbac-developer").one()
            self.app.config.update(MAIL_BACKEND="smtp", MAIL_DEFAULT_SENDER="platform@example.com")
            with patch("app.redis_client.is_available", return_value=True), \
                 patch("app.worker.celery_app.control.ping", return_value=[{"worker": {"ok": "pong"}}]), \
                 patch("app.worker.celery_app.send_task") as queued, \
                 patch("app.modules.auth.service.send_account_status_email") as direct:
                success, _ = dispatch_account_status_email(user, "disable")

        self.assertTrue(success)
        self.assertEqual(queued.call_args.args[0], "platform.send_account_status_email")
        self.assertEqual(queued.call_args.kwargs["args"][:3], [
            "rbac-developer@example.com", "rbac-developer", "disable",
        ])
        direct.assert_not_called()

    def test_account_status_email_sends_directly_when_worker_is_offline(self):
        from app.models import User
        from app.modules.auth.service import dispatch_account_status_email

        with self.app.app_context():
            user = User.query.filter_by(username="rbac-developer").one()
            self.app.config.update(MAIL_BACKEND="smtp", MAIL_DEFAULT_SENDER="platform@example.com")
            with patch("app.redis_client.is_available", return_value=True), \
                 patch("app.worker.celery_app.control.ping", return_value=[]), \
                 patch("app.worker.celery_app.send_task") as queued, \
                 patch("app.modules.auth.service.send_account_status_email", return_value=(True, "sent")) as direct:
                success, _ = dispatch_account_status_email(user, "disable")

        self.assertTrue(success)
        queued.assert_not_called()
        direct.assert_called_once()

    def test_service_configuration_edit_requires_permission_and_validates_input(self):
        from app.modules.applications.service import find_application, save_application

        path = "/applications/alpha-app/services/web/edit"
        owner = self.client_for("owner")
        viewer = self.client_for("viewer")
        self.assertEqual(viewer.get(path).status_code, 403)
        self.assertEqual(viewer.post(path, data={"csrf_token": self.csrf(viewer)}).status_code, 403)
        self.assertNotIn("Cấu hình dịch vụ", viewer.get("/applications").get_data(as_text=True))
        self.assertIn("Cấu hình dịch vụ", owner.get("/applications").get_data(as_text=True))
        self.assertEqual(owner.get(path).status_code, 200)

        with self.app.app_context():
            application = find_application("alpha-app")
            application["services"][0]["env"] = [{"name": "DB_PASSWORD", "value": "private-value"}]
            application["services"][0]["secret_refs"] = [{"name": "API_TOKEN", "key": "API_TOKEN"}]
            save_application(application)
        page = owner.get(path)
        self.assertNotIn(b"private-value", page.data)

        valid = {
            "csrf_token": self.csrf(owner),
            "container_port": "8080", "cpu_request": "100m", "cpu_limit": "500m",
            "memory_request": "128Mi", "memory_limit": "512Mi",
            "probe_mode": "http", "health_path": "/health", "env": "APP_ENV=production",
        }
        response = owner.post(path, data=valid)
        self.assertEqual(response.status_code, 302)
        with self.app.app_context():
            service = find_application("alpha-app")["services"][0]
            self.assertEqual(service["container_port"], 8080)
            self.assertEqual(service["readinessProbe"]["port"], 8080)
            self.assertEqual(service["env"], [
                {"name": "APP_ENV", "value": "production"},
                {"name": "DB_PASSWORD", "value": "***"},
            ])
            self.assertEqual(service["secret_refs"], [{"name": "API_TOKEN", "key": "API_TOKEN"}])
            from app.modules.deployments.manifest import build_manifest

            manifest = build_manifest(find_application("alpha-app"))
            self.assertIn("containerPort: 8080", manifest)
            self.assertIn("targetPort: 8080", manifest)
            self.assertIn("path: \"/health\"", manifest)
            self.assertIn("port: 8080", manifest)

        for invalid in (
            dict(valid, container_port="70000"),
            dict(valid, cpu_request="600m"),
            dict(valid, env="API_TOKEN=must-use-secret"),
            dict(valid, probe_mode="http", health_path="health"),
        ):
            self.assertEqual(owner.post(path, data=invalid).status_code, 302)
        with self.app.app_context():
            self.assertEqual(find_application("alpha-app")["services"][0]["container_port"], 8080)

    def test_permission_matrix_and_different_role_per_project(self):
        from app.db import db
        from app.models import User
        from app.modules.authorization.service import (
            APPLICATION_CREATE, APPLICATION_READ, AUDIT_READ,
            DEPLOYMENT_EXECUTE, MEMBER_MANAGE, SERVICE_SCALE, has_permission,
        )

        with self.app.app_context():
            users = {user.username.removeprefix("rbac-"): user for user in User.query.filter(
                User.username.in_(("rbac-owner", "rbac-developer", "rbac-operator", "rbac-viewer", "rbac-auditor"))
            )}
            self.assertTrue(has_permission(users["owner"], MEMBER_MANAGE, self.project_id))
            self.assertTrue(has_permission(users["developer"], APPLICATION_CREATE, self.project_id))
            self.assertFalse(has_permission(users["developer"], MEMBER_MANAGE, self.project_id))
            self.assertTrue(has_permission(users["operator"], DEPLOYMENT_EXECUTE, self.project_id))
            self.assertTrue(has_permission(users["operator"], SERVICE_SCALE, self.project_id))
            self.assertFalse(has_permission(users["operator"], APPLICATION_CREATE, self.project_id))
            self.assertTrue(has_permission(users["operator"], APPLICATION_READ, self.beta_id))
            self.assertFalse(has_permission(users["operator"], SERVICE_SCALE, self.beta_id))
            self.assertTrue(has_permission(users["auditor"], AUDIT_READ, self.project_id))
            self.assertFalse(has_permission(users["viewer"], AUDIT_READ, self.project_id))

    def test_platform_admin_can_inspect_but_cannot_mutate_project_or_application(self):
        from app.db import db
        from app.models import Project, User
        from app.modules.authorization.service import (
            APPLICATION_CREATE, APPLICATION_DELETE, APPLICATION_READ, APPLICATION_UPDATE,
            DEPLOYMENT_EXECUTE, DEPLOYMENT_ROLLBACK, MEMBER_MANAGE,
            PROJECT_MANAGE, QUOTA_MANAGE, SERVICE_SCALE, has_permission, permission_keys,
        )
        from app.modules.projects.service import can_manage_project

        with self.app.app_context():
            admin = User.query.filter_by(role="Admin").first()
            project = db.session.get(Project, self.project_id)
            self.assertFalse(can_manage_project(admin, project))
            self.assertTrue(has_permission(admin, APPLICATION_CREATE, project.id))
            self.assertTrue(has_permission(admin, APPLICATION_READ, project.id))
            self.assertTrue(has_permission(admin, DEPLOYMENT_EXECUTE, project.id))
            self.assertTrue(has_permission(admin, QUOTA_MANAGE, project.id))
            for permission in (
                APPLICATION_DELETE, APPLICATION_UPDATE,
                DEPLOYMENT_ROLLBACK, SERVICE_SCALE, PROJECT_MANAGE, MEMBER_MANAGE,
            ):
                self.assertFalse(has_permission(admin, permission, project.id), permission)
                self.assertNotIn(permission, permission_keys(admin, project.id))

        client = self.client_for("admin")
        csrf = self.csrf(client)
        application_list = client.get("/applications")
        self.assertIn("Người tạo: rbac-owner", application_list.get_data(as_text=True))
        self.assertIn("+ Tạo ứng dụng", application_list.get_data(as_text=True))
        self.assertIn("Triển khai</button>", application_list.get_data(as_text=True))
        self.assertEqual(client.get("/applications/new").status_code, 200)
        with patch("app.modules.projects.routes.load_audit_logs", return_value=[{
            "action": "PROJECT_CREATE",
            "result": "SUCCESS",
            "user": "rbac-owner",
            "metadata": {"project_id": self.project_id},
        }]):
            self.assertIn(
                "Người tạo: rbac-owner",
                client.get("/projects").get_data(as_text=True),
            )
        project_list = client.get("/projects").get_data(as_text=True)
        self.assertIn("+ Tạo dự án", project_list)
        self.assertEqual(client.get("/projects/new").status_code, 200)
        created = client.post("/projects/new", data={
            "csrf_token": csrf,
            "name": "Admin Created Project",
            "description": "",
            "owner_user_id": str(self.owner_id),
        })
        self.assertEqual(created.status_code, 302)
        with self.app.app_context():
            admin_created_project = Project.query.filter_by(slug="admin-created-project").one()
            self.assertEqual(admin_created_project.owner_user_id, self.owner_id)
            admin_id = User.query.filter_by(role="Admin").first().id
        rejected = client.post("/projects/new", data={
            "csrf_token": csrf,
            "name": "Admin Without Developer",
            "owner_user_id": str(admin_id),
        })
        self.assertEqual(rejected.status_code, 409)
        with client.session_transaction() as session:
            session["active_project_id"] = self.project_id
        project_page = client.get(f"/projects/{self.project_id}")
        self.assertEqual(project_page.status_code, 200)
        self.assertNotIn("Thêm thành viên hiện có", project_page.get_data(as_text=True))
        self.assertNotIn("Chuyển quyền chủ dự án", project_page.get_data(as_text=True))
        added = client.post(f"/projects/{self.project_id}/members", data={
            "csrf_token": csrf,
            "identity": "rbac-viewer",
            "role": "developer",
        })
        self.assertEqual(added.status_code, 403)
        application_page = client.get("/applications/alpha-app")
        self.assertEqual(application_page.status_code, 200)
        self.assertIn("Chạy Pipeline</button>", application_page.get_data(as_text=True))
        self.assertEqual(client.get(f"/projects/{self.project_id}/tokens").status_code, 403)
        for path, data in (
            ("/applications/alpha-app/delete", {}),
            ("/applications/alpha-app/scale", {"replicas": "2"}),
            (f"/projects/{self.project_id}/transfer-ownership", {
                "membership_id": str(self.memberships["developer"]),
                "password": "admin123",
            }),
        ):
            with self.subTest(path=path):
                self.assertEqual(client.post(path, data={"csrf_token": csrf, **data}).status_code, 403)
        self.assertEqual(client.post(
            f"/projects/{self.project_id}/members/{self.memberships['developer']}/role",
            data={"csrf_token": csrf, "role": "viewer"},
        ).status_code, 403)
        self.assertEqual(client.post(
            f"/projects/{self.project_id}/members/{self.memberships['developer']}/status",
            data={"csrf_token": csrf, "status": "Disabled"},
        ).status_code, 403)
        self.assertEqual(client.post(
            f"/projects/{self.project_id}/members/{self.memberships['developer']}/remove",
            data={"csrf_token": csrf},
        ).status_code, 403)
        with patch("app.ui.routes.trigger_pipeline", return_value={"id": "admin-deploy"}) as trigger:
            self.assertEqual(client.post(
                "/applications/alpha-app/deploy", data={"csrf_token": csrf}
            ).status_code, 302)
            trigger.assert_called_once()
        with patch("app.modules.pipeline.engine.trigger_pipeline", return_value={"id": "admin-api-deploy"}):
            self.assertEqual(client.post(
                "/api/v1/applications/alpha-app/pipeline",
                headers={"X-CSRF-Token": csrf},
            ).status_code, 202)

    def test_application_scale_and_rollback_shortcuts_follow_project_permissions(self):
        operator_page = self.client_for("operator").get("/applications")
        self.assertEqual(operator_page.status_code, 200)
        operator_html = operator_page.get_data(as_text=True)
        self.assertIn('/applications/alpha-app#services">Scale</a>', operator_html)
        self.assertIn('/applications/alpha-app/deployment-history">Rollback</a>', operator_html)

        admin_page = self.client_for("admin").get("/applications")
        self.assertEqual(admin_page.status_code, 200)
        admin_html = admin_page.get_data(as_text=True)
        self.assertNotIn('/applications/alpha-app#services">Scale</a>', admin_html)
        self.assertNotIn('/applications/alpha-app/deployment-history">Rollback</a>', admin_html)
        self.assertIn('disabled title="Tài khoản hiện tại không có quyền Scale', admin_html)
        self.assertIn('disabled title="Tài khoản hiện tại không có quyền Rollback', admin_html)

        with patch("app.ui.routes.get_application_status", return_value={}), \
             patch("app.ui.routes.get_prometheus_app_metrics", return_value=[{}]), \
             patch("app.modules.networking.service.application_network_status", return_value={}):
            detail = self.client_for("operator").get("/applications/alpha-app")
            admin_detail = self.client_for("admin").get("/applications/alpha-app")
        self.assertEqual(detail.status_code, 200)
        detail_html = detail.get_data(as_text=True)
        self.assertIn('href="#services">Scale</a>', detail_html)
        self.assertIn('href="/applications/alpha-app/deployment-history">Rollback</a>', detail_html)
        self.assertNotIn('id="deployments"', detail_html)
        self.assertNotIn('id="activity"', detail_html)
        self.assertNotIn('<h5 class="mb-3">Lịch sử triển khai</h5>', detail_html)
        history = self.client_for("operator").get("/applications/alpha-app/deployment-history")
        self.assertEqual(history.status_code, 200)
        self.assertIn('Rollback khả dụng khi', history.get_data(as_text=True))
        self.assertEqual(admin_detail.status_code, 200)
        self.assertIn('Nút bị khóa vì tài khoản hiện tại', admin_detail.get_data(as_text=True))

    def test_application_activity_history_is_separate_and_filterable(self):
        from app.modules.applications.service import save_application, find_application

        application_data = find_application("alpha-app")
        application_data["activity_logs"] = [
            {"type": "SCALE", "status": "Done", "time": "2026-09-18 12:00", "message": "Đã tăng bản sao"},
            {"type": "DEPLOY", "status": "Failed", "time": "2026-09-18 11:00", "message": "Triển khai lỗi"},
        ]
        save_application(application_data)

        client = self.client_for("developer")
        page = client.get("/applications/alpha-app/activity-history?status=Failed")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Triển khai lỗi".encode(), page.data)
        self.assertNotIn("Đã tăng bản sao".encode(), page.data)
        self.assertEqual(
            self.client_for("viewer").get("/applications/alpha-app/activity-history").status_code,
            200,
        )

    def test_platform_admin_can_scale_and_rollback_only_owned_project(self):
        from app.delivery_store import replace_applications
        from app.models import Project, User
        from app.modules.authorization.service import (
            APPLICATION_UPDATE, DEPLOYMENT_ROLLBACK, MEMBER_MANAGE, SERVICE_SCALE,
            has_permission, permission_keys,
        )

        with self.app.app_context():
            admin = User.query.filter_by(role="Admin").one()
            own_project = Project.query.filter_by(owner_user_id=admin.id).first()
            self.assertIsNotNone(own_project)
            own_project_id = own_project.id
            for permission in (APPLICATION_UPDATE, SERVICE_SCALE, DEPLOYMENT_ROLLBACK, MEMBER_MANAGE):
                self.assertTrue(has_permission(admin, permission, own_project_id))
                self.assertIn(permission, permission_keys(admin, own_project_id))
                self.assertFalse(has_permission(admin, permission, self.project_id))
                self.assertNotIn(permission, permission_keys(admin, self.project_id))

        owned_app = application(own_project_id)
        owned_app["id"] = "admin-owned-app"
        owned_app["name"] = "admin-owned-app"
        replace_applications([application(self.project_id), owned_app])
        client = self.client_for("admin")
        with client.session_transaction() as session:
            session["active_project_id"] = own_project_id
        page = client.get("/applications").get_data(as_text=True)
        self.assertIn('/applications/admin-owned-app#services">Scale</a>', page)
        self.assertIn('/applications/admin-owned-app/deployment-history">Rollback</a>', page)
        self.assertIn("Thêm thành viên hiện có", client.get(f"/projects/{own_project_id}").get_data(as_text=True))
        self.assertIn(
            '/applications/admin-owned-app/services/web/edit',
            client.get('/applications/admin-owned-app').get_data(as_text=True),
        )
        self.assertEqual(
            client.get('/applications/admin-owned-app/services/web/edit').status_code, 200
        )

        csrf = self.csrf(client)
        self.assertEqual(client.post("/applications/admin-owned-app/scale", data={
            "csrf_token": csrf, "service": "web", "replicas": "invalid",
        }).status_code, 302)
        with patch("app.ui.routes.rollback_application", return_value=(False, "test", None)):
            self.assertEqual(client.post(
                "/applications/admin-owned-app/deployments/test/rollback",
                data={"csrf_token": csrf},
            ).status_code, 302)

        with client.session_transaction() as session:
            session["active_project_id"] = self.project_id
        self.assertEqual(client.post("/applications/alpha-app/scale", data={
            "csrf_token": csrf, "service": "web", "replicas": "invalid",
        }).status_code, 403)
        self.assertEqual(client.post(
            "/applications/alpha-app/deployments/test/rollback",
            data={"csrf_token": csrf},
        ).status_code, 403)
        self.assertEqual(client.get('/applications/alpha-app/services/web/edit').status_code, 403)

    def test_admin_disables_account_without_changing_password(self):
        from datetime import timedelta

        from app.db import db
        from app.models import ApiToken, PasswordResetToken, User
        from app.modules.auth.service import utcnow

        with self.app.app_context():
            user = User.query.filter_by(username="rbac-developer").one()
            user.email_verified_at = utcnow()
            old_session_identity = user.fs_uniquifier
            old_password_hash = user.password_hash
            db.session.add(ApiToken(
                name="test token", token_prefix="accountdisable",
                token_hash="a" * 64, user_id=user.id,
                project_id=self.project_id, scopes_json='["application:read"]',
                expires_at=utcnow() + timedelta(days=1),
            ))
            db.session.add(PasswordResetToken(
                user_id=user.id, token_hash="b" * 64,
                expires_at=utcnow() + timedelta(hours=1),
            ))
            db.session.commit()
            user_id = user.id

        admin = self.client_for("admin")
        csrf = self.csrf(admin)
        html = admin.get("/admin/users").get_data(as_text=True)
        self.assertIn("Vô hiệu hóa", html)
        self.assertNotIn("Reset MK", html)
        self.assertEqual(admin.post(f"/admin/users/{user_id}/reset", data={
            "csrf_token": csrf,
        }).status_code, 404)
        self.assertEqual(admin.post(f"/admin/users/{user_id}/status", data={
            "csrf_token": csrf, "action": "disable",
        }).status_code, 302)
        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertEqual(user.status, User.STATUS_DISABLED)
            self.assertFalse(user.active)
            self.assertEqual(user.password_hash, old_password_hash)
            self.assertNotEqual(user.fs_uniquifier, old_session_identity)
            self.assertIsNotNone(ApiToken.query.filter_by(user_id=user_id).one().revoked_at)
            self.assertIsNotNone(PasswordResetToken.query.filter_by(user_id=user_id).one().used_at)
        old_session_response = self.client_for("developer").get("/projects")
        self.assertEqual(old_session_response.status_code, 302)
        self.assertIn("/auth/login", old_session_response.location)

        self.assertEqual(admin.post(f"/admin/users/{user_id}/status", data={
            "csrf_token": csrf, "action": "enable",
        }).status_code, 302)
        with self.app.app_context():
            user = db.session.get(User, user_id)
            self.assertEqual(user.status, User.STATUS_ACTIVE)
            self.assertTrue(user.active)
            self.assertEqual(user.password_hash, old_password_hash)
            self.assertIsNotNone(ApiToken.query.filter_by(user_id=user_id).one().revoked_at)

        with self.app.app_context():
            other_admin_id = User.query.filter_by(role="Admin").one().id
        self.assertEqual(admin.post(f"/admin/users/{other_admin_id}/status", data={
            "csrf_token": csrf, "action": "disable",
        }).status_code, 403)

    def test_reactivating_unverified_account_requires_email_verification(self):
        from app.db import db
        from app.models import User

        with self.app.app_context():
            pending = User(
                username="rbac-pending", email="rbac-pending@example.com",
                role="Developer", status=User.STATUS_PENDING,
            )
            pending.set_password("password-123")
            db.session.add(pending)
            db.session.commit()
            pending_id = pending.id
        admin = self.client_for("admin")
        csrf = self.csrf(admin)
        for action in ("disable", "enable"):
            self.assertEqual(admin.post(f"/admin/users/{pending_id}/status", data={
                "csrf_token": csrf, "action": action,
            }).status_code, 302)
        with self.app.app_context():
            pending = db.session.get(User, pending_id)
            self.assertEqual(pending.status, User.STATUS_PENDING)
            self.assertFalse(pending.active)

    def test_operator_can_scale_but_cannot_delete_or_manage_members(self):
        client = self.client_for("operator")
        csrf = self.csrf(client)
        with patch("app.ui.routes.scale_application", return_value=(True, "scaled")):
            scaled = client.post(
                "/applications/alpha-app/scale",
                data={"csrf_token": csrf, "replicas": "2"},
            )
        self.assertEqual(scaled.status_code, 302)
        denied_delete = client.post(
            "/applications/alpha-app/delete", data={"csrf_token": csrf}
        )
        self.assertEqual(denied_delete.status_code, 403)
        denied_member = client.post(
            f"/projects/{self.project_id}/members",
            data={"csrf_token": csrf, "identity": "rbac-viewer", "role": "viewer"},
        )
        self.assertEqual(denied_member.status_code, 403)

    def test_scale_rejects_invalid_or_excessive_replica_values(self):
        client = self.client_for("operator")
        csrf = self.csrf(client)
        for value in ("invalid", "-1", "101"):
            with self.subTest(value=value), patch(
                "app.ui.routes.scale_application"
            ) as scale:
                response = client.post(
                    "/applications/alpha-app/scale",
                    data={"csrf_token": csrf, "replicas": value},
                )
                self.assertEqual(response.status_code, 302)
                scale.assert_not_called()

    def test_viewer_cannot_bypass_permission_through_api(self):
        client = self.client_for("viewer")
        projects = client.get("/api/v1/projects").get_json()["data"]
        alpha = next(item for item in projects if item["id"] == self.project_id)
        self.assertEqual(alpha["my_role"], "Viewer")
        self.assertIn("application:read", alpha["permissions"])
        self.assertNotIn("deployment:execute", alpha["permissions"])
        readable = client.get("/api/v1/applications/alpha-app")
        self.assertEqual(readable.status_code, 200)
        denied = client.post(
            "/api/v1/applications/alpha-app/pipeline",
            headers={"X-CSRF-Token": self.csrf(client)},
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.get_json()["error"]["code"], "FORBIDDEN")

    def test_owner_changes_member_role_and_owner_cannot_be_demoted(self):
        client = self.client_for("owner")
        csrf = self.csrf(client)
        changed = client.post(
            f"/projects/{self.project_id}/members/{self.memberships['developer']}/role",
            data={"csrf_token": csrf, "role": "viewer"},
        )
        self.assertEqual(changed.status_code, 302)
        blocked = client.post(
            f"/projects/{self.project_id}/members/{self.memberships['owner']}/role",
            data={"csrf_token": csrf, "role": "viewer"},
        )
        self.assertEqual(blocked.status_code, 302)
        from app.db import db
        from app.models import ProjectMembership
        with self.app.app_context():
            developer = db.session.get(ProjectMembership, self.memberships["developer"])
            owner = db.session.get(ProjectMembership, self.memberships["owner"])
            self.assertEqual(developer.role.key, "viewer")
            self.assertEqual(owner.role.key, "project_admin")

    def test_member_role_options_are_only_developer_and_viewer(self):
        from app.db import db
        from app.models import ProjectMembership
        from app.modules.authorization.service import role_options

        with self.app.app_context():
            self.assertEqual(
                [role.key for role in role_options()],
                ["developer", "viewer"],
            )

        client = self.client_for("owner")
        rejected = client.post(
            f"/projects/{self.project_id}/members/{self.memberships['viewer']}/role",
            data={"csrf_token": self.csrf(client), "role": "operator"},
        )
        self.assertEqual(rejected.status_code, 302)
        with self.app.app_context():
            membership = db.session.get(
                ProjectMembership, self.memberships["viewer"]
            )
            self.assertEqual(membership.role.key, "viewer")

    def test_legacy_project_admin_membership_does_not_create_second_owner(self):
        from app.db import db
        from app.models import ProjectMembership, RBACRole

        with self.app.app_context():
            membership = db.session.get(
                ProjectMembership, self.memberships["developer"]
            )
            membership.role = RBACRole.query.filter_by(key="project_admin").one()
            db.session.commit()

        client = self.client_for("developer")
        response = client.post(
            f"/projects/{self.project_id}/members/{self.memberships['viewer']}/role",
            data={"csrf_token": self.csrf(client), "role": "developer"},
        )
        self.assertEqual(response.status_code, 403)

    def test_owner_transfer_requires_password_and_is_atomic(self):
        from app.db import db
        from app.models import Project, ProjectMembership
        from app.modules.authorization.service import MEMBER_MANAGE, has_permission

        client = self.client_for("owner")
        csrf = self.csrf(client)
        endpoint = f"/projects/{self.project_id}/transfer-ownership"
        denied = client.post(
            endpoint,
            data={
                "csrf_token": csrf,
                "membership_id": self.memberships["developer"],
                "password": "wrong-password",
            },
        )
        self.assertEqual(denied.status_code, 302)
        with self.app.app_context():
            project = db.session.get(Project, self.project_id)
            self.assertEqual(
                project.owner_user_id,
                db.session.get(ProjectMembership, self.memberships["owner"]).user_id,
            )

        transferred = client.post(
            endpoint,
            data={
                "csrf_token": csrf,
                "membership_id": self.memberships["developer"],
                "password": "password-123",
            },
        )
        self.assertEqual(transferred.status_code, 302)
        with self.app.app_context():
            project = db.session.get(Project, self.project_id)
            old_owner = db.session.get(
                ProjectMembership, self.memberships["owner"]
            )
            new_owner = db.session.get(
                ProjectMembership, self.memberships["developer"]
            )
            self.assertEqual(project.owner_user_id, new_owner.user_id)
            self.assertEqual(new_owner.role.key, "project_admin")
            self.assertEqual(old_owner.role.key, "developer")
            self.assertFalse(has_permission(old_owner.user, MEMBER_MANAGE, project.id))
            self.assertTrue(has_permission(new_owner.user, MEMBER_MANAGE, project.id))

    def test_auditor_reads_only_current_project_audit(self):
        from app.delivery_store import replace_audit_logs

        replace_audit_logs([
            {"id": "alpha-event", "action": "alpha-event", "created_at": "2026-09-18 01:00:00", "metadata": {"project_id": self.project_id}},
            {"id": "beta-event", "action": "beta-event", "created_at": "2026-09-18 02:00:00", "metadata": {"project_id": self.beta_id}},
        ])
        from app.modules.audit.service import record_audit
        with self.app.app_context():
            generated = record_audit(
                "PIPELINE_TRIGGER", "alpha-app", "SUCCESS", "project scoped"
            )
            self.assertEqual(generated["metadata"]["project_id"], self.project_id)
        client = self.client_for("auditor")
        page = client.get("/audit")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"alpha-event", page.data)
        self.assertIn(b"PIPELINE_TRIGGER", page.data)
        self.assertNotIn(b"beta-event", page.data)

    def test_audit_filters_and_server_pagination_keep_project_scope(self):
        from app.delivery_store import replace_audit_logs

        records = [
            {"id": f"alpha-{index}", "action": "DEPLOY", "user": "alice",
             "result": "SUCCESS", "target": f"target-{index}",
             "created_at": f"2026-09-18 00:{index:02d}:00",
             "metadata": {"project_id": self.project_id}}
            for index in range(25)
        ]
        records.extend([
            {"id": "alpha-failed", "action": "DEPLOY", "user": "bob",
             "result": "FAILED", "target": "failed-target",
             "created_at": "2026-09-18 01:00:00", "metadata": {"project_id": self.project_id}},
            {"id": "beta-secret", "action": "DEPLOY", "user": "alice",
             "result": "SUCCESS", "target": "secret-target",
             "created_at": "2026-09-18 02:00:00", "metadata": {"project_id": self.beta_id}},
        ])
        replace_audit_logs(records)
        client = self.client_for("auditor")
        first = client.get("/audit?status=SUCCESS&actor=alice&date_from=2026-09-18")
        self.assertEqual(first.status_code, 200)
        self.assertIn(b"target-24", first.data)
        self.assertNotIn(b"target-0<", first.data)
        self.assertNotIn(b"failed-target", first.data)
        self.assertNotIn(b"secret-target", first.data)
        second = client.get("/audit?status=SUCCESS&actor=alice&page=2")
        self.assertIn(b"target-0<", second.data)
        self.assertNotIn(b"target-24", second.data)

    def test_job_and_pipeline_filters(self):
        from app.delivery_store import replace_applications, replace_jobs, upsert_pipeline_run

        beta_app = application(self.beta_id)
        beta_app["id"] = "beta-app"
        beta_app["name"] = "beta-app"
        replace_applications([application(self.project_id), beta_app])

        replace_jobs([
            {"id": "job-success", "title": "SSH success marker", "status": "Success",
             "type": "SSH", "target": "server", "actor": "rbac-operator",
             "actor_id": self.owner_id, "created_at": "2026-09-18 08:00:00",
             "metadata": {}},
            {"id": "job-failed", "title": "SSH failed marker", "status": "Failed",
             "type": "SSH", "target": "server", "actor": "rbac-operator",
             "actor_id": self.owner_id, "created_at": "2026-09-18 09:00:00",
             "metadata": {}},
        ])
        for status in ("Success", "Failed"):
            upsert_pipeline_run({
                "id": f"run-{status.lower()}", "application_id": "alpha-app",
                "application_name": "alpha-app", "status": status,
                "actor": "rbac-operator", "created_at": "2026-09-18 10:00:00",
                "updated_at": "2026-09-18 10:01:00",
                "stages": [{"name": "BUILD", "status": "Done" if status == "Success" else "Failed"}],
            })
        upsert_pipeline_run({
            "id": "run-beta-secret", "application_id": "beta-app",
            "application_name": "beta-app", "status": "Failed",
            "actor": "rbac-operator", "created_at": "2026-09-18 11:00:00",
            "updated_at": "2026-09-18 11:01:00", "stages": [],
        })
        client = self.client_for("admin")
        jobs = client.get("/jobs?status=Failed&actor=rbac-operator&job_type=SSH")
        self.assertEqual(jobs.status_code, 200)
        self.assertIn(b"SSH failed marker", jobs.data)
        self.assertNotIn(b"SSH success marker", jobs.data)
        pipeline = client.get(f"/cicd?project_id={self.project_id}&status=Failed&actor=rbac-operator")
        self.assertEqual(pipeline.status_code, 200)
        self.assertIn(b"run-failed", pipeline.data)
        self.assertNotIn(b"run-success", pipeline.data)
        self.assertNotIn(b"run-beta-secret", pipeline.data)
        self.assertIn("Tạo image", pipeline.get_data(as_text=True))
        self.assertNotIn("BUILD stage", pipeline.get_data(as_text=True))
        operator = self.client_for("operator")
        forged_project = operator.get(f"/cicd?project_id={self.beta_id}&status=Failed")
        self.assertIn(b"run-failed", forged_project.data)
        self.assertNotIn(b"run-beta-secret", forged_project.data)


if __name__ == "__main__":
    unittest.main()
