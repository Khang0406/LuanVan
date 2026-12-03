import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


class LiveUiDataTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.environment = patch.dict(os.environ, {
            "DELIVERY_DATABASE_PATH": str(self.root / "delivery.db"),
            "PLATFORM_DATA_DIR": str(self.root),
        })
        self.environment.start()

        from app import create_app
        from app.models import User

        class TestConfig:
            TESTING = True
            SECRET_KEY = "live-ui-test"
            SQLALCHEMY_DATABASE_URI = f"sqlite:///{self.root / 'users.db'}"
            SQLALCHEMY_TRACK_MODIFICATIONS = False

        self.app = create_app(TestConfig)
        with self.app.app_context():
            admin_id = User.query.filter_by(username="admin").one().id
        self.client = self.app.test_client()
        with self.client.session_transaction() as session:
            session["_user_id"] = str(admin_id)
            session["_fresh"] = True

    def tearDown(self):
        self.environment.stop()
        self.directory.cleanup()

    def test_deployment_page_uses_real_applications_and_working_links(self):
        applications = [{
            "id": "real-app",
            "name": "real-app",
            "status": "Running",
            "services": [{"name": "web", "replicas": 2}],
            "current_deployment_id": "deployment-real-app-v3",
            "current_commit_sha": "abc123",
            "last_deployed_at": "2026-12-01 10:00:00",
        }]
        with (
            patch("app.ui.routes.get_active_project", return_value=SimpleNamespace(id=1)),
            patch("app.ui.routes.load_accessible_applications", return_value=applications),
        ):
            response = self.client.get("/deployments/detail")

        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("deployment-real-app-v3", html)
        self.assertIn("/applications/real-app#deployments", html)
        self.assertIn("/applications/real-app/logs", html)
        self.assertNotIn("student-portal", html)
        self.assertNotIn("RollingUpdate", html)

    def test_cicd_page_shows_empty_state_instead_of_sample_events(self):
        with (
            patch("app.ui.routes.get_active_project", return_value=SimpleNamespace(id=1)),
            patch("app.ui.routes.load_accessible_applications", return_value=[]),
            patch("app.ui.routes.load_pipeline_runs", return_value=[]),
            patch("app.ui.routes.load_all_pipeline_events", return_value=[]),
            patch("app.ui.routes.registry_credential_status", return_value={
                "configured": False,
                "registry": "",
                "username": "",
            }),
        ):
            response = self.client.get("/cicd")

        html = response.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Chưa có sự kiện pipeline nào.", html)
        self.assertNotIn("GitHub Actions", html)
