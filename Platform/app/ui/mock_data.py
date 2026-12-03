from app.modules.applications.service import load_accessible_applications
from app.modules.servers.service import load_servers


def dashboard_stats(user):
    from app.modules.projects.service import get_active_project

    project = get_active_project(user)
    applications = load_accessible_applications(
        user, project_id=project.id if project else None
    ) if project else []
    servers = load_servers() if user.is_admin else []
    master_count = sum(1 for server in servers if server.get("role") == "Master")
    worker_count = sum(1 for server in servers if server.get("role") == "Worker")

    from app.modules.jobs.service import load_accessible_jobs
    from app.modules.pipeline.engine import load_pipeline_runs

    application_ids = {app["id"] for app in applications}
    running_pipeline_jobs = sum(
        1
        for run in load_pipeline_runs()
        if run.get("application_id") in application_ids and run.get("status") == "Running"
    )
    running_infra_jobs = sum(
        1
        for job in load_accessible_jobs(
            user, limit=None, application_ids=application_ids
        )
        if job.get("status") == "Running"
    )
    running_jobs = running_pipeline_jobs + running_infra_jobs

    return {
        "servers": len(servers),
        "clusters": 1 if servers else 0,
        "nodes_ready": f"{master_count} master / {worker_count} worker",
        "applications": len(applications),
        "deployments": sum(1 for app in applications if app.get("status") in {"Running", "Deployed"}),
        "jobs_running": running_jobs,
    }

INSTALL_STEPS = [
    {"step": "Kiểm tra SSH", "status": "Hoàn tất", "note": "Kiểm tra SSH/Ansible ping trên các server đã chọn"},
    {"step": "Cài gói nền", "status": "Hoàn tất", "note": "curl, container runtime, sysctl"},
    {"step": "Cài master", "status": "Đang chạy", "note": "Khởi tạo K3s control plane"},
    {"step": "Join workers", "status": "Chờ", "note": "Sử dụng node-token từ master"},
    {"step": "Kiểm tra cluster", "status": "Chờ", "note": "kubectl get nodes"},
]
