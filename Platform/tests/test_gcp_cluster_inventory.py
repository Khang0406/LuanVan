"""Tests for dual external/internal addresses in the Ansible K3s workflow."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


def _create_application(root: Path):
    import os
    from app import create_app

    class TestConfig:
        TESTING = True
        SECRET_KEY = "gcp-inventory-test"
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{root / 'app.db'}"
        SQLALCHEMY_TRACK_MODIFICATIONS = False

    with patch.dict(os.environ, {
        "DELIVERY_DATABASE_PATH": str(root / "app.db"),
        "PLATFORM_DATA_DIR": str(root),
    }):
        return create_app(TestConfig)


class GcpClusterInventoryTests(unittest.TestCase):
    def test_external_ip_can_change_without_recreating_k3s_node(self):
        from app.db import db
        from app.models import InfrastructureCluster, User
        from app.modules.servers import service

        with TemporaryDirectory() as directory:
            root = Path(directory)
            app = _create_application(root)
            with app.app_context():
                server = service.add_server({
                    "name": "ubuntu-1", "ip": "35.197.137.78",
                    "internal_ip": "10.148.0.2", "ssh_user": "platform",
                    "ssh_port": "22", "role": "Master", "ssh_key_path": "",
                })
                cluster = InfrastructureCluster(
                    id="cluster-ip-test", name="cluster-ip-test",
                    master_ip=server["ip"], master_internal_ip=server["internal_ip"],
                )
                db.session.add(cluster)
                db.session.get(service.InfrastructureServer, server["id"]).cluster_id = cluster.id
                db.session.commit()
                admin_id = User.query.filter_by(role="Admin").first().fs_uniquifier

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = admin_id
                session["_fresh"] = True
            client.get(f"/servers/{server['id']}")
            with client.session_transaction() as session:
                csrf = session["_csrf_token"]
            response = client.post(f"/servers/{server['id']}/management-ip", data={
                "csrf_token": csrf, "management_ip": "34.142.186.243",
            })
            self.assertEqual(response.status_code, 302)

            with app.app_context():
                updated = service.find_server(server["id"])
                self.assertEqual(updated["ip"], "34.142.186.243")
                self.assertEqual(updated["internal_ip"], "10.148.0.2")
                self.assertEqual(updated["cluster_id"], "cluster-ip-test")
                self.assertEqual(updated["status"], "New")
                self.assertIn("ansible_host=34.142.186.243", service._ansible_inventory_content(updated))
                self.assertEqual(db.session.get(InfrastructureCluster, "cluster-ip-test").master_ip, "34.142.186.243")
            self.assertEqual(client.post(f"/servers/{server['id']}/management-ip", data={
                "csrf_token": csrf, "management_ip": "not-an-ip",
            }).status_code, 302)
            with app.app_context():
                self.assertEqual(service.find_server(server["id"])["ip"], "34.142.186.243")

    def test_server_inventory_persists_external_and_internal_addresses(self):
        from app.modules.servers import service

        with TemporaryDirectory() as directory:
            root = Path(directory)
            app = _create_application(root)
            with app.app_context(), patch.object(service, "DATA_DIR", root), patch.object(
                service, "test_sudo_nopasswd", return_value=(True, "ok")
            ):
                server = service.add_server({
                    "name": "ubuntu-1",
                    "ip": "35.197.137.78",
                    "internal_ip": "10.148.0.2",
                    "ssh_user": "platform",
                    "ssh_port": "22",
                    "role": "Master",
                    "ssh_key_path": "~/.ssh/id_ed25519",
                })

                self.assertEqual(server["ip"], "35.197.137.78")
                self.assertEqual(server["internal_ip"], "10.148.0.2")
                persisted = next(
                    item for item in service.load_servers()
                    if item["id"] == "ubuntu-1"
                )
                self.assertEqual(persisted["internal_ip"], "10.148.0.2")

    def test_cluster_inventory_uses_external_for_ssh_and_internal_for_k3s(self):
        from app.modules.clusters import service

        servers = {
            "ubuntu-1": {
                "id": "ubuntu-1", "name": "ubuntu-1",
                "ip": "35.197.137.78", "internal_ip": "10.148.0.2",
                "ssh_user": "platform", "ssh_port": 22, "ssh_key_path": "",
            },
            "ubuntu-2": {
                "id": "ubuntu-2", "name": "ubuntu-2",
                "ip": "136.85.96.164", "internal_ip": "10.148.0.3",
                "ssh_user": "platform", "ssh_port": 22, "ssh_key_path": "",
            },
        }
        nodes = [
            {"server_id": "ubuntu-1", "role": "Master"},
            {"server_id": "ubuntu-2", "role": "Worker"},
        ]

        with TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(service, "BASE_DIR", root), patch.object(
                service, "GENERATED_INVENTORY", root / "cluster.ini"
            ), patch.object(
                service, "K3S_TOKEN_PATH", root / "k3s-token"
            ), patch.object(
                service, "GRAFANA_PASSWORD_PATH", root / "grafana-password"
            ), patch.object(service, "find_server", side_effect=servers.get):
                success, _message, content = service.build_cluster_inventory(nodes)
                inventory_mode = (root / "cluster.ini").stat().st_mode & 0o777

        self.assertTrue(success)
        self.assertEqual(inventory_mode, 0o600)
        self.assertIn(
            "ubuntu-1 ansible_host=35.197.137.78 k3s_node_ip=10.148.0.2",
            content,
        )
        self.assertIn(
            "ubuntu-2 ansible_host=136.85.96.164 k3s_node_ip=10.148.0.3",
            content,
        )
        self.assertIn("k3s_server_url=https://10.148.0.2:6443", content)
        self.assertIn("k3s_token=<redacted>", content)
        self.assertIn("grafana_admin_password=<redacted>", content)
        self.assertNotIn("k3s-cluster-secret-token-2026", content)

    def test_playbook_uses_internal_node_ip_and_external_tls_san(self):
        playbook = Path("ansible/playbooks/install_k3s_cluster.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn('--node-ip "{{ k3s_node_ip | default(ansible_host) }}"', playbook)
        self.assertIn('--advertise-address "{{ k3s_node_ip | default(ansible_host) }}"', playbook)
        self.assertIn('--tls-san "{{ ansible_host }}"', playbook)

        monitoring = Path("ansible/playbooks/install_monitoring_stack.yml").read_text(
            encoding="utf-8"
        )
        self.assertNotIn('grafana_admin_password: "admin"', monitoring)
        self.assertIn('value: "false"', monitoring)

    def test_web_installer_uses_grafana_secret_and_subpath(self):
        import yaml

        from app.modules.monitoring.grafana import CLUSTER_OVERVIEW_DASHBOARD
        from app.modules.monitoring.k8s_manifests import (
            PROMETHEUS_CONFIG_YAML,
            grafana_deployment,
        )

        manifest = grafana_deployment(admin_password="a-secure-test-password")

        self.assertIn("name: grafana-admin", manifest)
        self.assertIn("secretKeyRef:", manifest)
        self.assertIn("GF_SERVER_ROOT_URL", manifest)
        self.assertIn("/grafana", manifest)
        self.assertIn("GF_AUTH_ANONYMOUS_ENABLED", manifest)
        self.assertNotIn("GF_SECURITY_ADMIN_PASSWORD\n        value: admin", manifest)

        dashboard = CLUSTER_OVERVIEW_DASHBOARD["dashboard"]
        self.assertGreaterEqual(dashboard["version"], 2)
        self.assertTrue(all(panel.get("datasource") == "Prometheus" for panel in dashboard["panels"]))
        self.assertTrue(all(
            target.get("datasource") == "Prometheus"
            for panel in dashboard["panels"]
            for target in panel.get("targets", [])
        ))

        prometheus = yaml.safe_load(PROMETHEUS_CONFIG_YAML)
        jobs = [item["job_name"] for item in prometheus["scrape_configs"]]
        self.assertEqual(len(jobs), len(set(jobs)))
        self.assertIn("node-exporter", jobs)
        self.assertIn("kube-state-metrics", jobs)
        self.assertIn("kubernetes-cadvisor", jobs)


if __name__ == "__main__":
    unittest.main()
