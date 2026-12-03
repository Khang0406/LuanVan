import unittest
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


class ClusterInstallFormStateTests(unittest.TestCase):
    def test_submitted_node_selection_and_roles_are_preserved(self):
        from app.ui.routes import _cluster_install_context

        servers = [
            {"id": "master-one", "name": "Master one", "role": "Worker"},
            {"id": "worker-one", "name": "Worker one", "role": "Master"},
        ]
        with patch("app.ui.routes.load_servers", return_value=servers):
            context = _cluster_install_context(
                selected_server_ids=["master-one"],
                selected_roles={
                    "master-one": "Master",
                    "worker-one": "Worker",
                },
            )

        form_servers = context["servers"]
        self.assertEqual(
            [
                (server["id"], server["install_selected"], server["install_role"])
                for server in form_servers
            ],
            [
                ("master-one", True, "Master"),
                ("worker-one", False, "Worker"),
            ],
        )


class ClusterOperationLockTests(unittest.TestCase):
    def test_windows_cluster_playbook_runs_in_linux_controller_and_cleans_extra_vars(self):
        from app.modules.clusters import service

        with TemporaryDirectory() as directory:
            root = Path(directory)
            ansible_root = root / "ansible"
            inventory_path = ansible_root / "inventories" / "generated" / "cluster.ini"
            playbook_path = ansible_root / "playbooks" / "install_k3s_cluster.yml"
            inventory_path.parent.mkdir(parents=True)
            playbook_path.parent.mkdir(parents=True)
            inventory_path.write_text("[masters]\n", encoding="utf-8")
            playbook_path.write_text("---\n", encoding="utf-8")
            extra_vars = root / "sudo.json"
            extra_vars.write_text('{"ansible_become_password":"secret"}', encoding="utf-8")
            completed = subprocess.CompletedProcess([], 0, "ok", "")

            with (
                patch.object(service, "BASE_DIR", root),
                patch.object(service, "GENERATED_INVENTORY", inventory_path),
                patch.object(service, "INSTALL_CLUSTER_PLAYBOOK", playbook_path),
                patch.object(service.sys, "platform", "win32"),
                patch.object(service, "_ensure_ansible_controller", return_value=(True, "")),
                patch.object(service.subprocess, "run", return_value=completed) as run,
            ):
                result = service._run_cluster_playbook(extra_vars)

            command = run.call_args.args[0]
            self.assertEqual(result.returncode, 0)
            self.assertIn(service.ANSIBLE_CONTROLLER_IMAGE, command)
            self.assertIn("/ansible/inventories/generated/cluster.ini", command)
            self.assertIn("/ansible/playbooks/install_k3s_cluster.yml", command)
            self.assertTrue(
                any(
                    arg.startswith("@/ansible/inventories/generated/platform-vars-")
                    for arg in command
                )
            )
            self.assertEqual(list(inventory_path.parent.glob("platform-vars-*.json")), [])

    def test_inventory_redacts_generated_secrets(self):
        from app.modules.clusters import service

        master = {
            "id": "master-one",
            "name": "Master one",
            "ip": "192.168.56.101",
            "ssh_user": "admin",
            "ssh_port": 22,
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            inventory_path = root / "cluster.ini"
            token_path = root / "k3s_cluster_token"
            password_path = root / "grafana_admin_password"
            with (
                patch.object(service, "BASE_DIR", root),
                patch.object(service, "GENERATED_INVENTORY", inventory_path),
                patch.object(service, "K3S_TOKEN_PATH", token_path),
                patch.object(service, "GRAFANA_PASSWORD_PATH", password_path),
                patch.object(service, "find_server", return_value=master),
            ):
                success, _, inventory = service.build_cluster_inventory(
                    [{"server_id": "master-one", "role": "Master"}]
                )
            self.assertTrue(success)
            self.assertIn("k3s_server_url=https://192.168.56.101:6443", inventory)
            self.assertIn("k3s_token=<redacted>", inventory)
            self.assertIn("grafana_admin_password=<redacted>", inventory)
            self.assertNotIn(token_path.read_text(encoding="utf-8").strip(), inventory)
            self.assertEqual(inventory_path.stat().st_mode & 0o777, 0o600)

    def test_dry_run_and_install_do_not_overwrite_inventory_during_install(self):
        from app.modules.clusters import service

        with TemporaryDirectory() as directory:
            inventory_path = Path(directory) / "cluster.ini"
            inventory_path.write_text("in-progress inventory\n", encoding="utf-8")
            with patch.object(service, "GENERATED_INVENTORY", inventory_path):
                self.assertTrue(service._CLUSTER_OPERATION_LOCK.acquire(blocking=False))
                try:
                    dry_run = service.build_cluster_inventory([])
                    install = service.install_kubernetes([])
                finally:
                    service._CLUSTER_OPERATION_LOCK.release()

            for result in (dry_run, install):
                self.assertFalse(result[0])
                self.assertIn("đang có thao tác cluster", result[1].lower())
                self.assertEqual(result[2], "")
            self.assertEqual(
                inventory_path.read_text(encoding="utf-8"),
                "in-progress inventory\n",
            )


if __name__ == "__main__":
    unittest.main()
