# Cutover SQLite sang PostgreSQL và Redis/Celery

## Mục tiêu và phạm vi

Quy trình này chuyển database legacy `instance/app.db` sang PostgreSQL và đổi
pipeline worker sang Redis/Celery. Có thể chuẩn bị và kiểm thử hoàn toàn ở local;
chỉ bước đổi Kubernetes Secret/rollout cần máy ảo cloud hoạt động.

Các nguyên tắc an toàn:

- SQLite nguồn chỉ được đọc, không bị sửa hoặc xóa.
- Target PostgreSQL phải là database mới, hoàn toàn trống.
- Script không chạy `DROP SCHEMA` và không ghi nếu chưa có `--apply`.
- Tên target phải được xác nhận lại bằng `--confirm-target`.
- Web và worker chỉ được bật sau khi schema check đạt revision `head`.

## 1. Chuẩn bị local

```bash
docker compose up -d --wait
source .venv/bin/activate
pip install -r requirements.txt
```

Không dùng database `platform` đang chứa dữ liệu để diễn tập. Tạo database test
có hậu tố `_test`, ví dụ `platform_cutover_test`.

## 2. Chụp và kiểm tra nguồn SQLite

Dừng web và worker trong cửa sổ cutover, sau đó:

```bash
python scripts/backup_platform_data.py \
  --source instance \
  --output /secure/backup
```

Giữ nguyên file nguồn và bản backup cho tới khi PostgreSQL đã chạy ổn định.
Không commit database/backup lên Git.

## 3. Preflight không ghi dữ liệu

```bash
python scripts/migrate_sqlite_to_postgres.py \
  --source instance/app.db \
  --database-url \
  'postgresql+psycopg2://platform:REDACTED@db/platform_cutover_test'
```

Preflight phải in đúng đường dẫn nguồn, revision nguồn, tên database đích, số
bảng/record và `Preflight OK`. Nếu target có bất kỳ table nào, script dừng.

## 4. Copy và nâng schema

```bash
python scripts/migrate_sqlite_to_postgres.py \
  --source instance/app.db \
  --database-url \
  'postgresql+psycopg2://platform:REDACTED@db/platform_cutover_test' \
  --apply --confirm-target platform_cutover_test
```

Script thực hiện tuần tự:

1. Xác định Alembic revision của SQLite; schema legacy thiếu version được suy
   luận bằng bảng/cột bắt buộc.
2. Dựng target đúng revision của nguồn.
3. Copy mọi bảng tương thích và chuyển kiểu JSON/Boolean/DateTime.
4. Nâng PostgreSQL tới Alembic `head` để chạy các backfill Project/RBAC/quota.
5. Đồng bộ PostgreSQL sequence và đối chiếu số record từng bảng đã copy.

Xác minh sau migration:

```bash
DATABASE_URL='postgresql+psycopg2://platform:REDACTED@db/platform_cutover_test' \
  python scripts/manage_database.py check
```

Kiểm tra thêm số user, application, project, membership, pipeline, deployment,
job và audit; ba application cũ phải có `project_id` hợp lệ.

## 5. Chuyển runtime

Đặt trong Secret ngoài Git:

```text
DATABASE_URL=postgresql+psycopg2://platform:...@postgres:5432/platform
REDIS_URL=redis://:...@redis:6379/0
```

Chạy migration/check một lần trước rollout. Web dùng Gunicorn; worker dùng
`python run_worker.py`. `PIPELINE_MAX_CONCURRENT=4` là giới hạn run thực sự đang
chạy, `PIPELINE_MAX_QUEUED=100` là giới hạn hàng chờ.

Smoke test tối thiểu:

- `/healthz` và `/readyz` trả OK; database/Redis đều healthy.
- Đăng nhập, project/RBAC, quota dashboard và ba application cũ còn đủ.
- Trigger hai pipeline khác application: cả hai được lưu `Queued`; tối đa bốn
  run chuyển `Running`.
- Restart web không làm mất run chờ.
- Restart worker: run `Queued` được phát lại; delivery trùng không chạy hai lần.
- Worker chết giữa pipeline: chỉ run có lease hết hạn chuyển `Interrupted`.

## 6. Rollback trong cửa sổ cutover

Nếu smoke test lỗi, dừng web/worker mới và quay lại image/cấu hình SQLite cũ từ
bản backup. Không xóa PostgreSQL thất bại cho đến khi hoàn tất điều tra. Các thay
đổi phát sinh sau khi mở PostgreSQL cho người dùng sẽ không tự đồng bộ ngược về
SQLite; vì vậy chỉ cho traffic thật sau khi smoke test đạt.

Sau khi nghiệm thu, backup PostgreSQL bằng `pg_dump --format=custom`. Không tiếp
tục dùng script SQLite backup như cơ chế backup production.
