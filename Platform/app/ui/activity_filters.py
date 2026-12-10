"""Small, shared helpers for server-side activity filters and pagination."""

from datetime import date
from math import ceil

from flask import request

PAGE_SIZE = 20


def selected_filters(*, statuses: set[str]) -> dict[str, str]:
    values = {
        "status": request.args.get("status", "").strip(),
        "actor": request.args.get("actor", "").strip()[:100],
        "project_id": request.args.get("project_id", "").strip(),
        "application_id": request.args.get("application_id", "").strip(),
        "job_type": request.args.get("job_type", "").strip()[:100],
        "date_from": request.args.get("date_from", "").strip(),
        "date_to": request.args.get("date_to", "").strip(),
    }
    if values["status"] not in statuses:
        values["status"] = ""
    for key in ("date_from", "date_to"):
        try:
            values[key] = date.fromisoformat(values[key]).isoformat() if values[key] else ""
        except ValueError:
            values[key] = ""
    return values


def matches(filters: dict[str, str], *, status: str, actor: str,
            timestamp: str, application_id: str = "") -> bool:
    if filters["status"] and status != filters["status"]:
        return False
    if filters["actor"] and actor != filters["actor"]:
        return False
    if filters["application_id"] and application_id != filters["application_id"]:
        return False
    day = timestamp[:10]
    if filters["date_from"] and day < filters["date_from"]:
        return False
    if filters["date_to"] and day > filters["date_to"]:
        return False
    return True


def paginate(records: list[dict]) -> tuple[list[dict], int, int, int]:
    total = len(records)
    pages = max(1, ceil(total / PAGE_SIZE))
    try:
        page = int(request.args.get("page", "1"))
    except ValueError:
        page = 1
    page = min(max(page, 1), pages)
    start = (page - 1) * PAGE_SIZE
    return records[start:start + PAGE_SIZE], page, pages, total
