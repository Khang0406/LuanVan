# CICT Delivery Platform

Nền tảng Kubernetes tự quản cho application/container đa service: GitHub
webhook, pipeline `SOURCE → BUILD → TEST → PUSH → DEPLOY → VERIFY`, deployment
history/rollback, PVC, quota, HPA, Prometheus/Grafana, logs, alert/SMTP và audit.
Public web/API được route qua Traefik Ingress và có thể cấp TLS tự động bằng
cert-manager/Let's Encrypt; service mới mặc định chỉ truy cập nội bộ.

## Chạy local

Cần Docker (chạy PostgreSQL + Redis):

```bash
docker compose up -d --wait
```

Tạo venv và chạy web app:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python scripts/manage_database.py upgrade
python run.py
```

Để Web và Celery Worker tự khởi động lại cùng phiên đăng nhập trên máy demo
Linux, cài systemd user services một lần:

```bash
python scripts/install_user_services.py
systemctl --user status platform-web platform-worker
```

Production Kubernetes đã chạy Web và `pipeline-worker` cùng một Pod nên không
cần cài các user service này.

Mở terminal thứ hai để pipeline queued được xử lý (Celery worker):

```bash
source .venv/bin/activate
python run_worker.py
```

Web restart không xóa queue. Nếu worker bị dừng giữa một pipeline, worker
mới đánh dấu run `Interrupted`; operator review rồi Retry để tạo run mới.

Nếu chưa có Docker, có thể chạy fallback SQLite bằng cách bỏ `DATABASE_URL` và
`REDIS_URL` trong `.env`, rồi dùng worker cũ `python -m app.pipeline_worker`.

Tài khoản development được seed cho ba role: Admin, Developer và Viewer. Không
dùng password development trong production. Production yêu cầu
`FLASK_SECRET_KEY`, password bootstrap mạnh và `COOKIE_SECURE=true`.

## Kiểm tra

Để kiểm tra web app trên máy local, chạy từ thư mục `Platform` sau khi đã tạo
`.venv` và cài dependencies theo mục “Chạy local”:

```bash
source .venv/bin/activate
docker compose up -d --wait &&
python scripts/manage_database.py upgrade &&
python run.py
```

`--wait` đợi PostgreSQL và Redis sẵn sàng. `&&` chỉ chạy bước tiếp theo khi
bước trước thành công. Mở địa chỉ Flask in ra trong terminal (mặc định là
`http://127.0.0.1:8000`).

Chạy bộ kiểm thử và các lệnh kiểm tra mã nguồn:

```bash
python -m unittest discover -s tests -v
python -m compileall -q app tests scripts
git diff --check
kubectl kustomize k8s/platform | kubectl create --dry-run=client --validate=false -f -
```

## Tài liệu

- [Kiến trúc](docs/architecture.md)
- [Thiết kế Phase A — PostgreSQL + Redis + API](docs/phase-a-postgresql-redis-design.md)
- [Nhật ký triển khai Phase A](docs/phase-a-implementation-log.md)
- [Quản lý Alembic migration](docs/database-migrations.md)
- [Cutover SQLite sang PostgreSQL + Redis/Celery](docs/postgresql-cutover.md)
- [Phase A.3.2 — Xác minh email](docs/phase-a32-email-verification.md)
- [Phase A.3.3 — Bảo mật và khôi phục tài khoản](docs/phase-a33-account-security.md)
- [Phase A.4.1 — Project và thành viên](docs/phase-a41-project-membership.md)
- [Phase A.4.2 — RBAC theo project](docs/phase-a42-project-rbac.md)
- [Đơn giản hóa Owner và role thành viên](docs/project-role-simplification.md)
- [Phase A.4.3 — API token theo project (tài liệu lịch sử; tính năng đã gỡ)](docs/phase-a43-project-api-tokens.md)
- [Hardening sau A.4](docs/phase-a4-hardening-review.md)
- [Phase A.5.1 — Subscription Plan](docs/phase-a51-subscription-plans.md)
- [PostgreSQL Infrastructure Inventory và K3s GCP](docs/postgresql-infrastructure-inventory.md)
- [Phase A.5.2 — Usage Calculator và Quota Validation](docs/phase-a52-quota-validation.md)
- [Phase A.5.3 — Kubernetes ResourceQuota và LimitRange](docs/phase-a53-kubernetes-quotas.md)
- [Phase A.5.4 — Dashboard quota và cảnh báo](docs/phase-a54-quota-dashboard.md)
- [Scale application theo service](docs/application-scaling.md)
- [Phase B.1 — Traefik Ingress và TLS](docs/phase-b1-ingress-tls.md)
- [Deployment runbook](docs/deployment-runbook.md)
- [Backup/restore](docs/backup-restore.md)
- [Security/RBAC](docs/security-model.md)
- [Nghiệm thu Giai đoạn 4](docs/phase4-production-acceptance.md)
- [So sánh Vercel](docs/vercel-comparison.md)

Không commit `.env`, `instance/`, kubeconfig, populated Kubernetes Secret,
registry credential, webhook secret hoặc backup chứa dữ liệu nhạy cảm.
