"""Install Web and Celery as restartable systemd user services.

Run once from the repository root::

    python scripts/install_user_services.py

The generated ``platform.target`` starts both processes together and systemd
restarts either process if it exits unexpectedly. Production Kubernetes already
runs the same pair as containers in one Pod; this installer covers the local
demo environment.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
USER_UNIT_DIR = Path.home() / ".config" / "systemd" / "user"


def _service(name: str, command: str, description: str) -> str:
    return f"""[Unit]
Description={description}
After=network-online.target
PartOf=platform.target

[Service]
Type=simple
WorkingDirectory={ROOT}
EnvironmentFile=-{ROOT / '.env'}
ExecStart={ROOT / '.venv' / 'bin' / 'python'} {ROOT / command}
Restart=always
RestartSec=5
TimeoutStopSec=45

[Install]
WantedBy=platform.target
"""


def install() -> None:
    USER_UNIT_DIR.mkdir(parents=True, exist_ok=True)
    units = {
        "platform-web.service": _service(
            "web", "run.py", "CICT Platform Web control plane"
        ),
        "platform-worker.service": _service(
            "worker", "run_worker.py", "CICT Platform Celery pipeline worker"
        ),
        "platform.target": """[Unit]
Description=CICT Platform Web and pipeline worker
Wants=platform-web.service platform-worker.service
After=network-online.target

[Install]
WantedBy=default.target
""",
    }
    for filename, content in units.items():
        (USER_UNIT_DIR / filename).write_text(content, encoding="utf-8")

    subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
    subprocess.run(
        ["systemctl", "--user", "enable", "--now", "platform.target"],
        check=True,
    )
    print("Installed and started platform.target")
    print("Check: systemctl --user status platform-web platform-worker")


if __name__ == "__main__":
    install()
