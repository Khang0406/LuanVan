"""Acceptance tests for the stabilized GitHub-to-K3s deployment flow."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import yaml
from werkzeug.datastructures import MultiDict

from app.modules.applications.service import _parse_services_from_form
from app.modules.deployments.manifest import build_manifest
from app.modules.pipeline.build import (
    analyze_repository,
    build_docker_image,
    build_from_github,
    detect_node_runtime,
    generate_default_dockerfile,
    validate_node_dockerfile,
)


class RepositoryClassificationTests(unittest.TestCase):
    def test_maven_jar_is_built_inside_docker_when_target_is_missing(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "pom.xml").write_text("<project/>", encoding="utf-8")
            dockerfile = root / "Dockerfile"
            dockerfile.write_text(
                "FROM eclipse-temurin:21-jdk\n"
                "WORKDIR /app\n"
                "COPY target/*.jar app.jar\n",
                encoding="utf-8",
            )
            generated_paths = []

            def inspect_build(args, **_kwargs):
                generated = Path(args[args.index("-f") + 1])
                generated_paths.append(generated)
                content = generated.read_text(encoding="utf-8")
                self.assertIn("RUN mvn -B -DskipTests package", content)
                self.assertIn(
                    "COPY --from=platform-maven-build /platform-build/target/*.jar app.jar",
                    content,
                )
                self.assertEqual(args[-1], str(root))
                return True, "built"

            with patch("app.modules.pipeline.build._docker_available", return_value=True), patch(
                "app.modules.pipeline.build._run_command", side_effect=inspect_build
            ):
                success, output = build_docker_image(
                    root, "example/api:commit", dockerfile, root
                )

            self.assertTrue(success)
            self.assertIn("Maven: tự biên dịch JAR", output)
            self.assertFalse(generated_paths[0].exists())
            self.assertEqual(dockerfile.read_text(encoding="utf-8").splitlines()[-1], "COPY target/*.jar app.jar")

    def test_compose_classifies_web_database_and_redis(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "web").mkdir()
            (root / "web" / "Dockerfile").write_text(
                "FROM nginx:alpine\nEXPOSE 8080\n", encoding="utf-8"
            )
            (root / "compose.yaml").write_text(
                """services:
  web:
    build: ./web
    ports: [\"8080:8080\"]
    depends_on: [db, redis]
  db:
    image: postgres:16-alpine
  redis:
    image: redis:7-alpine
""",
                encoding="utf-8",
            )

            analysis = analyze_repository(root)

        services = {item["name"]: item for item in analysis["services"]}
        self.assertEqual(analysis["analysis_source"], "compose.yaml")
        self.assertEqual(analysis["databases"][0]["engine"], "postgresql")
        self.assertTrue(services["web"]["public"])
        self.assertEqual(services["redis"]["workload_type"], "internal")
        self.assertFalse(services["redis"]["public"])
        self.assertFalse(services["redis"]["build_required"])

    def test_next_latest_uses_node_20_and_production_build(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package.json").write_text(
                '{"scripts":{"build":"next build","start":"next start"},'
                '"dependencies":{"next":"latest"}}',
                encoding="utf-8",
            )

            runtime = detect_node_runtime(root)
            dockerfile = generate_default_dockerfile(
                root,
                {"runtime_profile": "node", "container_port": 3000},
            )
            content = dockerfile.read_text(encoding="utf-8")

        self.assertEqual(runtime["image"], "node:20-alpine")
        self.assertEqual(runtime["source"], "Next.js latest")
        self.assertIn("FROM node:20-alpine AS dependencies", content)
        self.assertIn("RUN npm run build --if-present", content)
        self.assertIn("FROM node:20-alpine AS runner", content)
        self.assertIn("ENV NODE_ENV=production", content)

    def test_node_version_files_and_engines_are_respected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package.json").write_text(
                '{"engines":{"node":">=22.1.0"}}', encoding="utf-8"
            )
            self.assertEqual(detect_node_runtime(root)["image"], "node:22-alpine")

            (root / ".nvmrc").write_text("24\n", encoding="utf-8")
            runtime = detect_node_runtime(root)
            self.assertEqual(runtime["image"], "node:24-alpine")
            self.assertEqual(runtime["source"], ".nvmrc")

    def test_node_engine_floor_can_be_raised_for_next(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package.json").write_text(
                '{"engines":{"node":">=18"},'
                '"dependencies":{"next":"latest"}}',
                encoding="utf-8",
            )

            runtime = detect_node_runtime(root)

        self.assertEqual(runtime["image"], "node:20-alpine")
        self.assertEqual(runtime["minimum"], (20, 9, 0))

    def test_incompatible_next_runtime_fails_before_docker_build(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "package.json").write_text(
                '{"dependencies":{"next":"latest"}}', encoding="utf-8"
            )
            (root / ".nvmrc").write_text("18.20.8\n", encoding="utf-8")
            dockerfile = root / "Dockerfile"
            dockerfile.write_text("FROM node:18-alpine\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "RUNTIME_VERSION_INCOMPATIBLE"):
                validate_node_dockerfile(root, dockerfile)


class DeploymentContractTests(unittest.TestCase):
    @patch(
        "app.modules.networking.service.automatic_hostname",
        return_value="cinema-web.35-197-137-78.nip.io",
    )
    def test_public_path_probes_ports_and_private_redis(self, _hostname):
        form = MultiDict([
            ("name", "Cinema"),
            ("owner", "team"),
            ("runtime_profile", "dockerfile"),
            ("service_names", "web"),
            ("service_names", "redis"),
            ("service_images", ""),
            ("service_images", "redis:7-alpine"),
            ("service_build_required", "on"),
            ("service_build_required", "off"),
            ("service_ports", "8080"),
            ("service_ports", "6379"),
            ("service_replicas", "1"),
            ("service_replicas", "1"),
            ("service_types", "ClusterIP"),
            ("service_types", "ClusterIP"),
            ("service_node_ports", ""),
            ("service_node_ports", ""),
            ("service_envs", ""),
            ("service_envs", ""),
            ("service_commands", ""),
            ("service_commands", ""),
            ("service_args", ""),
            ("service_args", ""),
            ("service_publics", "on"),
            ("service_publics", "on"),
            ("service_workload_types", "web"),
            ("service_workload_types", "web"),
            ("service_runtime_profiles", "dockerfile"),
            ("service_runtime_profiles", "auto"),
            ("service_database_bindings", "off"),
            ("service_database_bindings", "off"),
            ("service_ingress_hosts", ""),
            ("service_ingress_hosts", ""),
            ("service_ingress_paths", "/booking/"),
            ("service_ingress_paths", "/"),
            ("service_ingress_tls", "on"),
            ("service_ingress_tls", "on"),
            ("service_auto_routes", "on"),
            ("service_auto_routes", "on"),
            ("service_build_contexts", "."),
            ("service_build_contexts", "."),
            ("service_dockerfile_paths", "Dockerfile"),
            ("service_dockerfile_paths", "Dockerfile"),
            ("service_probe_modes", "http"),
            ("service_probe_modes", "tcp"),
            ("service_health_paths", "/booking/"),
            ("service_health_paths", "/"),
        ])

        services = _parse_services_from_form(form)
        web, redis = services
        self.assertEqual(web["ingress"]["path"], "/booking")
        self.assertEqual(web["readinessProbe"]["path"], "/booking")
        self.assertEqual(redis["workload_type"], "internal")
        self.assertFalse(redis["public"])
        self.assertNotIn("ingress", redis)

        manifest = build_manifest({
            "id": "cinema", "namespace": "project-cinema", "services": services,
        })
        documents = [item for item in yaml.safe_load_all(manifest) if item]
        ingresses = [item for item in documents if item["kind"] == "Ingress"]
        self.assertEqual(len(ingresses), 1)
        backend = ingresses[0]["spec"]["rules"][0]["http"]["paths"][0]["backend"]
        self.assertEqual(backend["service"]["port"]["number"], 8080)
        redis_service = next(
            item for item in documents
            if item["kind"] == "Service" and item["metadata"]["name"] == "cinema-redis"
        )
        self.assertEqual(redis_service["spec"]["type"], "ClusterIP")
        self.assertEqual(redis_service["spec"]["ports"][0]["targetPort"], 6379)


class PipelineBuildTests(unittest.TestCase):
    def test_prebuilt_internal_image_is_not_rebuilt_or_pushed(self):
        application = {
            "id": "sample",
            "github_url": "https://github.com/example/sample.git",
            "default_branch": "main",
            "runtime_profile": "dockerfile",
            "services": [
                {
                    "name": "web", "build_required": True, "build_context": ".",
                    "dockerfile_path": "Dockerfile", "runtime_profile": "dockerfile",
                    "container_port": 80,
                },
                {
                    "name": "redis", "build_required": False,
                    "image": "redis:7-alpine", "workload_type": "internal",
                    "container_port": 6379,
                },
            ],
        }
        run = {
            "id": "run-12345678", "requested_ref": "",
            "stages": [
                {"name": name, "status": "Waiting", "message": ""}
                for name in ("SOURCE", "BUILD", "TEST", "PUSH", "DEPLOY", "VERIFY")
            ],
        }

        def clone(_url, work_dir, _branch, _ref):
            work_dir.mkdir(parents=True)
            (work_dir / "Dockerfile").write_text(
                "FROM nginx:alpine\n", encoding="utf-8"
            )
            return True, "cloned", "a" * 40

        def update_stage(pipeline, name, status, message):
            stage = next(item for item in pipeline["stages"] if item["name"] == name)
            stage.update(status=status, message=message)

        with TemporaryDirectory() as directory, patch(
            "app.modules.pipeline.build._ensure_build_dir", return_value=Path(directory)
        ), patch(
            "app.modules.pipeline.build.clone_repository", side_effect=clone
        ), patch(
            "app.modules.pipeline.build.scan_source_code", return_value=[]
        ), patch(
            "app.modules.pipeline.build.build_docker_image", return_value=(True, "built")
        ) as build_image, patch(
            "app.modules.pipeline.build.test_docker_image", return_value=(True, "healthy")
        ), patch(
            "app.modules.pipeline.build.push_docker_image", return_value=(True, "digest: sha256:" + "b" * 64)
        ) as push_image, patch(
            "app.modules.pipeline.build._has_valid_registry_credentials", return_value=True
        ), patch(
            "app.modules.pipeline.build._get_registry_config",
            return_value={
                "registry": "docker.io", "username": "u", "password": "p",
                "namespace": "example",
            },
        ), patch(
            "app.modules.pipeline.engine._update_stage", side_effect=update_stage
        ), patch(
            "app.modules.pipeline.engine._save_pipeline_run"
        ), patch(
            "app.modules.applications.service.add_activity"
        ), patch(
            "app.modules.applications.service.save_application"
        ):
            result = build_from_github(application, run)

        self.assertEqual(build_image.call_count, 1)
        self.assertEqual(push_image.call_count, 1)
        self.assertEqual(application["services"][1]["image"], "redis:7-alpine")
        self.assertEqual(result["stages"][1]["status"], "Done")


if __name__ == "__main__":
    unittest.main()
