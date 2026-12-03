# Backup và restore

## Production PostgreSQL

PostgreSQL là nguồn dữ liệu chuẩn cho user, project/RBAC, quota, application,
pipeline, deployment, job và audit. Backup phải chạy bằng account chỉ có quyền
cần thiết, ghi vào kho mã hóa và không in URL/password vào log.

Ví dụ backup logical:

```bash
pg_dump --format=custom --no-owner --no-acl \
  --file=/secure-backups/platform-TIMESTAMP.dump \
  --host=POSTGRES_HOST --username=platform --dbname=platform
```

Dùng `.pgpass` mode 0600 hoặc secret injection của backup Job; không đặt password
trên command line. `DATABASE_URL` của ứng dụng có prefix
`postgresql+psycopg2://`, không truyền nguyên chuỗi đó cho `pg_dump`.

Kiểm tra archive bằng `pg_restore --list`, checksum và kích thước khác 0. Không
dùng chính disk/database server làm bản sao duy nhất; áp dụng retention và diễn
tập restore định kỳ.

Restore luôn vào database mới/trống:

```bash
createdb platform_restore_test
pg_restore --exit-on-error --no-owner --no-acl \
  --dbname=platform_restore_test \
  /secure-backups/platform-TIMESTAMP.dump
```

Sau restore, đặt `DATABASE_URL` vào database test rồi chạy:

```bash
python scripts/manage_database.py check
```

Đối chiếu user, project, membership, application, pipeline, deployment, job,
audit và quota trước khi đổi traffic. Redis result/broker data không thay thế
PostgreSQL backup: record pipeline `Queued` là nguồn bền vững và worker startup
sẽ phát lại sau khi Redis trở lại.

## File secret trên PVC

Registry credential, webhook secret và application secret hiện vẫn nằm trong
file store trên PVC. Chúng không được đóng chung vào database dump hoặc Git.
Backup các file này bằng cơ chế mã hóa riêng hoặc tái nạp từ Kubernetes Secret,
password manager/Vault. `secret-metadata.json` chỉ được chứa reference/key và
metadata không nhạy cảm.

## SQLite legacy trước cutover

`scripts/backup_platform_data.py` và `scripts/restore_platform_data.py` chỉ còn
dùng cho SQLite fallback/dev hoặc để chụp nguồn trước
[cutover PostgreSQL](postgresql-cutover.md):

```bash
python scripts/backup_platform_data.py \
  --source instance \
  --output /secure/backup
```

Script dùng SQLite online backup API, `PRAGMA integrity_check` và file mode
0600. Giữ backup này trong suốt cửa sổ cutover; không copy `app.db-wal` hoặc
`app.db-shm` riêng lẻ.

## Nghiệm thu phục hồi

Một bài diễn tập đạt khi:

- restore vào target tách biệt, không ghi đè production;
- Alembic revision đúng `head` và schema check đạt;
- số record nghiệp vụ quan trọng khớp;
- `/readyz`, đăng nhập, tenant isolation và quota hoạt động;
- không có plaintext secret trong dump, manifest hoặc log nghiệm thu.
