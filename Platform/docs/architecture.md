# Kiến trúc CICT Platform

## Tổng thể

```mermaid
flowchart LR
    Developer[Developer] --> GitHub[GitHub]
    GitHub -->|HMAC webhook| Web[Flask Web / Gunicorn]
    Admin[Admin] --> Web
    Viewer[Viewer] --> Web
    Web -->|enqueue Celery| Redis[(Redis broker)]
    Web --> PostgreSQL[(PostgreSQL)]
    Worker[Celery Worker] -->|SELECT FOR UPDATE SKIP LOCKED| PostgreSQL
    Worker -->|publish Pub/Sub| Redis
    Redis -->|claim task| Worker
    Worker --> Source[SOURCE]
    Source --> Build[BUILD]
    Build --> Test[TEST]
    Test --> Push[PUSH]
    Push --> Registry[Container Registry]
    Push --> Deploy[DEPLOY]
    Deploy --> K8s[K3s / Kubernetes]
    K8s --> Verify[VERIFY]
    K8s --> Monitoring[Prometheus / Grafana / HPA / Logs]
    Web --> Monitoring
    Web -->|SSE realtime| Redis
    PostgreSQL --> Backup[Backup PostgreSQL + secret metadata]
    SecretStore[(Secret stores on PVC)] -. values excluded .-> Backup
```

## Ranh giới process và dữ liệu

- **PostgreSQL** (`DATABASE_URL`) là nguồn dữ liệu chuẩn cho application, pipeline,
  stage, deployment, job, audit, webhook delivery và users. **SQLite** vẫn là
  backend fallback cho dev/test (khi truyền `path=` tường minh hoặc chưa đặt
  `DATABASE_URL`); JSON cũ chỉ phục vụ migration/tương thích.
- Web xác thực, kiểm tra CSRF/RBAC, render UI và ghi pipeline ở trạng thái
  `Queued` (qua `reserve_pipeline_run` dùng `pg_advisory_xact_lock`).
- **Celery Worker** (`celery -A app.worker.celery_app worker`) là process riêng,
  nhận task qua **Redis broker**, chạy `SOURCE → BUILD → TEST → PUSH → DEPLOY → VERIFY`.
  Tiến trình được publish realtime qua Redis Pub/Sub → SSE.
- Web restart không đổi queue. Worker khởi động lại sẽ phát lại mọi record còn
  `Queued`; atomic claim khiến delivery trùng không chạy pipeline hai lần. Chỉ
  run `Running` có lease hết hạn mới chuyển `Interrupted`; operator review rồi
  Retry để tạo run mới.
- Application secret store, registry credential store và webhook secret store nằm
  trên cùng PVC `/var/lib/platform`.

## Giới hạn đồng thời

`reserve_pipeline_run` giữ một active pipeline trên mỗi application và giới hạn
số record chờ bằng `PIPELINE_MAX_QUEUED`. Lúc claim,
`PIPELINE_MAX_CONCURRENT` giới hạn số run `Running` toàn Platform. SQLite
(dev/test) khóa bằng `BEGIN IMMEDIATE`; PostgreSQL dùng
`pg_advisory_xact_lock`, queue chạy qua **Celery + Redis** nên hỗ trợ nhiều
worker process và nhiều request đồng thời. Tiến trình deploy được đẩy realtime qua Redis Pub/Sub + SSE
(`/api/v1/pipeline/<id>/events`).

## Runtime production

Một Pod `Recreate`, một PVC `ReadWriteOnce`, hai container:

1. `platform`: Gunicorn, `/healthz`, `/readyz`.
2. `pipeline-worker`: Celery worker (Redis broker, PostgreSQL backend), Docker CLI
   qua SSH tới build worker và `kubectl` qua ServiceAccount.

Cả hai chạy UID/GID 10001, non-root, seccomp `RuntimeDefault`, drop toàn bộ
capability và có resource requests/limits. Pod có 60 giây graceful termination.

`/healthz` chỉ chứng minh web process sống. `/readyz` kiểm tra SQLAlchemy DB,
delivery DB, thư mục dữ liệu ghi được và cấu hình production thiết yếu.

## Luồng bảo mật

- Form nội bộ dùng CSRF token; webhook GitHub là ngoại lệ duy nhất và bắt buộc
  `X-Hub-Signature-256` HMAC SHA-256.
- Application/deployment/log/pipeline đều được kiểm tra scope application.
- Secret value không nằm trong application, deployment, job hay audit payload.
  Manifest preview và log được mask trước khi trả về/lưu.
- Cookie có `HttpOnly`, `SameSite=Lax`; production từ chối khởi động nếu
  `COOKIE_SECURE` không bật.

## Khả năng phục hồi

PostgreSQL backup dùng `pg_dump --format=custom` và phục hồi vào database mới
bằng `pg_restore`. SQLite online backup chỉ dùng để chụp nguồn legacy trước
cutover. Plaintext credential không được đưa vào archive; sau restore phải nạp
lại secret value từ Kubernetes Secret, password manager hoặc Vault rồi restart
Pod.
