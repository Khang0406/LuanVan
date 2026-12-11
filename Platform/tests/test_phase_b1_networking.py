import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import yaml
from sqlalchemy.exc import IntegrityError
from werkzeug.datastructures import MultiDict

from app import create_app
from app.db import db
from app.models import ApplicationRoute, Project, User
from app.modules.deployments.manifest import build_manifest
from app.modules.networking.service import (
    build_ingress,
    normalize_hostname,
    normalize_path,
    application_network_status,
    automatic_hostname,
    validate_custom_domain,
)


class B1TestConfig:
    TESTING = True
    SECRET_KEY = "phase-b1-test"
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    WTF_CSRF_ENABLED = False
    KUBERNETES_QUOTA_SYNC_ENABLED = False


class PhaseB1NetworkingTests(unittest.TestCase):
    def test_create_application_with_public_route_in_shared_sqlite_database(self):
        from app.delivery_store import list_applications

        with TemporaryDirectory() as directory:
            database = Path(directory) / "app.db"
            database_url = f"sqlite:///{database.as_posix()}"

            class SharedSQLiteConfig(B1TestConfig):
                SQLALCHEMY_DATABASE_URI = database_url

            with patch.dict(os.environ, {
                "DATABASE_URL": database_url,
                "DELIVERY_DATABASE_PATH": str(database),
                "PLATFORM_DATA_DIR": directory,
                "CLUSTER_PUBLIC_IP": "35.197.137.78",
            }):
                app = create_app(SharedSQLiteConfig)
                with app.app_context():
                    admin = User.query.filter_by(role="Admin").first()
                    project = Project.query.filter_by(slug="default-project").one()
                    user_session, project_id = admin.fs_uniquifier, project.id

                client = app.test_client()
                with client.session_transaction() as browser_session:
                    browser_session["_user_id"] = user_session
                    browser_session["_fresh"] = True
                    browser_session["active_project_id"] = project_id

                self.assertEqual(client.get("/applications/new").status_code, 200)
                with client.session_transaction() as browser_session:
                    csrf_token = browser_session["_csrf_token"]
                response = client.post("/applications/new", data=MultiDict([
                    ("csrf_token", csrf_token),
                    ("name", "shared-sqlite-web"),
                    ("owner", "team"),
                    ("github_url", "https://github.com/example/web.git"),
                    ("service_names", "web"),
                    ("service_ports", "80"),
                    ("service_publics", "on"),
                    ("service_auto_routes", "on"),
                ]))
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.location.endswith("/applications/shared-sqlite-web"))

                with app.app_context():
                    created = next(item for item in list_applications() if item["id"] == "shared-sqlite-web")
                    route = ApplicationRoute.query.filter_by(application_id=created["id"]).one()
                    self.assertEqual(route.project_id, project_id)
                    self.assertEqual(route.hostname, "shared-sqlite-web-web.35-197-137-78.nip.io")
                    self.assertEqual(created["services"][0]["ingress"]["host"], route.hostname)

    def test_hostname_and_path_are_normalized(self):
        self.assertEqual(normalize_hostname(" App.Example.COM. "), "app.example.com")
        self.assertEqual(normalize_path("api/v1/"), "/api/v1")
        with self.assertRaises(ValueError):
            normalize_hostname("https://app.example.com/path")
        with self.assertRaises(ValueError):
            normalize_hostname("*.example.com")
        with self.assertRaises(ValueError):
            normalize_path("/api//v1")

    @patch("app.modules.networking.service.subprocess.run")
    def test_automatic_hostname_uses_cluster_public_ip(self, run_command):
        run_command.return_value = SimpleNamespace(
            stdout="https://35.197.137.78:6443", returncode=0
        )
        self.assertEqual(
            automatic_hostname("cict", "web"),
            "cict-web.35-197-137-78.nip.io",
        )

    def test_reserved_example_domain_is_rejected_before_deploy(self):
        with self.assertRaisesRegex(ValueError, "minh họa"):
            validate_custom_domain("map.example.com")

    def test_manifest_generates_traefik_ingress_and_tls(self):
        application = {
            "id": "catalog",
            "namespace": "project-1-default",
            "services": [{
                "name": "api",
                "image": "nginx:alpine",
                "container_port": 8080,
                "replicas": 1,
                "workload_type": "web",
                "public": True,
                "service_type": "ClusterIP",
                "ingress": build_ingress("api.example.com", "/v1", True),
            }],
        }
        documents = list(yaml.safe_load_all(build_manifest(application)))
        ingress = next(item for item in documents if item["kind"] == "Ingress")
        middleware = next(
            item for item in documents if item["kind"] == "Middleware"
        )
        self.assertEqual(ingress["spec"]["ingressClassName"], "traefik")
        self.assertEqual(
            ingress["metadata"]["annotations"]["cert-manager.io/cluster-issuer"],
            "letsencrypt-prod",
        )
        self.assertEqual(
            ingress["spec"]["tls"][0]["secretName"], "catalog-api-tls"
        )
        self.assertEqual(
            ingress["spec"]["rules"][0]["http"]["paths"][0]["path"], "/v1"
        )
        self.assertEqual(
            ingress["metadata"]["annotations"][
                "traefik.ingress.kubernetes.io/router.middlewares"
            ],
            "project-1-default-catalog-api-redirect-https@kubernetescrd",
        )
        self.assertEqual(
            middleware["spec"]["redirectScheme"],
            {"scheme": "https", "permanent": True},
        )

    def test_internal_service_does_not_generate_ingress(self):
        application = {
            "id": "private-app",
            "namespace": "project-1-default",
            "services": [{
                "name": "web",
                "image": "nginx:alpine",
                "container_port": 80,
                "replicas": 1,
                "workload_type": "web",
                "public": False,
                "service_type": "ClusterIP",
            }],
        }
        documents = list(yaml.safe_load_all(build_manifest(application)))
        self.assertNotIn("Ingress", {item["kind"] for item in documents})
        self.assertNotIn("Middleware", {item["kind"] for item in documents})

    def test_database_rejects_duplicate_hostname_and_path(self):
        app = create_app(B1TestConfig)
        with app.app_context():
            owner = User(username="owner", email="owner@example.com")
            owner.set_password("StrongPassword123!")
            db.session.add(owner)
            db.session.flush()
            project = Project(
                name="Default", slug="default", owner_user_id=owner.id
            )
            db.session.add(project)
            db.session.flush()
            db.session.add(ApplicationRoute(
                project_id=project.id,
                application_id="first",
                service_name="web",
                hostname="app.example.com",
                path="/",
            ))
            db.session.commit()
            db.session.add(ApplicationRoute(
                project_id=project.id,
                application_id="second",
                service_name="web",
                hostname="app.example.com",
                path="/",
            ))
            with self.assertRaises(IntegrityError):
                db.session.commit()
            db.session.rollback()

    @patch("app.modules.networking.service.subprocess.run")
    @patch("app.modules.deployments.kubectl.run_kubectl")
    def test_dns_mismatch_is_reported_against_cluster_address(
        self, run_kubectl, dns_lookup
    ):
        def kubectl_result(args, **_kwargs):
            if args[:2] == ["get", "ingress"]:
                return True, '{"items": []}'
            if args[:2] == ["get", "certificate"]:
                return True, '{"items": []}'
            return True, "https://35.197.137.78:6443"

        run_kubectl.side_effect = kubectl_result
        dns_lookup.return_value = SimpleNamespace(
            stdout="104.18.1.1 STREAM map.com\n", returncode=0
        )
        application = {
            "id": "map",
            "namespace": "project-map",
            "services": [{
                "name": "web",
                "ingress": build_ingress("map.com", "/", True),
            }],
        }
        status = application_network_status(application)["web"]
        self.assertEqual(status["dns"], "Mismatch")
        self.assertIn("35.197.137.78", status["message"])


if __name__ == "__main__":
    unittest.main()
