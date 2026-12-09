"""Celery pipeline worker — Redis-backed replacement for the SQLite claim loop.

Run with::

    python run_worker.py                      # loads .env first (recommended)
    celery -A app.worker.celery_app worker    # when env vars are already exported

The old ``python -m app.pipeline_worker`` polling loop remains available as a
fallback when ``REDIS_URL`` is unset. This module only needs to be launched when
Redis is configured (``REDIS_URL`` or ``CELERY_BROKER_URL``).
"""

from __future__ import annotations

import os
import threading

from celery import Celery
from celery.signals import worker_ready

BROKER_URL = os.getenv(
    "REDIS_URL", os.getenv("CELERY_BROKER_URL", "redis://localhost:6379/0")
)
RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", BROKER_URL)
_worker_flask_app = None


def get_worker_flask_app():
    """Create one Flask application per Celery worker process.

    Pipeline stages use Flask-SQLAlchemy for project, RBAC and quota checks.
    Celery tasks therefore need the same application context as Web requests.
    The app is created lazily so importing this module for CLI discovery or
    unit tests does not connect to runtime dependencies.
    """
    global _worker_flask_app
    if _worker_flask_app is None:
        from app import create_app

        _worker_flask_app = create_app()
    return _worker_flask_app

celery_app = Celery(
    "platform",
    broker=BROKER_URL,
    backend=RESULT_BACKEND,
    include=["app.worker"],
)

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,
    worker_prefetch_multiplier=1,
    task_track_started=True,
    # Keep the global concurrency semantics from PIPELINE_MAX_CONCURRENT when
    # the operator does not pass an explicit --concurrency.
    worker_concurrency=max(1, int(os.getenv("PIPELINE_MAX_CONCURRENT", "4"))),
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=None,
    broker_transport_options={
        "visibility_timeout": max(
            300, int(os.getenv("CELERY_VISIBILITY_TIMEOUT", "7200"))
        ),
    },
    task_soft_time_limit=max(
        60, int(os.getenv("PIPELINE_TASK_SOFT_TIME_LIMIT", "3300"))
    ),
    task_time_limit=max(90, int(os.getenv("PIPELINE_TASK_TIME_LIMIT", "3600"))),
    result_expires=max(300, int(os.getenv("CELERY_RESULT_EXPIRES", "86400"))),
)


def workers_support_task(task_name: str) -> bool:
    """Avoid sending a new task to workers still running an older code version."""
    try:
        registered = celery_app.control.inspect(timeout=1).registered()
    except Exception:
        return False
    return bool(registered) and all(
        task_name in task_names for task_names in registered.values()
    )


@celery_app.task(name="platform.send_account_status_email")
def send_account_status_email_task(
    email: str, username: str, action: str, changed_at: str
) -> dict:
    flask_app = get_worker_flask_app()
    with flask_app.app_context():
        from app.modules.auth.service import send_account_status_email
        from app.modules.audit.service import record_audit

        sent, message = send_account_status_email(email, username, action, changed_at)
        record_audit(
            "USER_STATUS_EMAIL_DELIVERY", username,
            "SUCCESS" if sent else "FAILED", message,
            user="system", metadata={"action": action},
        )
        return {"sent": sent, "message": message}


@celery_app.task(name="platform.send_monitoring_alert_email")
def send_monitoring_alert_email_task(alert: dict, recipients: list[str]) -> dict:
    flask_app = get_worker_flask_app()
    with flask_app.app_context():
        from app.modules.audit.service import record_audit
        from app.modules.monitoring.notifications import send_alert_email

        sent, message = send_alert_email(alert, recipients=recipients)
        record_audit(
            "MONITORING_ALERT_EMAIL_DELIVERY", str(alert.get("fingerprint") or ""),
            "SUCCESS" if sent else "FAILED", message,
            user="system", metadata={
                "project_id": alert.get("project_id"),
                "alert_type": alert.get("type"),
            },
        )
        return {"sent": sent, "message": message}


@celery_app.task(
    name="platform.run_pipeline",
    bind=True,
    acks_late=True,
    max_retries=None,
)
def run_pipeline(self, pipeline_run_id: str) -> dict:
    """Claim and execute one pipeline; duplicate Celery deliveries are no-ops."""
    flask_app = get_worker_flask_app()
    with flask_app.app_context():
        from app.delivery_store import (
            get_pipeline_run,
            mark_pipeline_running,
            renew_pipeline_lease,
        )
        from app.modules.pipeline.engine import _run_pipeline_safely

        worker_id = self.request.id
        lease_seconds = max(30, int(os.getenv("PIPELINE_LEASE_SECONDS", "300")))
        run = mark_pipeline_running(
            pipeline_run_id, worker_id=worker_id, lease_seconds=lease_seconds
        )
        if not run:
            stored = get_pipeline_run(pipeline_run_id)
            if stored and stored.get("status") == "Queued":
                raise self.retry(countdown=5, max_retries=None)
            return {"pipeline_run_id": pipeline_run_id, "status": "not_claimed"}

        stop_heartbeat = threading.Event()
        heartbeat_interval = max(
            5,
            min(
                lease_seconds // 3,
                int(os.getenv("PIPELINE_HEARTBEAT_SECONDS", "30")),
            ),
        )

        def heartbeat() -> None:
            while not stop_heartbeat.wait(heartbeat_interval):
                if not renew_pipeline_lease(
                    pipeline_run_id, worker_id, lease_seconds=lease_seconds
                ):
                    break

        heartbeat_thread = threading.Thread(
            target=heartbeat,
            name=f"pipeline-heartbeat-{pipeline_run_id}",
            daemon=True,
        )
        heartbeat_thread.start()
        try:
            _run_pipeline_safely(run)
            return {"pipeline_run_id": pipeline_run_id, "status": run.get("status")}
        finally:
            stop_heartbeat.set()
            heartbeat_thread.join(timeout=heartbeat_interval + 1)


def redispatch_queued_pipeline_runs() -> int:
    """Re-enqueue durable runs that were persisted while Redis was unavailable.

    A duplicate Celery delivery is safe because ``mark_pipeline_running`` is an
    atomic claim. This closes the failure window between committing a Queued run
    to PostgreSQL and publishing its task to Redis.
    """
    from app.delivery_store import list_pipeline_runs

    queued = [
        run
        for run in list_pipeline_runs()
        if str(run.get("status", "")).lower() == "queued"
    ]
    for run in queued:
        run_pipeline.delay(run["id"])
    return len(queued)


@worker_ready.connect
def _on_worker_ready(sender, **kwargs) -> None:
    """Recover expired owners and redispatch durable queued tasks."""
    try:
        from app.delivery_store import (
            migrate_default_json_state,
            recover_expired_pipeline_runs,
        )

        flask_app = get_worker_flask_app()
        with flask_app.app_context():
            migrate_default_json_state()
            recovered = recover_expired_pipeline_runs()
            redispatched = redispatch_queued_pipeline_runs()
        if recovered:
            sender.app.log.info(
                "Marked %d run(s) Interrupted after an earlier worker stopped.",
                recovered,
            )
        if redispatched:
            sender.app.log.info(
                "Redispatched %d durable Queued run(s) to Redis.", redispatched
            )
    except Exception as exc:  # pragma: no cover - startup is best-effort
        sender.app.log.warning("Worker startup recovery failed: %s", exc)


if __name__ == "__main__":  # pragma: no cover - CLI entrypoint only
    celery_app.worker_main(["-A", "app.worker.celery_app", "worker", "--loglevel=info"])
