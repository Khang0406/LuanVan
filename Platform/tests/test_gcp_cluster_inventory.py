"""Tests for dual external/internal addresses in the Ansible K3s workflow."""
from pathlib import Path
from subprocess import CompletedProcess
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
    def test_join_workers_uses_existing_cluster_without_recreating_master(self):
        from app.modules.clusters import service
        from app.modules.servers.service import add_server, find_server

        with TemporaryDirectory() as directory:
            root = Path(directory)
            app = _create_application(root)
            with app.app_context():
                for name, ip in (("master", "10.0.0.1"), ("worker", "10.0.0.2")):
                    add_server({"name": name, "ip": ip, "ssh_user": "platform", "role": "Worker"})
                cluster_id = service.create_cluster([{"server_id": "master", "role": "Master"}])
                nodes = [{"server_id": "worker", "role": "Worker"}]
                ok, message, preview = service.build_cluster_inventory(
                    nodes, inventory_path=root / "join.ini", cluster_id=cluster_id,
                )
                self.assertTrue(ok, message)
                self.assertIn("[k3s_cluster:children]\nworkers\n", preview)
                self.assertIn("k3s_server_url=https://10.0.0.1:6443", preview)
                with patch.object(service, "_check_install_hosts", return_value=[]), patch.object(
                    service, "_worker_join_vars", return_value={"k3s_token": "mock-token", "k3s_version": "v1.34.13+k3s1"}
                ), patch.object(service.subprocess, "run", return_value=CompletedProcess(
                    [], 0, "mock-token", ""
                )) as run:
                    ok, message, output = service.install_kubernetes(nodes, cluster_id=cluster_id)
                self.assertTrue(ok, message)
                self.assertIn("new_cluster", run.call_args.args[0])
                self.assertNotIn("mock-token", output)
                self.assertEqual(find_server("worker")["cluster_id"], cluster_id)
                self.assertEqual(len(service.load_clusters()), 1)

    def test_k3s_probe_retries_connection_timeout_and_reports_auth_failure(self):
        from app.modules.clusters import service

        server = {"name": "node-four", "ip": "192.0.2.4"}
        with patch.object(service, "_ssh", side_effect=[
            CompletedProcess([], 255, "", "Connection timed out"),
            CompletedProcess([], 0, "Worker\n", ""),
        ]) as ssh:
            self.assertEqual(service._probe_k3s(server), "Worker")
            self.assertEqual(ssh.call_count, 2)

        with patch.object(service, "_ssh", return_value=CompletedProcess(
            [], 255, "", "Permission denied (publickey)."
        )) as ssh:
            with self.assertRaisesRegex(ValueError, "192.0.2.4.*Permission denied"):
                service._probe_k3s(server)
            ssh.assert_called_once()

    def test_cluster_installer_blocks_duplicate_install_and_only_moves_worker_after_uninstall(self):
        from app.db import db
        from app.models import InfrastructureServer, User
        from app.modules.clusters import service
        from app.modules.servers.service import add_server

        with TemporaryDirectory() as directory:
            app = _create_application(Path(directory))
            with app.app_context():
                for name, ip, role in (("master", "10.0.0.1", "Master"), ("worker", "10.0.0.2", "Worker")):
                    add_server({"name": name, "ip": ip, "ssh_user": "platform", "role": role})
                nodes = [{"server_id": "master", "role": "Master"}, {"server_id": "worker", "role": "Worker"}]
                cluster_id = service.create_cluster(nodes)
                admin_id = User.query.filter_by(role="Admin").first().fs_uniquifier

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = admin_id
                session["_fresh"] = True
            page = client.get("/clusters/install").get_data(as_text=True)
            self.assertIn("Máy chủ đã cài Kubernetes", page)
            self.assertNotIn('name="role_worker"', page)
            self.assertIn("/clusters/servers/worker/uninstall", page)
            with client.session_transaction() as session:
                csrf = session["_csrf_token"]

            with patch.object(service, "_probe_k3s") as probe:
                rejected = client.post("/clusters/install", data={
                    "csrf_token": csrf, "server_ids": ["master"], "role_master": "Master",
                }).get_data(as_text=True)
            self.assertIn("master đã thuộc cụm Kubernetes", rejected)
            probe.assert_not_called()

            def uninstall_request(server, **fields):
                return client.post(
                    f"/clusters/servers/{server}/uninstall",
                    data={"csrf_token": csrf, **fields}, follow_redirects=True,
                ).get_data(as_text=True)

            self.assertIn("Hãy gỡ các Worker", uninstall_request("master", confirm_uninstall="yes"))
            with patch.object(service, "_remove_cluster_member", side_effect=ValueError("Gỡ thất bại")) as remove:
                self.assertIn("Cần xác nhận", uninstall_request("worker"))
                remove.assert_not_called()
                self.assertIn("Gỡ thất bại", uninstall_request("worker", confirm_uninstall="yes"))
            with app.app_context():
                self.assertEqual(db.session.get(InfrastructureServer, "worker").cluster_id, cluster_id)

            node = '{"items":[{"metadata":{"name":"worker-node"},"status":{"addresses":[{"type":"InternalIP","address":"10.0.0.2"}]}}]}'
            ssh_results = [
                CompletedProcess([], 0, "Worker\n", ""),
                CompletedProcess([], 0, "0\n", ""),
                CompletedProcess([], 0, node, ""),
                CompletedProcess([], 0, "", ""),
                CompletedProcess([], 0, "", ""),
                CompletedProcess([], 0, "absent\n", ""),
                CompletedProcess([], 0, "", ""),
            ]
            with patch.object(service, "_ssh", side_effect=ssh_results) as ssh:
                page = uninstall_request("worker", confirm_uninstall="yes")
            commands = [call.args[1] for call in ssh.call_args_list]
            self.assertIn("kubectl drain worker-node", commands[3])
            self.assertEqual(commands[4], "sudo -n /usr/local/bin/k3s-agent-uninstall.sh")
            self.assertIn("kubectl delete node worker-node", commands[6])
            self.assertIn('name="role_worker"', page)
            self.assertNotIn("/clusters/servers/worker/uninstall", page)
            with app.app_context():
                self.assertIsNone(db.session.get(InfrastructureServer, "worker").cluster_id)

    def test_password_is_rejected_when_nopasswd_applies_and_checked_before_playbook(self):
        from app.modules.clusters import service

        nodes = [{"server_id": "master", "role": "Master"}]
        with TemporaryDirectory() as directory:
            inventory = Path(directory) / "cluster.ini"
            with patch.object(service, "build_cluster_inventory", return_value=(True, "", "")), patch.object(
                service, "find_server", return_value={"id": "master", "name": "master"}
            ), patch.object(service, "_probe_k3s", return_value="absent"), patch.object(
                service, "_k3s_token", return_value="test-token"
            ), patch.object(service, "_grafana_admin_password", return_value="test-grafana"), patch.object(
                service.subprocess, "run", return_value=CompletedProcess([], 1, "", "")
            ) as run:
                with patch.object(service, "_ssh", return_value=CompletedProcess([], 0, "0\n", "")):
                    with self.assertRaisesRegex(ValueError, "để trống"):
                        service._install_kubernetes(nodes, "wrong-password", inventory)
                    run.assert_not_called()

                with patch.object(service, "_ssh", return_value=CompletedProcess([], 1, "", "")):
                    success, message, _output = service._install_kubernetes(nodes, "wrong-password", inventory)
                self.assertFalse(success)
                self.assertIn("Kiểm tra sudo thất bại", message)
                run.assert_called_once()
                self.assertEqual(run.call_args.args[0][0], "ansible")
                self.assertNotIn("wrong-password", run.call_args.args[0])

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
