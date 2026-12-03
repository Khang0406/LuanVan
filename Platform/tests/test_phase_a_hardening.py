import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


def _test_config(root: Path):
    class TestConfig:
        TESTING = True
        SECRET_KEY = "phase-a-hardening-test"
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{root / 'users.db'}"
        SQLALCHEMY_TRACK_MODIFICATIONS = False

    return TestConfig


class ProductionConfigurationTests(unittest.TestCase):
    def test_production_requires_postgresql(self):
        from app.config import Config

        with patch.object(Config, "PLATFORM_ENV", "production"), \
             patch.object(Config, "SECRET_KEY", "strong-secret"), \
             patch.object(Config, "SESSION_COOKIE_SECURE", True), \
             patch.object(Config, "REMEMBER_COOKIE_SECURE", True), \
             patch.object(Config, "SQLALCHEMY_DATABASE_URI", "sqlite:///unsafe.db"), \
             patch.dict(os.environ, {"REDIS_URL": "redis://localhost:6379/0"}):
            with self.assertRaisesRegex(RuntimeError, "PostgreSQL"):
                Config.validate_production()

    def test_production_requires_redis(self):
        from app.config import Config

        with patch.object(Config, "PLATFORM_ENV", "production"), \
             patch.object(Config, "SECRET_KEY", "strong-secret"), \
             patch.object(Config, "SESSION_COOKIE_SECURE", True), \
             patch.object(Config, "REMEMBER_COOKIE_SECURE", True), \
             patch.object(
                 Config,
                 "SQLALCHEMY_DATABASE_URI",
                 "postgresql+psycopg2://platform:test@db/platform",
             ), \
             patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "REDIS_URL"):
                Config.validate_production()


class HttpContractTests(unittest.TestCase):
    def test_api_echoes_request_id_in_header_and_envelope(self):
        from app import create_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            environment = {
                "DELIVERY_DATABASE_PATH": str(root / "delivery.db"),
                "PLATFORM_DATA_DIR": str(root),
            }
            with patch.dict(os.environ, environment):
                client = create_app(_test_config(root)).test_client()
                response = client.get(
                    "/api/v1/health",
                    headers={"X-Request-ID": "acceptance-request-1"},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Request-ID"], "acceptance-request-1")
        self.assertEqual(
            response.get_json()["meta"]["request_id"],
            "acceptance-request-1",
        )

    def test_readiness_fails_when_configured_redis_is_unavailable(self):
        from app import create_app

        with TemporaryDirectory() as directory:
            root = Path(directory)
            environment = {
                "DELIVERY_DATABASE_PATH": str(root / "delivery.db"),
                "PLATFORM_DATA_DIR": str(root),
                "REDIS_URL": "redis://unavailable.invalid:6379/0",
            }
            with patch.dict(os.environ, environment), \
                 patch("app.redis_client.ping", return_value=False):
                client = create_app(_test_config(root)).test_client()
                response = client.get("/readyz")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json()["status"], "not_ready")


class WorkerSafetyConfigurationTests(unittest.TestCase):
    def test_worker_has_bounded_runtime_and_result_retention(self):
        from app.worker import celery_app

        self.assertGreater(celery_app.conf.task_time_limit, 0)
        self.assertGreater(celery_app.conf.task_soft_time_limit, 0)
        self.assertGreaterEqual(
            celery_app.conf.task_time_limit,
            celery_app.conf.task_soft_time_limit,
        )
        self.assertGreater(celery_app.conf.result_expires, 0)


class DeploymentStateSafetyTests(unittest.TestCase):
    def test_partial_scale_failure_only_persists_successful_service(self):
        from app.modules.deployments.kubectl import scale_application

        application = {
            "id": "scale-app",
            "name": "Scale app",
            "namespace": "scale-app",
            "services": [
                {"name": "web", "replicas": 1},
                {"name": "worker", "replicas": 1},
            ],
        }
        with patch(
            "app.modules.deployments.kubectl.run_kubectl",
            side_effect=[(True, "web scaled"), (False, "worker failed")],
        ), patch("app.modules.deployments.kubectl.save_application"), patch(
            "app.modules.deployments.kubectl.add_activity"
        ):
            success, _output = scale_application(application, 3)

        self.assertFalse(success)
        self.assertEqual(application["services"][0]["replicas"], 3)
        self.assertEqual(application["services"][1]["replicas"], 1)

    def test_scale_service_rejects_negative_replica(self):
        from app.modules.deployments.kubectl import scale_application

        success, message = scale_application(
            {"id": "scale-app", "namespace": "scale-app", "services": []}, -1
        )
        self.assertFalse(success)
        self.assertIn("không âm", message)

    def test_scale_one_service_only_updates_selected_deployment(self):
        from app.modules.deployments.kubectl import scale_application

        application = {
            "id": "scale-app",
            "name": "Scale app",
            "namespace": "scale-app",
            "services": [
                {"name": "web", "replicas": 1},
                {"name": "worker", "replicas": 2},
            ],
        }
        with patch(
            "app.modules.deployments.kubectl.run_kubectl",
            return_value=(True, "deployment.apps/scale-app-web scaled"),
        ) as kubectl, patch(
            "app.modules.deployments.kubectl.save_application"
        ), patch("app.modules.deployments.kubectl.add_activity"):
            success, output = scale_application(
                application, 3, service_name="web"
            )

        self.assertTrue(success)
        self.assertIn("web", output)
        self.assertEqual(application["services"][0]["replicas"], 3)
        self.assertEqual(application["services"][1]["replicas"], 2)
        command = kubectl.call_args.args[0]
        self.assertIn("deployment/scale-app-web", command)
        self.assertNotIn("deployment/scale-app-worker", command)

    def test_manual_scale_is_rejected_when_hpa_controls_service(self):
        from app.modules.deployments.kubectl import scale_application

        application = {
            "id": "scale-app",
            "namespace": "scale-app",
            "services": [{"name": "web", "replicas": 2, "autoscaling": True}],
        }
        with patch("app.modules.deployments.kubectl.run_kubectl") as kubectl:
            success, output = scale_application(
                application, 3, service_name="web"
            )

        self.assertFalse(success)
        self.assertIn("HPA", output)
        kubectl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
