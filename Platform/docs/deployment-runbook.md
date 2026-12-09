# Production deployment runbook

## Điều kiện trước khi chạy

1. Xác nhận đúng kube-context: `kubectl config current-context`.
2. Xác nhận namespace Platform là `platform-system`; xác nhận application mục
   tiêu bằng ID, project và namespace trong UI/PostgreSQL.
3. Ghi nhận Map và demo-nginx: Deployment ready, NodePort, PVC và HTTP status.
4. Không apply nếu manifest còn placeholder `PLATFORM_ORG`, `PLATFORM_IMAGE_TAG`,
   `BUILD_WORKER_PRIVATE_IP` hoặc `REPLACE_`.
5. Tạo `platform-runtime`, `platform-builder-ssh` ngoài Git. Không in nội dung
   Secret trong terminal/log nghiệm thu.

## Render và kiểm tra

```bash
kubectl kustomize k8s/platform > /tmp/platform-phase4.yaml
kubectl apply --dry-run=server -f /tmp/platform-phase4.yaml
```

Kiểm tra output render có `replicas: 1`, strategy `Recreate`, PVC
`platform-data`, hai container `platform` và `pipeline-worker`, security context,
requests/limits và probes. Xóa file `/tmp` sau khi review nếu nó được ghép cùng
Secret ở quy trình khác.

## Triển khai

```bash
kubectl apply -k k8s/platform
kubectl -n platform-system rollout status deployment/platform --timeout=180s
kubectl -n platform-system get pod,svc,pvc
```

PostgreSQL và Redis là dịch vụ bền vững bên ngoài Pod. Hiện vẫn giữ Deployment
một replica vì registry/webhook/application secret file dùng PVC `ReadWriteOnce`;
đây không còn là giới hạn của database/queue. Không thay NodePort/PVC của Map
hoặc demo-nginx.

## Smoke

```bash
curl --fail https://PLATFORM_HOST/healthz
curl --fail https://PLATFORM_HOST/readyz
kubectl -n platform-system logs deployment/platform -c platform --tail=100
kubectl -n platform-system logs deployment/platform -c pipeline-worker --tail=100
```

Log chỉ được xem sau khi tránh các lệnh dump environment/Secret. Xác nhận queue:
tạo pipeline test cô lập, restart riêng web container/Pod theo cửa sổ nghiệm
thu, task `Queued` còn tồn tại và worker claim đúng một lần.

## Graceful shutdown và sự cố worker

- SIGTERM làm worker ngừng nhận task mới và hoàn thành task hiện tại trong
  termination grace nếu đủ thời gian.
- Nếu worker bị kill giữa stage, lần worker startup kế tiếp chuyển run đó thành
  `Interrupted`. Operator kiểm tra tác động stage rồi nhấn Retry; hệ thống không
  tự deploy lại một cách mù quáng.
- Run `Queued` không bị web restart tác động. Worker startup tái phát các run
  còn chờ; atomic claim bỏ qua delivery trùng.

## Rollback Platform

Rollback image Platform không được rollback PVC. Dùng image tag/digest đã biết,
render/dry-run lại rồi apply. Nếu schema/data hỏng, dùng quy trình
[backup-restore.md](backup-restore.md). Rollback application phải theo application
scope và deployment record pin digest.

## SMTP production

Điền `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, `SMTP_TO` và tùy chọn
`SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_STARTTLS`/`SMTP_SSL` trong Kubernetes
Secret. `SMTP_TO` là hộp thư vận hành cho cảnh báo node và bản sao của cảnh báo
ứng dụng/quota. Chủ dự án có tài khoản Active và email sẽ nhận cảnh báo của dự
án mình. Cảnh báo quota được tạo khi tài nguyên đạt ít nhất 85% hạn mức.
Chạy một alert `Firing`, sau đó `Resolved`; xác nhận hai email theo trạng thái,
không gửi lặp khi metric không đổi và không gửi sang chủ dự án khác.
Khi Redis/Celery sẵn sàng, email cảnh báo cũng đi qua worker; xem audit
`MONITORING_ALERT_EMAIL_DELIVERY` để phân biệt đã xếp hàng với đã gửi thật.
Nếu Redis hoạt động nhưng worker không phản hồi hoặc chưa đăng ký task email
mới, Web thử gửi SMTP trực tiếp. Sau khi cập nhật code, khởi động lại cả Web và
worker; kiểm tra task được đăng ký bằng
`celery -A app.worker.celery_app inspect registered` (sau khi nạp `.env`).

Vào **Admin → Người dùng**, vô hiệu hóa rồi kích hoạt lại một tài khoản thử.
Người đó phải nhận email sau mỗi thay đổi; trạng thái tài khoản vẫn được lưu khi
SMTP lỗi. Khi Redis/Celery sẵn sàng, email tài khoản đi qua worker; xác nhận
worker chạy và xem audit `USER_STATUS_EMAIL_DELIVERY` để biết kết quả gửi.
Nếu không có credential, ghi blocker môi trường và dùng bằng chứng SMTP receiver
cô lập Giai đoạn 3.

## Database và queue production

- `DATABASE_URL` phải là PostgreSQL; `REDIS_URL` phải trỏ đến Redis bền vững.
- Chạy `python scripts/manage_database.py upgrade` bằng Job/terminal quản trị
  trước khi rollout image mới, sau đó chạy `check`.
- Không chạy migration đồng thời từ mọi web/worker replica.
- Backup PostgreSQL bằng `pg_dump`; SQLite chỉ xuất hiện trong quy trình
  cutover legacy tại [postgresql-cutover.md](postgresql-cutover.md).
