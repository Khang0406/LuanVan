"""Presentation groups for audit event codes; stored codes stay unchanged."""

ACTION_GROUPS = (
    ("account", "Tài khoản và quyền"),
    ("project", "Dự án và thành viên"),
    ("pipeline", "Pipeline"),
    ("application", "Ứng dụng và triển khai"),
    ("infrastructure", "Máy chủ và cụm K3s"),
    ("quota", "Gói sử dụng và quota"),
    ("monitoring", "Giám sát và cảnh báo"),
    ("other", "Khác"),
)


def action_group(action: str) -> str:
    """Return the group for an audit code, including older saved events."""
    value = (action or "").upper()
    if value.startswith(("AUTH_", "USER_", "ACCESS_", "API_TOKEN_")):
        return "account"
    if value.startswith("PROJECT_"):
        return "project"
    if value.startswith("PIPELINE_"):
        return "pipeline"
    if value.startswith((
        "APPLICATION_", "DEPLOYMENT_", "GITHUB_WEBHOOK",
        "REGISTRY_", "PLATFORM_REGISTRY_", "ACCEPTANCE_DEPLOY",
    )):
        return "application"
    if value.startswith(("SERVER_", "CLUSTER_")):
        return "infrastructure"
    if value.startswith(("SUBSCRIPTION_", "KUBERNETES_QUOTA_")):
        return "quota"
    if value.startswith(("MONITORING_", "ALERT_")):
        return "monitoring"
    return "other"
