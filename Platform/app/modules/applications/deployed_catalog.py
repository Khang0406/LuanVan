"""Read-only summary of deployed applications for project and admin views."""
from __future__ import annotations

from urllib.parse import urlsplit

from app.models import Project


DEPLOYED_STATUSES = {"Running", "Deployed"}


def public_application_url(value: object) -> str:
    """Only render HTTP(S) URLs as clickable links."""
    url = str(value or "").strip()
    if not url or any(character.isspace() for character in url):
        return ""
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username or parsed.password:
        return ""
    return url


def deployed_catalog(
    projects: list[Project], applications: list[dict]
) -> list[dict]:
    """Group deployed application records by the supplied, authorized projects."""
    grouped = {project.id: {"project": project, "applications": []} for project in projects}
    for application in applications:
        if application.get("status") not in DEPLOYED_STATUSES:
            continue
        try:
            project_id = int(application.get("project_id"))
        except (TypeError, ValueError):
            continue
        group = grouped.get(project_id)
        if group is None:
            continue
        group["applications"].append({
            "name": application.get("name") or application.get("id") or "Ứng dụng",
            "url": public_application_url(application.get("url")),
        })
    for group in grouped.values():
        group["applications"].sort(key=lambda item: item["name"].casefold())
    return list(grouped.values())
