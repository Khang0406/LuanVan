import os
import unittest
from pathlib import Path
from subprocess import CompletedProcess, DEVNULL, TimeoutExpired
from tempfile import TemporaryDirectory
from unittest.mock import patch


def _server(server_id: str, name: str, ip: str = "192.0.2.10") -> dict:
    return {
        "id": server_id, "name": name, "ip": ip, "internal_ip": ip,
        "role": "Worker", "status": "Ready", "ssh_user": "platform",
        "ssh_port": 22, "ssh_key_path": "~/.ssh/id_ed25519",
    }


def _create_application(root: Path):
    from app import create_app

    class TestConfig:
        TESTING = True
        SECRET_KEY = "server-delete-test"
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{root / 'app.db'}"
        SQLALCHEMY_TRACK_MODIFICATIONS = False

    with patch.dict(os.environ, {
        "DELIVERY_DATABASE_PATH": str(root / "app.db"),
        "PLATFORM_DATA_DIR": str(root),
    }):
        return create_app(TestConfig)


class ServerDeleteTests(unittest.TestCase):
    @staticmethod
    def _login(client, user_id: int, include_csrf: bool = True) -> None:
        with client.session_transaction() as session:
            session["_user_id"] = str(user_id)
            session["_fresh"] = True
            if include_csrf:
                session["_csrf_token"] = "server-delete-csrf"

    def test_add_server_does_not_run_external_tools_and_saves_inventory(self):
        from app.modules.servers import service

        with TemporaryDirectory() as directory:
            root = Path(directory)
            app = _create_application(root)
            with app.app_context(), patch.object(service, "DATA_DIR", root), patch.object(
                service.subprocess, "run"
            ) as run:
                server = service.add_server({
                    "name": "worker-test",
                    "ip": "192.0.2.20",
                    "ssh_user": "platform",
                    "ssh_port": "22",
                    "role": "Worker",
                })

                run.assert_not_called()
                self.assertEqual(server["status"], "New")
                self.assertEqual(service.find_server("worker-test"), server)

    def test_sudo_check_missing_ansible_returns_result_not_exception(self):
        from app.modules.servers import service

        with TemporaryDirectory() as directory:
            app = _create_application(Path(directory))
            with app.app_context(), patch.object(
                service.subprocess,
                "run",
                side_effect=FileNotFoundError("ansible"),
            ):
                service.save_servers([_server("worker-one", "Worker one")])
                success, message = service.test_sudo_nopasswd("worker-one")

                self.assertFalse(success)
                self.assertIn("Không tìm thấy lệnh Ansible", message)

    def test_ssh_retries_once_after_timeout(self):
        from app.modules.servers import service

        timeout = TimeoutExpired("ssh", 15)
        server = _server("worker-one", "Worker one")
        for outcomes, expected, attempts in (
            ([timeout, CompletedProcess("ssh", 0, "host-name\n", "")], True, 2),
            ([timeout, timeout], False, 2),
            ([CompletedProcess("ssh", 255, "", "Permission denied (publickey).")], False, 1),
        ):
            with self.subTest(outcomes=outcomes), patch.object(
                service, "find_server", return_value=server.copy()
            ), patch.object(service, "update_server") as update, patch.object(
                service.subprocess, "run", side_effect=outcomes
            ) as run:
                success, message = service.test_ssh("worker-one")

            self.assertEqual(success, expected, message)
            self.assertEqual(run.call_count, attempts)
            self.assertTrue(all(call.kwargs["stdin"] == DEVNULL for call in run.call_args_list))
            self.assertEqual(update.call_args.args[0]["ssh_status"], "OK" if expected else "Failed")

    def test_delete_removes_only_target_and_generated_inventory(self):
        from app.modules.servers import service
        with TemporaryDirectory() as directory:
            root = Path(directory)
            app = _create_application(root)
            inventory_file = root / "ansible-worker-one.ini"
            with app.app_context(), patch.object(service, "DATA_DIR", root):
                service.save_servers([
                    _server("worker-one", "Worker one", "192.0.2.10"),
                    _server("worker-two", "Worker two", "192.0.2.11"),
                ])
                inventory_file.write_text("[target]\nworker-one\n", encoding="utf-8")
                removed = service.delete_server("worker-one")
                self.assertEqual(removed["name"], "Worker one")
                self.assertEqual([item["id"] for item in service.load_servers()], ["worker-two"])
                self.assertFalse(inventory_file.exists())

    def test_delete_unknown_server_does_not_change_inventory(self):
        from app.modules.servers import service
        with TemporaryDirectory() as directory:
            app = _create_application(Path(directory))
            with app.app_context():
                service.save_servers([_server("worker-one", "Worker one")])
                self.assertIsNone(service.delete_server("missing"))
                self.assertEqual(service.load_servers()[0]["id"], "worker-one")

    def test_admin_can_delete_server_and_action_is_audited(self):
        from app.models import User
        from app.modules.servers import service
        with TemporaryDirectory() as directory:
            app = _create_application(Path(directory))
            with app.app_context():
                admin_id = User.query.filter_by(username="admin").one().id
                service.save_servers([_server("worker-one", "Worker one")])
            with patch("app.ui.routes.record_audit") as record_audit:
                client = app.test_client()
                self._login(client, admin_id)
                response = client.post(
                    "/servers/worker-one/delete",
                    data={"csrf_token": "server-delete-csrf"},
                )
                self.assertEqual(response.status_code, 302)
                with app.app_context():
                    self.assertEqual(service.load_servers(), [])
                self.assertNotIn("ssh_key_path", record_audit.call_args.kwargs["metadata"])

    def test_admin_pages_render_delete_control(self):
        from app.models import User
        from app.modules.servers import service
        with TemporaryDirectory() as directory:
            app = _create_application(Path(directory))
            with app.app_context():
                admin_id = User.query.filter_by(username="admin").one().id
                service.save_servers([_server("worker-one", "Worker one")])
            client = app.test_client()
            self._login(client, admin_id)
            self.assertIn(b"/servers/worker-one/delete", client.get("/servers").data)
            self.assertIn(b"/servers/worker-one/delete", client.get("/servers/worker-one").data)

    def test_developer_cannot_delete_server(self):
        from app.models import User
        from app.modules.servers import service
        with TemporaryDirectory() as directory:
            app = _create_application(Path(directory))
            with app.app_context():
                developer_id = User.query.filter_by(username="dev").one().id
                service.save_servers([_server("worker-one", "Worker one")])
            client = app.test_client()
            self._login(client, developer_id)
            response = client.post(
                "/servers/worker-one/delete", data={"csrf_token": "server-delete-csrf"}
            )
            self.assertEqual(response.status_code, 302)
            with app.app_context():
                self.assertEqual(len(service.load_servers()), 1)

    def test_delete_requires_csrf_token(self):
        from app.models import User
        from app.modules.servers import service
        with TemporaryDirectory() as directory:
            app = _create_application(Path(directory))
            with app.app_context():
                admin_id = User.query.filter_by(username="admin").one().id
                service.save_servers([_server("worker-one", "Worker one")])
            client = app.test_client()
            self._login(client, admin_id, include_csrf=False)
            self.assertEqual(client.post("/servers/worker-one/delete").status_code, 400)
            with app.app_context():
                self.assertEqual(len(service.load_servers()), 1)


if __name__ == "__main__":
    unittest.main()
