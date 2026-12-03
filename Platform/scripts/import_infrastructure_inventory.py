"""One-time import of legacy server/cluster JSON into the application database.

The command is idempotent and never deletes database records. By default it
imports servers only; old cluster history is included only when explicitly
requested and every referenced server already exists.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE_DIR))
load_dotenv(BASE_DIR / ".env")


def _read_list(path: Path) -> list[dict]:
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise SystemExit(f"Dữ liệu không hợp lệ: {path}")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Thực hiện import; mặc định chỉ preflight")
    parser.add_argument("--include-clusters", action="store_true", help="Import cluster legacy còn đủ server")
    args = parser.parse_args()

    servers = _read_list(BASE_DIR / "app" / "data" / "servers.json")
    clusters = _read_list(BASE_DIR / "app" / "data" / "clusters.json") if args.include_clusters else []
    print(f"Preflight: {len(servers)} server, {len(clusters)} cluster được chọn.")
    if not args.apply:
        print("Không thay đổi database. Chạy lại với --apply để import.")
        return 0

    from app import create_app
    from app.db import db
    from app.models import InfrastructureCluster, InfrastructureServer
    from app.modules.servers.service import save_servers

    app = create_app()
    with app.app_context():
        save_servers(servers)
        imported_clusters = 0
        for item in clusters:
            cluster_id = str(item.get("id", "")).strip()
            nodes = item.get("nodes") if isinstance(item.get("nodes"), list) else []
            server_ids = [str(node.get("server_id", "")).strip() for node in nodes]
            if not cluster_id or not server_ids or any(
                db.session.get(InfrastructureServer, server_id) is None
                for server_id in server_ids
            ):
                print(f"SKIP cluster {cluster_id or '<missing-id>'}: thiếu server hiện hữu.")
                continue
            cluster = db.session.get(InfrastructureCluster, cluster_id)
            if cluster is None:
                cluster = InfrastructureCluster(id=cluster_id, name=cluster_id)
                db.session.add(cluster)
            cluster.name = str(item.get("name") or cluster_id)
            cluster.master_ip = str(item.get("master_ip") or "")
            cluster.master_internal_ip = str(item.get("master_internal_ip") or cluster.master_ip)
            cluster.status = str(item.get("status") or "active")
            for node in nodes:
                server = db.session.get(InfrastructureServer, str(node.get("server_id", "")))
                server.cluster_id = cluster_id
                server.role = str(node.get("role") or server.role)
            imported_clusters += 1
        db.session.commit()
        print(
            f"Đã upsert {len(servers)} server và {imported_clusters} cluster vào "
            f"{db.engine.url.render_as_string(hide_password=True)}."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
