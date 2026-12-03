# Phase A — Nhật ký triển khai (Implementation Log)

## Chuẩn hóa giao diện không dùng icon trang trí (2026-12-02)

- Loại bỏ emoji khỏi tiêu đề, nút và trạng thái tại Monitoring, Pipeline,
  Application và trang quét server để giao diện đồng nhất, phù hợp trình bày
  học thuật hơn.
- Giữ lại bộ SVG thống kê ở Dashboard và icon của Server Inventory vì đây là
  thành phần thuộc thiết kế card nhất quán, không phải emoji chèn vào nội dung.
- Thay biểu tượng restart/cảnh báo bằng nhãn chữ; thông báo backend và nội dung
  pipeline không còn chèn emoji vào log.
- Parse toàn bộ Jinja template, compile Python và `git diff --check` đều đạt;
  regression liên quan Monitoring, Grafana, RBAC, quota và scale: **42/42 OK**.

## Scale application theo service (2026-12-02)

- Hoàn thiện điều khiển scale trong trang chi tiết application: từng service có
  nút scale up, scale down và nhập trực tiếp số replica; giao diện hiển thị cả
  replica cấu hình lẫn `ready/desired` lấy từ Kubernetes.
- Thay luồng scale đồng loạt bằng khả năng chọn đúng service/Deployment; vẫn giữ
  tương thích với lời gọi scale application cũ.
- Quota validation chỉ tính CPU, RAM và pod chênh lệch của service được chọn;
  scale up bị chặn khi vượt quota hoặc `max_replicas`, scale down tiếp tục được
  ưu tiên khi project đang vượt hạn mức.
- Thêm REST API `POST /api/v1/applications/<id>/scale`, dùng chung RBAC
  `service:scale`, quota service và Kubernetes implementation với Web UI.
- Chặn manual scaling khi service đang bật HPA để tránh HPA ghi đè replica vừa
  đặt; managed database không được đưa vào luồng scale Deployment.
- Chỉ ghi replica mới khi Kubernetes chấp nhận; Job Log, Activity Log và Audit
  Log đều lưu service cùng replica yêu cầu.
- Bổ sung kiểm thử scale riêng service, quota projected usage, Web/API và xung
  đột HPA. Targeted regression: **30/30 OK**. Full regression:
  **243/243 OK**, 7 PostgreSQL integration test skip đúng thiết kế.
- Tài liệu chi tiết: `docs/application-scaling.md`.

## PostgreSQL Infrastructure Inventory + K3s GCP (2026-12-01)

- Revision `0010_infrastructure_inventory` tạo hai bảng
  `infrastructure_servers` và `infrastructure_clusters`; Server/Cluster
  Inventory, API và monitoring không còn đọc JSON làm runtime source.
- Import idempotent giữ đủ ba VM và toàn bộ trạng thái SSH/Ansible/sudo. Backup
  trước migration: `instance/platform-pre-infra-20261201.dump`.
- PostgreSQL runtime đã upgrade/check thành công qua revision `0010`; revision
  `0011` loại bỏ index Management IP trùng unique constraint. Database có 3
  server và cluster `cluster-261201051146` liên kết một Master/hai Worker.
- Tách Management/External IP cho SSH khỏi Internal IP cho K3s; inventory,
  playbook, TLS SAN và kubeconfig sử dụng đúng từng địa chỉ.
- Nâng K3s/Kubectl lên minor 1.34 tương thích. Token mẫu hard-code được thay bằng
  secret ngẫu nhiên permission `0600`; Dry-run và log chỉ hiện `<redacted>`.
- Cài thật bằng Ansible thành công: ba node `Ready`, không unreachable/failed;
  CoreDNS, metrics-server, Traefik và toàn bộ monitoring pod đều hoạt động.
- Loại bỏ mật khẩu Grafana hard-code: Control Plane sinh/lưu secret permission
  `0600`, che secret trong dry-run, tắt anonymous access và đã rotate mật khẩu
  trên cụm đang chạy. Prometheus/Grafana NodePort đều smoke-test HTTP 200.
- Sửa lỗi Grafana frontend qua Platform proxy: đồng bộ root URL/subpath
  `/grafana` ở Ansible và Web installer; Web installer dùng Kubernetes Secret,
  provision dashboard `cluster-overview`. HTML và JS asset đều HTTP 200.
- Sửa proxy làm mất phiên Grafana: redirect 30x và `Set-Cookie` giờ được trả về
  trình duyệt. Regression test bao phủ redirect absolute/relative và session
  cookie; API dashboard không còn bị mất cookie sau thao tác login.
- Hoàn thiện nguồn dữ liệu dashboard: Prometheus scrape trực tiếp node-exporter,
  kube-state-metrics và cAdvisor. Tất cả target đều `up`; các truy vấn CPU,
  pod inventory và allocatable resource đã trả dữ liệu thật từ cụm GCP.
- Pin datasource `Prometheus` cho mọi panel/target và tăng dashboard version để
  Grafana thay revision cũ trong database. Xác minh 38 datasource reference và
  datasource API trả dữ liệu end-to-end.
- Migration/server/cluster trọng tâm: **15/15 OK**. Full regression:
  **233/233 OK**; 7 PostgreSQL integration test được skip đúng thiết kế khi
  không truyền database `_test`.
- Tài liệu chi tiết: `docs/postgresql-infrastructure-inventory.md`.

## GCP Server Inventory và K3s dual-IP (2026-12-01)

- Tách `ip` dùng cho SSH/Ansible (External IP) và `internal_ip` dùng cho traffic
  K3s trong VPC; record cũ không có `internal_ip` tiếp tục fallback về `ip`.
- Form, danh sách, trang chi tiết và wizard cluster hiển thị rõ External/Internal
  IP để tránh nhập private IP vào kết nối SSH từ máy local.
- Inventory sinh `ansible_host=<external>` và `k3s_node_ip=<internal>`;
  `k3s_server_url` dùng Internal IP của master.
- Playbook dùng Internal IP cho `--node-ip`, `--advertise-address`, agent join và
  kiểm tra API; External IP master chỉ được thêm làm TLS SAN để kubeconfig trên
  máy quản trị có thể xác thực.
- Bổ sung 3 test dual-IP; regression liên quan server/inventory đạt **9/9 OK**;
  `ansible-playbook --syntax-check` đạt.
- Nghiệm thu thật ba VM GCP: SSH **3/3 OK**, Ansible ping **3/3 pong**, sudo
  NOPASSWD **3/3 Ready**. Dry-run sinh đúng master `10.148.0.2` và workers
  `10.148.0.3`, `10.148.0.4`; chưa chạy playbook cài K3s.

## Hoàn thiện phân quyền nâng cấp quota (2026-11-30)

### Hotfix PostgreSQL row lock (2026-12-01)

- Sửa lỗi HTTP 500 khi Owner rút request hoặc Platform Admin duyệt request trên
  PostgreSQL: relationship `requested_plan`/`plan` được eager-load bằng
  `LEFT JOIN`, trong khi `FOR UPDATE` không chỉ rõ target khiến PostgreSQL cố
  khóa nullable side và trả `FeatureNotSupported`.
- Giới hạn lock bằng `FOR UPDATE OF` đúng bảng mutable:
  `subscription_upgrade_requests` cho cancel/review/cancel-pending và
  `project_subscriptions` cho cập nhật gói.
- Xác minh trực tiếp trên PostgreSQL runtime bằng transaction rollback: cả
  `Pending → Cancelled` và `Pending → Approved` đều flush thành công; request và
  plan thật vẫn giữ nguyên sau rollback.
- Không cần migration database và không thay đổi dữ liệu request hiện tại.

### Luồng quyền sau khi đơn giản hóa role

- Owner của project được xem quota, gửi yêu cầu Pro/Custom và rút yêu cầu còn
  `Pending`.
- Developer/Viewer được xem quota và lịch sử nhưng không thể gửi hoặc rút yêu
  cầu; user ngoài project tiếp tục nhận 404 để không lộ tenant.
- Chỉ Platform Admin được approve/reject hoặc gán Basic/Pro/Custom trực tiếp.
- Kiểm tra quyền được đặt ở cả route lẫn subscription service. Vì vậy code gọi
  service trực tiếp cũng không thể bỏ qua RBAC của giao diện Web.

### Hoàn thiện lifecycle yêu cầu

- Một project chỉ có một request `Pending`; project row lock giữ nguyên để
  chống hai request đồng thời trên PostgreSQL.
- Bổ sung nút **Rút yêu cầu** cho Owner. Request chuyển sang `Cancelled`, lưu
  người thực hiện, thời điểm và ghi chú thay vì bị xóa; Owner có thể gửi request
  mới ngay sau đó.
- Route hủy kiểm tra request thật sự thuộc project trong URL trước khi thay đổi,
  ngăn thao tác chéo project.
- Audit mới `SUBSCRIPTION_REQUEST_CANCEL`; các audit create/review/direct assign
  và history snapshot cũ/mới tiếp tục được giữ nguyên.
- Sau approve/direct assignment, project vẫn được đánh dấu chờ đồng bộ và tự
  đồng bộ `ResourceQuota`/`LimitRange` nếu Kubernetes quota sync được bật.

### File thay đổi

- `app/modules/subscriptions/service.py`: authorization phòng thủ hai lớp và
  nghiệp vụ rút request.
- `app/modules/projects/routes.py`: endpoint hủy có tenant isolation và audit.
- `app/templates/projects/subscription.html`: trạng thái Pending và nút rút yêu
  cầu chỉ dành cho Owner.
- `tests/test_phase_a51_subscriptions.py`: kiểm thử gọi service trái quyền,
  Owner cancel/resubmit và member bị từ chối.
- `docs/phase-a51-subscription-plans.md`: cập nhật workflow Owner/Platform Admin.

### Kiểm thử

- Regression A.5.1–A.5.4: **35/35 OK**.
- Full regression: **230/230 OK**; 7 test PostgreSQL integration được skip đúng
  thiết kế khi chưa truyền database an toàn có hậu tố `_test`.
- Không cần migration database; dùng lại trạng thái `Cancelled` và các trường
  reviewer đã có trong schema.

## Đơn giản hóa Owner và role thành viên (2026-11-30)

- Giữ Platform Admin là global role; mỗi project có đúng một Owner theo
  `owner_user_id`; member mới chỉ chọn Developer hoặc Viewer.
- Member mới mặc định Developer. Backend từ chối account chưa xác minh/Active và
  từ chối role Operator/Auditor/Project Admin dù request được gửi thủ công.
- Quyền `project:manage` và `member:manage` được khóa theo owner thật. Record
  legacy mang `project_admin` không thể trở thành Owner thứ hai.
- Operator/Auditor vẫn nằm trong catalog để không phá membership/database cũ,
  nhưng được ẩn khỏi form; role legacy có thể chuyển về Developer/Viewer.
- Bổ sung chuyển ownership có xác nhận mật khẩu: Owner mới nhận role nội bộ
  Project Admin, Owner cũ thành Developer và ghi audit
  `PROJECT_OWNER_TRANSFER`.
- Không cần migration database. Tài liệu chi tiết:
  `docs/project-role-simplification.md`.
- Acceptance Project/RBAC/API token: **24/24 OK**.
- Full regression: **226/226 OK**; 7 PostgreSQL integration test được skip ở
  lượt mặc định không truyền database `_test`.

## Hoàn thiện runtime PostgreSQL + Redis/Celery (2026-11-21)

### Database và công cụ cutover

- Viết lại `migrate_sqlite_to_postgres.py` theo nguyên tắc không phá hủy:
  mặc định chỉ preflight, source SQLite read-only, target PostgreSQL bắt buộc
  hoàn toàn trống và `--apply` phải xác nhận đúng tên database.
- Loại bỏ hoàn toàn hành vi `DROP SCHEMA public CASCADE` của script cũ.
- Script nhận biết Alembic revision của nguồn; với database legacy có
  `alembic_version` rỗng, revision được suy luận bằng các bảng/cột bắt buộc.
- Target được dựng đúng revision nguồn trước khi copy, sau đó nâng đến `head` để
  backfill Project, membership, RBAC, subscription và Kubernetes quota.
- Copy toàn bộ cột tương thích thay vì chỉ năm trường user cũ; chuẩn hóa
  JSON/Boolean/DateTime, cập nhật sequence và đối chiếu số record từng bảng.
- Diễn tập bằng bản `instance/app.db` hiện tại sang PostgreSQL mới thành công:
  **14 bảng/443 record nguồn**, gồm 3 application, 42 pipeline, 8 deployment,
  29 job, 91 audit và 2 user; schema đích đạt revision
  `0009_project_kubernetes_quotas` và backfill tạo 1 project/2 membership.

### Queue và xử lý đồng thời

- Tách hai giới hạn: `PIPELINE_MAX_QUEUED=100` kiểm soát hàng chờ;
  `PIPELINE_MAX_CONCURRENT=4` kiểm soát số pipeline thật sự `Running`.
- SQLite fallback dùng `BEGIN IMMEDIATE`; PostgreSQL dùng transaction advisory
  lock để nhiều worker không thể đồng thời claim vượt giới hạn.
- Celery task chạy trong Flask application context nên các bước deploy có thể
  dùng SQLAlchemy Project/RBAC/quota an toàn.
- Pipeline chưa có slot không bị mất: task Celery retry sau 5 giây và record
  vẫn giữ `Queued`.
- Đóng failure window giữa PostgreSQL commit và Redis publish: nếu publish lỗi,
  request vẫn giữ record durable; worker startup phát lại mọi run `Queued`.
  Atomic claim khiến delivery trùng trở thành no-op.
- Lease/heartbeat tiếp tục phát hiện worker chết; chỉ run `Running` hết lease
  mới chuyển `Interrupted`.

### Runtime production và tài liệu

- Kubernetes bỏ SQLite URL khỏi ConfigMap; `DATABASE_URL` và `REDIS_URL` chuyển
  sang Secret, worker đổi sang `python run_worker.py`.
- Bổ sung concurrency, queue bound, lease, heartbeat, Celery timeout,
  visibility timeout và result retention cho manifest production.
- Giữ một Pod tạm thời vì file secret store còn dùng PVC `ReadWriteOnce`, không
  phải vì database/queue; có thể tách/scale sau khi đưa secret sang Vault.
- Cập nhật kiến trúc, database migration, cloud/deployment runbook và
  backup/restore. Thêm `docs/postgresql-cutover.md` với preflight, apply,
  validation, smoke test và rollback.

### File thay đổi chính

- Runtime: `app/config.py`, `app/delivery_store.py`,
  `app/delivery_store_pg.py`, `app/worker.py`,
  `app/modules/pipeline/engine.py`, `app/ui/routes.py`.
- Cutover: `scripts/migrate_sqlite_to_postgres.py`.
- Kubernetes/config: `.env.example`, `Dockerfile`,
  `k8s/platform/configmap.yaml`, `deployment.yaml`, `secret.example.yaml`.
- Test: `tests/test_cloud_runtime.py`, `tests/test_phase4.py`,
  `tests/test_phase5_api.py`, `tests/test_postgres_backend.py`.
- Tài liệu: `README.md`, `docs/architecture.md`, `backup-restore.md`,
  `cloud-deployment.md`, `database-migrations.md`, `deployment-runbook.md`,
  `postgresql-cutover.md` và implementation log này.

### Kiểm thử

- Queue/worker/hardening trọng tâm: **32/32 OK**.
- PostgreSQL integration thật trên container PostgreSQL 16: **7/7 OK**, gồm
  CRUD, concurrency, exactly-once claim, lease recovery, queue/running capacity
  và webhook idempotency.
- Full regression: **222/222 OK**; 7 PostgreSQL integration test được skip đúng
  thiết kế ở lượt mặc định không truyền database `_test`.
- Kustomize render thành công. Server-side dry-run K3s chưa thể chạy vì máy ảo
  cloud hết credit/không truy cập được API server; đây là bước nghiệm thu còn
  lại, không ảnh hưởng kiểm thử local.

Tài liệu vận hành chi tiết: `docs/postgresql-cutover.md`.

## Phase A.5.4 — Dashboard quota và cảnh báo (2026-11-11)

### Kết quả triển khai

- Chuẩn hóa summary cho mười resource với used, limit, remaining, percentage,
  status, unit và giá trị hiển thị.
- Dùng chung ngưỡng `normal < 70%`, `warning >= 70%`, `critical >= 85%`,
  `exhausted >= 100%` cho Web và API; xử lý an toàn limit bằng 0.
- Nâng trang project thành dashboard progress bar, banner cảnh báo, quota còn
  lại, Kubernetes sync status và CTA nâng cấp.
- Ẩn form mới khi đã có request Pending; hiển thị trạng thái và phản
  hồi Admin.
- Lịch sử gói có chi tiết quota trước/sau.
- Platform Admin có bảng tổng quan, ưu tiên project exhausted/critical và
  không lặp thao tác load application cho từng project.
- API giữ `limits`/`usage` cũ và thêm `quota_summary`, `resources`,
  `upgrade_request`, không phá client hiện tại.
- `QUOTA_EXCEEDED` bổ sung remaining/exceeded_by và message đủ used, delta,
  projected, plan, limit; audit tiếp tục lưu structured details.

### Database và phạm vi

- Không cần migration mới; tái sử dụng subscription history và usage hiện có.
- Chưa lưu usage snapshot theo thời gian, gửi email alert hay tích hợp
  Prometheus; các phần này thuộc Phase C.

### Kiểm thử local

- Acceptance A.5.4: `7/7` test đạt.
- Regression A.5.1–A.5.4: `31/31` test đạt.
- Full regression: `217/217` test đạt; `6` test PostgreSQL integration được
  skip đúng thiết kế khi chưa cấu hình database `_test`.
- `compileall`, `pip check` và `git diff --check` đều đạt.

Tài liệu chi tiết: `docs/phase-a54-quota-dashboard.md`.

## Phase A.5.3 — Kubernetes ResourceQuota và LimitRange (2026-09-28)

### Kết quả triển khai

- Mỗi project có namespace DNS-label ổn định; application cùng tenant dùng chung
  namespace và application cũ lưu `legacy_namespace` khi migration.
- Sinh một ResourceQuota và một LimitRange theo effective subscription limits.
- Service, managed database và init Job đều có CPU/RAM request/limit.
- Plan change đánh dấu `Pending`; tự apply/verify khi Kubernetes sync được bật.
- Lưu status `Pending/Synced/Drifted/Error`, semantic desired/observed hash, thông
  báo lỗi và thời điểm sync.
- Worker bắt buộc đồng bộ quota trước khi xóa workload/deploy.
- Platform Admin có thể inspect drift hoặc sync lại từ Web; mọi thao tác có audit.
- Xóa application/workload chuyển sang label-scoped cleanup, không xóa namespace
  và không còn `delete pod --all`.
- API subscription trả namespace và trạng thái Kubernetes quota.

### Migration

- Revision `0009_project_kubernetes_quotas` thêm sync state, backfill namespace,
  bỏ unique application namespace và hỗ trợ downgrade khôi phục namespace cũ.
- Database trắng dựng được đến revision mới; schema checker và `alembic check`
  đều đạt.

### Kiểm thử local

- Acceptance A.5.3: `8/8` test đạt.
- Migration + A.5.1 + A.5.2: `22/22` test đạt.
- Regression Project/RBAC/Pipeline/Quota: `84/84` test đạt.
- Toàn bộ test suite: `210/210` test đạt, `6` test PostgreSQL được
  skip đúng thiết kế khi chưa cấu hình database `_test`.
- Database trắng migrate thành công đến `0009`; schema checker và
  `alembic check` đều đạt.

### Chờ runtime

- Chưa nghiệm thu server-side rejection trên K3s thật do máy ảo chưa sẵn sàng.
- Chưa kiểm tra cleanup các legacy namespace trên cluster cũ.

Tài liệu chi tiết: `docs/phase-a53-kubernetes-quotas.md`.

## Phase A.5.2 — Usage Calculator và Quota Validation (2026-09-25)

### Kết quả triển khai

- Tính usage theo project cho application, service/database, replica, CPU,
  memory, Ingress, PVC và storage.
- Chuẩn hóa Kubernetes CPU về millicore, memory/storage về MiB và từ chối
  quantity sai hoặc request lớn hơn limit.
- Chặn create trước khi lưu application/credential/secret nếu projected usage
  vượt plan.
- Chặn pipeline từ Web, REST API và GitHub webhook; worker kiểm tra lại ngay
  trước khi xóa workload cũ và deploy.
- Scale-up kiểm tra tổng quota và max replica của từng service. Scale-down luôn
  được phép khi giải phóng tài nguyên.
- Mutation cùng project dùng project row lock để tránh hai request đồng thời
  cùng tiêu thụ phần quota còn lại trên PostgreSQL.
- Persistence application chuyển sang atomic single-record upsert; update/scale
  một tenant không còn replace toàn bộ danh sách application của tenant khác.
- Lỗi `QUOTA_EXCEEDED` trả `used`, `requested`, `projected`, `limit`, plan và
  project; Web/audit dùng cùng details.
- Trang subscription và API hiển thị usage hiện tại bên cạnh limit.

### Kiểm thử local

- Acceptance A.5.2: **10/10 OK**.
- Regression liên quan quota, storage, pipeline, webhook, REST API và RBAC:
  **56/56 OK** ở lượt kiểm tra trọng tâm.
- Full regression: **201 tests OK**, 6 PostgreSQL integration tests được skip
  đúng thiết kế khi chưa cấu hình database có hậu tố `_test`.
- `compileall`, `pip check` và `git diff --check` đều đạt.

### Chưa thuộc A.5.2

- Chưa sinh Kubernetes `ResourceQuota` và `LimitRange`.
- Chưa có drift reconciliation giữa database và Kubernetes.
- Chưa có dashboard phần trăm/cảnh báo 70%, 85%, 100%.

Tài liệu chi tiết: `docs/phase-a52-quota-validation.md`.

## Phase A.5.1 — Subscription Plan (2026-09-25)

### Kết quả triển khai

- Thêm catalog Basic, Pro/VIP, Custom với limits application, service, replica,
  CPU request/limit, memory request/limit, Ingress, PVC và storage.
- Mỗi project có đúng một subscription và một snapshot effective limits; project
  hiện hữu/mới tự nhận Basic.
- Project Admin gửi yêu cầu Pro/Custom với lý do; member thường chỉ xem. Chặn
  nhiều request Pending cho cùng project và cô lập request giữa các tenant.
- Platform Admin approve/reject hoặc gán trực tiếp. Reject bắt buộc ghi lý do;
  gán trực tiếp hủy request Pending để không còn trạng thái mâu thuẫn.
- Mọi thay đổi plan/quota tạo history snapshot cũ/mới và audit có project ID.
- REST API đọc plan/limits theo cùng tenant boundary với Web và API token.

### Migration

- Revision `0008_subscription_plans` tạo bốn bảng subscription, seed ba plan,
  backfill Basic và `INITIAL_ASSIGNMENT` cho project hiện hữu.
- Schema checker và migration test đã được mở rộng cho revision mới.

### Kiểm thử local

- Test trọng tâm subscription, migration, REST API và API token: **33/33 OK**.
- Full regression: **191 tests OK**, 6 PostgreSQL integration tests được skip
  đúng thiết kế khi chưa cấu hình database có hậu tố `_test`.
- Migration đã qua chu trình upgrade → downgrade → upgrade.
- Database SQLite mới dựng được đến revision `0008_subscription_plans`;
  `manage_database.py check` và `alembic check` đều xác nhận schema đồng bộ.
- `compileall`, `pip check` và `git diff --check` đều đạt.

### Chưa thuộc A.5.1

- Chưa tính usage hiện tại.
- Chưa chặn create/deploy/scale bằng `QUOTA_EXCEEDED`.
- Chưa sinh Kubernetes `ResourceQuota`/`LimitRange`.

Tài liệu chi tiết: `docs/phase-a51-subscription-plans.md`.

## Hardening sau A.4 (2026-09-23)

- API mutation dùng session bắt buộc CSRF; chỉ Bearer request được miễn.
- Email verification resend khóa hàng user để chống concurrent token race.
- Scale kiểm tra replica `0..SCALE_MAX_REPLICAS`, không gọi Kubernetes với dữ
  liệu sai và không ghi sai desired state khi lỗi một phần.
- Token môi trường legacy mặc định bị tắt trong production, phải opt-in rõ ràng
  và mọi lần dùng đều có audit.
- Audit chuyển từ đọc/upsert toàn bộ lịch sử sang insert một event/transaction;
  event ID dùng UUID để an toàn giữa nhiều worker.
- IP audit/token lấy từ `remote_addr` đã qua trusted `ProxyFix`, không tin trực
  tiếp `X-Forwarded-For` từ client.

```text
Hardening target: 44 tests OK
Full regression:  184 tests OK, 6 PostgreSQL tests skipped
```

Chi tiết: `docs/phase-a4-hardening-review.md`.

## Phase A.4.3 — API token theo project (2026-09-21)

### Kết quả triển khai

- Thêm API token thuộc một user và đúng một project; token gốc chỉ hiển thị
  một lần, database chỉ lưu prefix và SHA-256 hash.
- Scope token không thể vượt permission RBAC lúc tạo. Khi gọi API, hệ thống lấy
  giao giữa scope và role hiện tại nên hạ role/disable membership có hiệu lực
  ngay với token cũ.
- Bearer principal bị khóa vào project của token. Token project A không thể
  liệt kê hoặc truy cập application/pipeline của project B.
- Hỗ trợ expiry, revoke, last-used time/IP và rate limit riêng từng token.
  Response phân biệt 401 credential sai, 403 thiếu quyền và 429 quá giới hạn.
- UI cho phép tạo/list/revoke token cá nhân, chọn scope và hạn sử dụng; không
  đưa raw token vào URL, flash, database hay audit.
- Audit đầy đủ `API_TOKEN_CREATE`, `API_TOKEN_USE`, `API_TOKEN_REVOKE` với
  token ID/project ID nhưng không chứa secret.
- Giữ `PLATFORM_API_TOKEN` cũ để tương thích tạm thời; token mới không có quyền
  Platform Admin toàn cục kể cả khi chủ token là Platform Admin.

### Migration và cấu hình

- Revision mới: `0007_project_api_tokens`.
- Bảng `api_tokens` có foreign key cascade tới user/project và index cho lookup,
  expiry, revocation.
- `scripts/manage_database.py check` kiểm tra toàn bộ cột mới.
- Cấu hình `API_TOKEN_RATE_LIMIT_PER_MINUTE`, mặc định 60 request/phút/token.

### Kiểm thử local

```text
API token + RBAC/API/migration target: 30 tests OK
Full regression:                       180 tests OK, 6 PostgreSQL tests skipped
Migration head:                        0007_project_api_tokens
Schema management check:               OK
alembic check:                         No new upgrade operations detected
Python compileall:                     OK
git diff --check:                      OK
```

### Chờ nghiệm thu trên máy ảo

- Chưa upgrade PostgreSQL runtime hoặc smoke test K3s vì máy ảo đang cài lại.
- Khi hạ tầng sẵn sàng cần backup, upgrade tới revision 0007, kiểm tra schema,
  test token thật và chuyển automation khỏi token môi trường legacy.

Tài liệu chi tiết: `docs/phase-a43-project-api-tokens.md`.

## Phase A.4.2 — RBAC theo project (2026-09-18)

### Kết quả triển khai

- Thêm mô hình chuẩn hóa `RBACRole`, `RBACPermission` và bảng nối
  `rbac_role_permissions`; mỗi `ProjectMembership` bắt buộc có một role.
- Thêm năm role project: Project Admin, Developer, Operator, Viewer, Auditor.
  Platform Admin tiếp tục là quyền toàn hệ thống và bypass project permission.
- Authorization service duy nhất cung cấp `has_permission()`,
  `permission_keys()` và membership lookup cho cả Web, REST API và UI.
- Backend kiểm tra permission tại resource boundary, không dựa vào việc UI đã
  ẩn nút. Các nhóm quyền đã áp dụng: application create/read/update/delete,
  deploy, rollback, scale, monitoring/log, audit và member management.
- Operator có thể deploy/restart/rollback/scale nhưng không sửa secret, xóa
  application hoặc quản lý thành viên. Auditor chỉ đọc audit của project đang
  chọn. Viewer không thể trigger pipeline qua API trực tiếp.
- Project Admin có thể chọn role lúc thêm member và đổi role sau đó. Owner bắt
  buộc giữ Project Admin, không thể bị demote, disable hoặc remove.
- UI hiển thị role theo active project và ẩn action theo permission. Một user có
  thể mang role khác nhau ở các project khác nhau.
- `GET /api/v1/projects` trả thêm `my_role` và danh sách `permissions` để client
  API dùng cùng policy với Web.
- Audit role change lưu old/new role, project và member; application/pipeline
  audit tự gắn `project_id` để Auditor không đọc event tenant khác.

### Migration và tương thích

- Thêm revision `0006_project_rbac` sau `0005_projects_memberships`.
- Migration tạo 12 permission, 5 system role, bảng association và
  `project_memberships.role_id` có foreign key/index.
- Backfill giữ quyền cũ: owner/Admin → Project Admin, Developer → Developer,
  Viewer → Viewer. Sau backfill mới chuyển `role_id` thành `NOT NULL`.
- Local/test bootstrap đồng bộ catalog idempotent; dữ liệu permission không phụ
  thuộc ID cố định nên tương thích sequence PostgreSQL.
- Compatibility cho application test legacy không có `project_id` được giữ;
  runtime sau migration 0005 vẫn luôn có project rõ ràng.

### Kiểm thử local

```text
RBAC acceptance:              5 tests OK
Migration/API/tenant target:  32 tests OK
Full regression:              174 tests OK, 6 PostgreSQL tests skipped
Migration head:               0006_project_rbac
Schema management check:      OK
alembic check:                No new upgrade operations detected
Python compileall:            OK
git diff --check:             OK
```

### Chờ nghiệm thu trên máy ảo

- Chưa chạy revision 0006 trên PostgreSQL runtime vì các máy ảo đang được cài
  lại. Chưa smoke test deploy/scale/rollback thật trên K3s.
- Khi môi trường sẵn sàng phải backup PostgreSQL, chạy upgrade/check, xác nhận
  mọi membership có role, rồi test ma trận quyền với ít nhất hai project.
- A.4.2 chưa tạo API token cá nhân/project-scoped; nội dung đó thuộc A.4.3.

Tài liệu chi tiết: `docs/phase-a42-project-rbac.md`.

## Phase A.4.1 — Project và thành viên (2026-09-18)

### Đợt rà soát đồng bộ và tối ưu

Sau khi hoàn thiện luồng chính, mã nguồn A.3–A.4.1 được rà soát lại theo phạm
vi tenant, số truy vấn và khả năng nâng cấp dependency. Các điều chỉnh gồm:

- gom truy vấn project membership thành một lần khi lọc danh sách application,
  loại bỏ kiểu N+1 (mỗi application phát sinh thêm một truy vấn);
- dùng lại danh sách project đã tải trong template context, không query hai lần
  cho selector và active project trên cùng request;
- project `Archived` bị loại khỏi phạm vi truy cập của cả member và Platform
  Admin trên luồng application, tránh trạng thái danh sách và detail lệch nhau;
- job gắn application được lọc theo project thay vì actor: đồng đội trong cùng
  project nhìn thấy job liên quan, còn job project khác không bị lộ; job hạ tầng
  không gắn application vẫn giữ nguyên giới hạn actor/Admin;
- refresh monitoring theo một project không còn tự đánh dấu alert đang firing
  của project khác thành `Resolved`;
- ẩn server/node metrics và biểu đồ hạ tầng dùng chung khỏi project member;
  application metrics theo project vẫn được giữ nguyên;
- tạo project/thêm membership xử lý cả unique race ở database, rollback session
  và trả lỗi nghiệp vụ thay vì làm request lỗi 500;
- mọi lần từ chối đổi trạng thái/xóa owner cũng được ghi audit `FAILED`;
- migration 0005 materialize danh sách application trước khi update JSONB trên
  cùng connection, tránh cursor PostgreSQL bị invalid trong lúc duyệt;
- A.3.2/A.3.3 chuyển khỏi API kiểm tra token đã deprecated của Flask-Security
  sang `check_and_get_token_status`, vẫn kiểm tra `fs_uniquifier`, email/password
  hash, hash token nội bộ, expiry và one-time use như trước.

### Kết quả triển khai

- Thêm mô hình `Project` và `ProjectMembership`; một user có thể thuộc nhiều
  project, membership có trạng thái Active/Disabled.
- Người tạo là owner; owner/Platform Admin thêm, kích hoạt, vô hiệu hóa hoặc xóa
  thành viên. Owner không thể bị disable/xóa.
- Thêm project selector trên topbar, lưu `active_project_id` trong session và
  kiểm tra lại membership ở backend mỗi request.
- Application mới bắt buộc gắn project hiện tại. Application list/detail cùng
  deployment, job, CI/CD, monitoring application/alert được scope theo project.
- API có `GET /api/v1/projects` và filter `project_id`; request tới project ngoài
  membership trả 403.
- Thêm audit cho tạo/chọn project và thay đổi membership.

### Migration và bảo toàn dữ liệu

- Thêm revision `0005_projects_memberships`.
- Tạo `projects`, `project_memberships`; thêm foreign key/index
  `applications.project_id`.
- Tạo `default-project`, chọn Admin đầu tiên làm owner, thêm toàn bộ user hiện
  hữu làm member và backfill toàn bộ application cũ.
- Cập nhật đồng thời normalized column và JSON/JSONB payload nên service cũ
  không mất `project_id` khi đọc.
- Migration test xác nhận legacy user/application, database trắng và vòng
  `head → base → head`.

### Kiểm thử ngày 2026-09-18

```text
Identity + tenant targeted:   35 tests OK
Full regression:              169 tests OK, 6 PostgreSQL tests skipped
Python compileall:            OK
Schema check revision 0005:   OK
alembic check:                No new upgrade operations detected
```

### Giới hạn môi trường

- PostgreSQL runtime tại `localhost:5432` chưa hoạt động nên revision 0005 chưa
  được áp dụng lên dữ liệu thật; không tuyên bố runtime migration đã nghiệm thu.
- Google Cloud/K3s hết credit không ảnh hưởng test A.4.1 local, nhưng chưa thể
  smoke test deployment sau khi chọn project.
- A.4.1 chưa phải RBAC chi tiết. Role/Permission theo membership thuộc A.4.2;
  project-scoped hashed API token thuộc A.4.3.

Tài liệu chi tiết: `docs/phase-a41-project-membership.md`.

## Phase A.3.3 — Bảo mật đăng nhập và khôi phục tài khoản (2026-09-18)

### Kết quả triển khai

- Thêm quy trình quên/đặt lại mật khẩu bằng email, thay trang “liên hệ Admin”
  trước đây.
- Token reset do Flask-Security ký, database chỉ giữ SHA-256, có hạn, dùng một
  lần và token cũ bị thu hồi khi gửi lại.
- Phản hồi forgot-password trung tính, không cho biết email có tồn tại hay trạng
  thái tài khoản.
- Thêm giới hạn theo IP bằng Flask-Limiter và cooldown/giới hạn theo user/IP
  trong database.
- Khóa hàng user khi tăng bộ đếm và tạo token để chống race condition giữa các
  request đồng thời trên PostgreSQL.
- Đếm đăng nhập sai theo cửa sổ thời gian; mặc định 5 lần/15 phút sẽ khóa tạm
  15 phút. Khóa tạm không ghi đè trạng thái `Locked`/`Disabled` của Admin.
- Đổi mật khẩu, reset bằng email hoặc Admin reset đều xoay `fs_uniquifier`, làm
  toàn bộ session cũ hết hiệu lực.
- Mật khẩu tạm do Admin tạo chuyển từ 8 ký tự hex sang
  `secrets.token_urlsafe(12)` và không được ghi vào audit.
- Bổ sung audit cho yêu cầu reset, kết quả reset và khóa tạm; raw token, mật
  khẩu và SMTP credential không xuất hiện trong log.

### Schema và migration

- Thêm revision `0004_account_recovery_security`.
- `users` thêm `failed_login_count`, `failed_login_window_started_at` và
  `locked_until`.
- Thêm `password_reset_tokens`, foreign key cascade và index cho user, hash,
  expiry, created time.
- `scripts/manage_database.py check` kiểm tra toàn bộ schema A.3.3.
- Migration test đã kiểm tra database trắng và vòng
  `head → base → head`, bao gồm downgrade `0004 → 0003`.

### Web/UI và cấu hình

- `/auth/forgot-password`: GET form, POST gửi yêu cầu với phản hồi trung tính.
- `/auth/reset-password`: kiểm tra token và nhận mật khẩu mới.
- Login có distributed IP rate limit và khóa tạm theo tài khoản.
- Change password logout phiên hiện tại và revoke các phiên còn lại.
- `.env.example` bổ sung TTL/cooldown/rate limit/lockout nhưng không chứa secret.

### Kiểm thử ngày 2026-09-18

```text
Migration + A.3.2 + A.3.3: 21 tests OK
Full regression:             159 tests OK, 6 PostgreSQL tests skipped
Python compileall:           OK
```

Acceptance A.3.3 bao phủ token một lần/hết hạn/bị sửa chữ ký, phản hồi chống dò
email, SMTP failure, resend cooldown, khóa tạm và hết khóa, đổi mật khẩu, mật
khẩu cũ bị từ chối và thu hồi nhiều session.

### Giới hạn môi trường hiện tại

- PostgreSQL runtime tại `localhost:5432` không hoạt động trong lần kiểm tra này,
  nên revision `0004` chưa được áp dụng lên database runtime.
- Google Cloud VM/K3s hết credit nên không thực hiện smoke test deployment; A.3
  không phụ thuộc cluster nhưng runtime Web/DB cần được bật lại để nghiệm thu.
- Gmail App Password chưa được cấu hình; SMTP thật chưa thể gửi ra ngoài. Mail
  transport đã được kiểm tra bằng backend `locmem`, còn nghiệm thu Gmail phải
  thực hiện sau khi người quản trị cung cấp secret qua `.env`/Secret.

Tài liệu chi tiết: `docs/phase-a33-account-security.md`.

## Phase A.3.2 — Refactor xác minh email bằng framework (2026-08-27)

### Quyết định sau thử nghiệm

- Giữ checkpoint an toàn tại commit
  `17dba183337240eddd0815d5fda11562493b2c5c` trên branch `khang`.
- Thử nghiệm độc lập trên branch `experiment/auth-framework`.
- Sau khi SQLite regression, PostgreSQL integration và runtime smoke test đạt,
  branch `khang` được fast-forward và push tại commit `272e34a`.
- Không thay toàn bộ route bằng Flask-Security vì sẽ gây rủi ro tương thích hash
  Werkzeug, session numeric hiện tại, trạng thái tài khoản riêng và audit/token
  revocation của Platform.
- Chọn tích hợp hybrid: Flask-Security-Too cho identity + token ký,
  Flask-Mailman cho email và Flask-Limiter + Redis cho rate limit.

### Thay đổi kỹ thuật

| Trước | Sau |
|---|---|
| Token ngẫu nhiên tự sinh | Token Flask-Security ký theo user identity + hash email |
| Chỉ kiểm tra hash registry | Kiểm tra đồng thời hash registry, hạn dùng, chữ ký, user và email |
| SMTP bằng `smtplib` tự viết | Flask-Mailman, email text/HTML, backend test `locmem` |
| Rate limit chỉ bằng query database | Thêm Flask-Limiter theo IP, Redis storage dùng chung đa replica |
| Session id là numeric user id | Session mới dùng `fs_uniquifier`, loader vẫn nhận session cũ |
| Regex email đơn giản | `email-validator` qua Flask-Security, sau đó lowercase nhất quán |

### Schema và migration

- Thêm revision `0003_auth_framework_foundation`.
- `users`: thêm `fs_uniquifier`, `active`, `confirmed_at`.
- Thêm `security_roles` và `security_user_roles` để đáp ứng SQLAlchemy datastore;
  đây chỉ là compatibility schema, không thay thế RBAC theo project ở A.4.
- Backfill user legacy bằng UUID riêng, đồng bộ `active` từ `status` và đánh dấu
  `confirmed_at` cho tài khoản Active; không sửa `password_hash`.
- Migration dùng batch operation và UUID từ Python nên chạy được cả SQLite test
  và PostgreSQL.
- `scripts/manage_database.py check` đã biết các bảng/cột mới.

### Cấu hình và production guard

- Giữ nguyên contract `SMTP_*`, ánh xạ sang `MAIL_*` của Flask-Mailman.
- `RATELIMIT_STORAGE_URI` mặc định lấy `REDIS_URL`; test dùng `memory://`.
- Production yêu cầu `SECURITY_PASSWORD_SALT` độc lập, tối thiểu 32 ký tự và
  không được trùng `FLASK_SECRET_KEY`.
- Register giới hạn 10 POST/giờ/IP; resend giới hạn 20 POST/giờ/IP, ngoài
  cooldown/giới hạn user/IP đã lưu trong database.

### File thay đổi

- Mới: `app/extensions.py`,
  `migrations/versions/0003_auth_framework_foundation.py`.
- Sửa: `.env.example`, `requirements.txt`, `app/__init__.py`, `app/config.py`,
  `app/models.py`, `app/modules/auth/routes.py`,
  `app/modules/auth/service.py`, `scripts/manage_database.py`, hai file test và
  tài liệu A.3.2.
- Xóa: `app/email_service.py`; Flask-Mailman thay thế transport tự viết.
- Không đưa thay đổi runtime `app/data/servers.json` vào phạm vi triển khai.

### Kiểm thử và trạng thái dữ liệu

- Acceptance mới kiểm tra token bị sửa chữ ký vẫn thất bại ngay cả khi hash
  database bị thay tương ứng.
- Kiểm tra HTTP 429 theo IP, Mailman `locmem`, production signing salt và
  backfill user legacy.
- Migration test thực hiện database trắng, `0002 → 0003`, backfill và vòng
  `head → base → head` thành công.
- Full regression đạt; số liệu chính xác của lần chạy cuối được ghi trong tài
  liệu `docs/phase-a32-email-verification.md`.
- Ngày 2026-08-28, `platform_test` nâng `0002 → 0003`, 6/6 PostgreSQL
  integration test đạt; vòng rollback `0003 → 0002 → 0003` cũng đạt.
- Runtime `platform` được xác nhận ở revision `0003`, còn đủ 2 user, 3
  application, 44 pipeline run và 10 deployment. `admin`/`dev` đều Active,
  identity field đã backfill đầy đủ.
- Backup runtime: `instance/platform-pre-auth-framework-20260828-130120.dump`,
  SHA-256
  `384ccddff7e89ee2efacc94d4f50e9f26b5c23db8d8dc14222ebb679ee97b18f`.
- Smoke HTTP đạt cho health, readiness, register/login, dashboard và application
  list; đăng nhập legacy thành công, ba application cũ còn đủ. Celery worker kết
  nối Redis và ready với concurrency 4.

### Rollback

- Code checkpoint: `17dba183337240eddd0815d5fda11562493b2c5c`.
- Schema rollback: downgrade về `0002_account_email_verification` trước khi quay
  lại code cũ, hoặc phục hồi PostgreSQL backup.

## Phase A.3.2 — Lần triển khai thủ công ban đầu (checkpoint, 2026-08-27)

> Phần dưới ghi lại trạng thái trước refactor để đối chiếu. Implement hiện tại
> dùng framework theo mục phía trên; `app/email_service.py` đã được thay thế.

### Thay đổi schema

- Thêm revision `0002_account_email_verification`.
- `users` có thêm `email`, `status`, `email_verified_at`, `status_changed_at`.
- Thêm bảng `email_verification_tokens` với foreign key cascade, hash unique,
  thời hạn, thời điểm sử dụng, thời điểm tạo và IP yêu cầu.
- Hai user legacy (`admin`, `dev`) được giữ `Active`, email `NULL`; không tạo
  email giả và không buộc xác minh lại sau migration.

### Backend và bảo mật

- Đăng ký mới tạo user `PendingVerification`; chỉ `Active` mới đăng nhập được.
- Email được chuẩn hóa lowercase và kiểm tra unique; đăng nhập hỗ trợ username
  hoặc email.
- Token ngẫu nhiên 256 bit, database chỉ giữ SHA-256; token một lần, có hạn và
  token cũ bị thu hồi khi resend.
- Resend có cooldown, giới hạn theo user/IP và phản hồi trung tính để chống dò
  email.
- SMTP hỗ trợ STARTTLS hoặc SSL, optional authentication và timeout; exception
  không lộ host, username hay password.
- SMTP lỗi không rollback tài khoản/token đã tạo.
- Session của tài khoản không còn `Active` bị từ chối và xóa.
- Production bắt buộc public URL HTTPS, `SMTP_HOST` và `SMTP_FROM`.

### Web/UI và audit

- Form đăng ký có email; trang chờ xác minh và trang gửi lại email.
- Login hiển thị trạng thái chưa xác minh và liên kết resend.
- Admin user list hiển thị email, trạng thái tài khoản.
- Audit các sự kiện đăng ký, gửi/resend, xác minh, từ chối login/session; không
  ghi raw token hoặc SMTP credential.

### File chính

- `migrations/versions/0002_account_email_verification.py`
- `app/models.py`
- `app/email_service.py`
- `app/modules/auth/service.py`
- `app/modules/auth/routes.py`
- `app/templates/auth/{register,verification_sent,resend_verification,login}.html`
- `tests/test_phase_a32_email_verification.py`
- `docs/phase-a32-email-verification.md`

### Migration production và backup

- Backup trước migration:
  `instance/platform-pre-a32-20260827-114952.dump`, mode `0600`, PostgreSQL
  custom format, SHA-256
  `12ed2ae9ba7dbc077c5d6166b4315ae330793909cf555eb3516202ca130a0e0d`.
- Nâng PostgreSQL `0001_platform_baseline → 0002_account_email_verification`
  bằng transactional DDL.
- `alembic check`: không có schema drift.
- Sau migration còn đủ 3 application, 44 pipeline run, 10 deployment, 108
  audit log, 2 user; bảng token ban đầu có 0 record.
- `/healthz`, `/readyz`, `/auth/register` đều trả 200; ba application vẫn là
  `ctu-cinema`, `demo-nginx`, `map`.

### Kiểm thử

- 7 test A.3.2: đăng ký/xác minh/login, token dùng lại, token hết hạn, SMTP lỗi,
  resend rate limit, chống dò email, Locked session/login, SMTP TLS/login và
  production configuration.
- Toàn bộ suite: 147 test đạt; 6 PostgreSQL test skip khi không cấu hình `_test`.
- PostgreSQL integration riêng: 6/6 đạt sau migration `0002`.
- PostgreSQL `platform_test`: downgrade `0002 → 0001 → 0002` thành công và số
  application không đổi.
- SMTP thật chưa được cấu hình; transport được kiểm chứng bằng SMTP mock, không
  có email ngoài hệ thống được gửi trong lần triển khai này.

## Phase A.3.1 — Alembic và database baseline (2026-08-27)

- Thêm Alembic và revision `0001_platform_baseline`, bao phủ `users` cùng 10
  bảng delivery hiện hữu.
- Database mới được dựng hoàn toàn bằng `python scripts/manage_database.py upgrade`.
- Database hiện hữu được kiểm tra bảng/cột rồi `adopt-existing`; thao tác chỉ
  ghi `alembic_version`, không tạo lại bảng hoặc sửa dữ liệu nghiệp vụ.
- Web và worker PostgreSQL không còn tự tạo schema. Cả hai từ chối chạy khi
  revision chưa ở `head`; `/readyz` cũng kiểm tra migration revision.
- Autogenerate bảo vệ các bảng SQLAlchemy Core khỏi bị đề xuất drop.
- Script migration SQLite → PostgreSQL chuyển sang dựng schema bằng Alembic.
- Thêm runbook backup, upgrade, check và downgrade tại
  `docs/database-migrations.md`.

Nghiệm thu:

- PostgreSQL hiện hữu ở revision `0001_platform_baseline` và `alembic check`
  không phát hiện schema drift.
- Sau khi adopt còn đủ 3 application (`ctu-cinema`, `demo-nginx`, `map`), 44
  pipeline run, 10 deployment, 108 audit log và 2 user.
- Backup trước baseline:
  `instance/platform-pre-alembic-20260827-104528.dump` (PostgreSQL custom dump,
  SHA-256 `f039b8e2d3bc79df90f996789ac05a0f536a3ca934cdebd1e1d69c7cd9c003c3`).
- Toàn bộ 140 test mặc định đạt (6 PostgreSQL test được skip khi không cấu hình
  database `_test`); chạy riêng PostgreSQL integration đạt 6/6. Migration còn
  được kiểm tra riêng trên SQLite trắng và bằng vòng downgrade → upgrade.

> Ngày: 2026-08-25
> Phạm vi: Control Plane — **PostgreSQL + Redis + Celery + Realtime (SSE) + REST API**
> Tài liệu thiết kế: `docs/phase-a-postgresql-redis-design.md`

Ghi chép chi tiết những gì đã nâng cấp trong lần code này (đã bao gồm cả
di trú PostgreSQL).

---

## 1. Tóm tắt nâng cấp

| Hạng mục | Trước | Sau |
|---|---|---|
| Delivery store | SQLite (`sqlite3` thô) | **PostgreSQL (JSONB)** + SQLite fallback cho test/dev |
| Task queue | SQLite claim loop (`pipeline_worker.py`) | **Celery + Redis** (có fallback về SQLite) |
| Realtime deploy | Không có — bấm Deploy phải refresh tay | **Redis Pub/Sub + SSE** (`/api/v1/pipeline/<id>/events`) |
| API điều khiển | Không có (chỉ UI routes) | **REST `/api/v1/*`** (token + session) |
| Dependency | Flask, SQLAlchemy, gunicorn | + `celery[redis]`, `redis`, `psycopg2-binary` |

**Quyết định công nghệ (theo thiết kế đã chốt):**
- **Celery** làm queue (D3), **Redis** làm broker + pub/sub (D3/D4), **SSE** làm realtime (D4).
- **PostgreSQL** (D1/D2/D6) qua facade pattern — giữ nguyên 100+ test SQLite không đổi.

---

## 2. File mới

### `app/redis_client.py`
Lazy Redis client. `get_redis()` resolve 1 lần, ping thử, trả `None` nếu
`REDIS_URL` không đặt hoặc Redis không tới được → mọi helper thành no-op.
Giúp dev/test (không có Redis) và SQLite fallback vẫn chạy bình thường.

- `redis_url()`, `get_redis()`, `is_available()`
- `publish(channel, payload)` — publish JSON, silent-fail.
- `subscribe(channel)` — generator đọc pub/sub (dùng cho SSE).

### `app/realtime.py`
Publisher sự kiện pipeline theo envelope ở design doc §8:
`pipeline.stage`, `pipeline.status`, `pipeline.log`. Channel `platform:pipeline:{run_id}`.
Tất cả đều no-op khi không có Redis.

### `app/worker.py`
Celery app `platform`:
- `run_pipeline(pipeline_run_id)` — task chạy `_run_pipeline_safely` (giữ nguyên engine).
- `@worker_ready` — gọi `recover_interrupted_pipeline_runs()` khi worker khởi động
  (tương đương `PipelineWorker.prepare()` của SQLite fallback).
- `task_acks_late=True`, `prefetch_multiplier=1`, concurrency đọc từ
  `PIPELINE_MAX_CONCURRENT` (mặc định 4).

Chạy worker: `celery -A app.worker.celery_app worker --concurrency=4 --loglevel=info`

### `app/modules/api/__init__.py` + `routes.py`
Blueprint `api` (`/api/v1`). Reuse service layer hiện có.

Auth:
- `Authorization: Bearer <PLATFORM_API_TOKEN>` → admin principal (chỉ khi biến env được đặt).
- Khác → Flask-Login session.
- Error handler JSON cho 401/403/404.

Endpoints:
- `GET /api/v1/health` (không cần auth)
- `GET /api/v1/servers` (Admin)
- `GET /api/v1/applications` (theo scope)
- `GET /api/v1/applications/<id>`
- `POST /api/v1/applications/<id>/pipeline` (trigger, 202)
- `GET /api/v1/applications/<id>/pipeline`
- `GET /api/v1/pipeline/<run_id>`
- `GET /api/v1/pipeline/<run_id>/events` (**SSE realtime**)
- `GET /api/v1/monitoring/metrics`

### `tests/test_phase5_api.py`
11 test mới phủ: auth API (token/session/scope), trigger+read pipeline, SSE
(stream fallback polling khi không có Redis), `get_pipeline_run`/
`mark_pipeline_running`, realtime no-op, và enqueue Celery khi Redis available.

---

## 3. File sửa đổi

### `app/delivery_store.py`
Thêm 2 hàm (không đổi chữ ký hiện tại, không ảnh hưởng test cũ):
- `get_pipeline_run(run_id, path=None)` — đọc 1 run theo id (Celery dùng).
- `mark_pipeline_running(run_id, worker_id, path=None)` — chuyển Queued→Running,
  ghi `worker_id`/`claimed_at`/`attempt` (mirror metadata của claim loop cũ).

### `app/modules/pipeline/engine.py`
- Import `pipeline_stage`, `pipeline_status` từ `app.realtime`.
- `_update_stage`: publish `pipeline.stage` sau mỗi lần đổi trạng thái stage.
- `_stop_failed_pipeline` & kết thúc pipeline: publish `pipeline.status`.
- `trigger_pipeline`: nếu Redis available → `run_pipeline.delay(run_id)` (Celery),
  ngược lại giữ nguyên SQLite queue; publish `pipeline.status=Queued`.

### `app/__init__.py`
- Import + đăng ký `api_bp`.

### `app/security.py`
- `validate_csrf` bỏ qua blueprint `api` (API không dùng form; tự auth/scope check).

### `requirements.txt`
- Thêm `celery[redis]>=5.3,<6.0`, `redis>=5.0,<7.0`.

---

## 4. PostgreSQL — di trú delivery store (đã hoàn thành)

### `app/delivery_store_pg.py` (mới)
Backend PostgreSQL dùng **SQLAlchemy Core + psycopg2**, mirror toàn bộ public API
của `delivery_store`:

- `payload TEXT` → **`JSONB`** (đọc lại bằng `payload::text` + `json.loads`).
- `BEGIN IMMEDIATE` → **`SELECT ... FOR UPDATE SKIP LOCKED`** (claim) và
  **`pg_advisory_xact_lock`** (reserve + cấp version deployment).
- `INSERT OR REPLACE`/`INSERT OR IGNORE` → **`ON CONFLICT ... DO UPDATE/DO NOTHING`**.
- Bỏ `PRAGMA` (PostgreSQL tự quản WAL + FK).

### `app/delivery_store.py` — facade/dispatch
- Thêm `_use_postgres(path)`: chọn PG khi `DATABASE_URL` là postgres **và** không
  có `path` tường minh. `path` tường minh luôn là SQLite → 100+ test không đổi.
- Mỗi hàm public thêm guard `if _use_postgres(path): return _pg_backend().<fn>(...)`.
- Private helper SQLite (`_connect`, `_upsert_*`) giữ nguyên.

### `docker-compose.yml` (mới)
`postgres:16-alpine` + `redis:7-alpine` cho dev/integration test.

### `tests/test_postgres_backend.py` (mới)
4 test integration (CRUD, claim/reserve limit, version monotonic đa luồng,
webhook idempotent). Tự **skip** khi `DATABASE_URL` không phải postgres.

### Kiểm chứng end-to-end
Boot app với `DATABASE_URL=postgresql+psycopg2://...`:
`/readyz` → `database: ok`, user seeded vào PG (admin/dev/viewer),
`_use_postgres(None) == True`.

---

## 5. Kiểm thử

- `python -m unittest discover -s tests` → **127/127 OK** (123 + 4 PG test; 4 PG test skip khi không có `DATABASE_URL`).
- PG integration: `DATABASE_URL=... python -m unittest tests.test_postgres_backend` → **4/4 OK** (chạy trên container PostgreSQL thật).
- Smoke Celery eager mode: task `run_pipeline` mark Running → gọi engine → trả status.
- Không regression trên Phase 0–4, cloud runtime, server delete.

---

## 6. Cách chạy (production)

```bash
# web (nhiều replica được phép)
gunicorn -w 4 -b 0.0.0.0:8000 run:app

# worker (thay python -m app.pipeline_worker)
celery -A app.worker.celery_app worker --concurrency=4 --loglevel=info
```

```env
DATABASE_URL=postgresql+psycopg2://platform:...@postgres:5432/platform
REDIS_URL=redis://redis:6379/0
PLATFORM_API_TOKEN=<token-cho-machine-clients>
PIPELINE_MAX_CONCURRENT=4
```

---

## 7. Chính thức chuyển hệ thống sang PostgreSQL (2026-08-25)

### 7.1 Thay đổi

| File | Thay đổi |
|---|---|
| `.env` | Thêm `DATABASE_URL=postgresql+psycopg2://platform:platform@localhost:5432/platform` và `REDIS_URL=redis://localhost:6379/0` |
| `scripts/migrate_sqlite_to_postgres.py` | **Mới** — script migration một lần SQLite → PostgreSQL |
| `.venv/` | Cài thêm `celery[redis]`, `redis`, `psycopg2-binary` (venv người dùng) |
| `docker-compose.yml` | (đã có) postgres:16-alpine + redis:7-alpine |

### 7.2 Dữ liệu đã di trú (SQLite `instance/app.db` → PostgreSQL)

| Bảng | Số bản ghi |
|---|---|
| applications | 3 (`demo-nginx`, `map`, `ctu-cinema`) |
| application_services | 4 |
| pipeline_runs / pipeline_stages | 42 / 252 |
| deployments / deployment_services | 8 / 11 |
| jobs | 29 |
| audit_logs | 91 |
| users | 2 (`admin` id=1, `dev` id=2 — giữ nguyên id + password hash scrypt) |
| delivery_migrations | 1 (marker, chặn JSON re-import) |

### 7.3 Quy trình migration

1. Đọc toàn bộ dữ liệu từ SQLite (dùng `list_*` với `path=instance/app.db` để ép SQLite).
2. `DROP SCHEMA public CASCADE` + tạo lại schema trên PostgreSQL (xóa dữ liệu test cũ).
3. Ghi delivery data qua backend PG (`replace_applications`, `upsert_pipeline_run`, `update_deployment_record`, `replace_jobs`, `replace_audit_logs`).
4. Tạo bảng `users` qua SQLAlchemy `db.create_all()`, insert 2 user giữ nguyên id + hash, rồi `setval` sequence.
5. Ghi marker `phase1-json-import-v1` để app không re-import JSON lúc boot.

### 7.4 Kiểm chứng sau chuyển đổi

- `/readyz` → `database: ok · data_directory: ok · status: ready`
- `/healthz` → `ok`
- `/applications` → **200**, hiển thị đủ 3 app
- `/api/v1/applications` → **200**, `['demo-nginx', 'map', 'ctu-cinema']`
- password hash `admin`/`dev` khớp 100% giữa SQLite và PostgreSQL (đăng nhập giữ nguyên)

### 7.5 Lưu ý vận hành

- SQLite `instance/app.db` **được giữ nguyên** làm backup (không xóa).
- Pipeline queue giờ qua Celery + Redis: cần chạy worker riêng
  `celery -A app.worker.celery_app worker --concurrency=4 --loglevel=info`
  (tương đương `python -m app.pipeline_worker` trước đây).
- Muốn rollback về SQLite: xóa 2 dòng `DATABASE_URL`/`REDIS_URL` trong `.env` rồi restart.

---

## 8. Tối ưu & kiểm tra lần 2 (2026-08-25)

### 8.1 Vấn đề phát hiện & xử lý

| # | Vấn đề | Mức độ | Xử lý |
|---|---|---|---|
| 1 | `delivery_store_pg._engine()` tạo engine mới mỗi lần gọi → rò rỉ connection pool (PostgreSQL lên tới **26 connections** chỉ với web + 1 worker) | Cao | Cache engine thành **singleton** (`pool_size=5`, `max_overflow=10`, `pool_recycle=3600`) → còn **9 connections** |
| 2 | API dùng bearer token gọi `find_accessible_application(..., current_user)` — `current_user` là anonymous → token hợp lệ vẫn bị trả **404** | Cao | Thêm `_ApiPrincipal` + `_principal()`: token → admin principal; thay `current_user` bằng `_principal()` ở mọi access check |
| 3 | `app/worker.py` đặt `load_dotenv()` ở module level → khi `engine.trigger_pipeline` import `app.worker`, nó load `.env` làm lệch test (test chạy SQLite bị dispatch sang PG) | Cao | Bỏ `load_dotenv()` khỏi `app/worker.py`; tạo **`run_worker.py`** (entry script load `.env` trước khi start Celery) |

### 8.2 Kết quả kiểm chứng

- Test suite: **128/128 OK** (thêm 1 test bearer-token access; 4 test PG skip khi không có `DATABASE_URL`).
- PostgreSQL connections: **26 → 9** (hết rò rỉ).
- Bearer token giờ truy cập application đúng: `GET /api/v1/applications/demo-nginx` → 200 (trước là 404).
- Web `/readyz` → `database: ok`; Celery worker chạy qua `python run_worker.py`.

### 8.3 Cách chạy worker (mới)

```bash
python run_worker.py   # load .env rồi start Celery (khuyến nghị)
```

---

## 9. Phase A.1 — Đợt 1: an toàn đa worker (2026-08-25)

### 9.1 Atomic execution gate

- `mark_pipeline_running()` giờ claim nguyên tử duy nhất khi run còn `Queued`.
- Celery redelivery hoặc hai worker nhận cùng `run_id`: chỉ một worker claim
  thành công; worker còn lại trả `not_claimed` và không chạy pipeline.
- Cả SQLite fallback và PostgreSQL đều giữ cùng contract để unit test không lệch
  production.

### 9.2 Worker lease và heartbeat

- Khi claim, run lưu `worker_id`, `claimed_at`, `heartbeat_at`,
  `lease_expires_at` và tăng `attempt`.
- Heartbeat chỉ cập nhật ba trường lease trực tiếp trong JSON/JSONB, không ghi
  lại payload cũ nên không thể làm mất stage/log cập nhật đồng thời.
- `worker_ready` không còn đóng toàn bộ run `Running`; chỉ run có lease hết hạn
  mới chuyển `Interrupted`. Run legacy không có lease được giữ nguyên để tránh
  nhận nhầm là worker chết.
- Cấu hình: `PIPELINE_LEASE_SECONDS=300`,
  `PIPELINE_HEARTBEAT_SECONDS=30`.

### 9.3 Bằng chứng kiểm thử

- Phase A API/worker tests: **15/15 OK**.
- Full SQLite regression: **131 tests OK**, 4 PostgreSQL integration tests skip
  đúng thiết kế khi không đặt `DATABASE_URL`.
- PostgreSQL thật: **6/6 OK**, gồm claim đồng thời hai thread chỉ một thành
  công, owner-only lease renewal, lease expiry recovery, version concurrency và
  webhook idempotency.
- PostgreSQL integration chỉ chạy khi có `POSTGRES_TEST_DATABASE_URL` và tên
  database kết thúc bằng `_test`; test từ chối database runtime để tránh
  `replace_applications()` xóa dữ liệu vận hành.

---

## 10. Phase A.2 — Hardening nền tảng dùng chung (2026-08-26)

### 10.1 Mục tiêu và phạm vi

Đợt này không thêm module nghiệp vụ mới. Thay đổi tập trung vào đường đi chung
của Web, REST API và Celery worker: kiểm tra cấu hình, readiness dependency,
correlation ID, hợp đồng lỗi API và giới hạn tài nguyên task.

### 10.2 Thay đổi theo vấn đề

| # | Trước tối ưu | Sau tối ưu | File |
|---|---|---|---|
| 1 | Production vẫn có thể khởi động với SQLite hoặc không có Redis | Khi `PLATFORM_ENV=production`, hệ thống từ chối khởi động nếu không dùng PostgreSQL, thiếu Redis, cookie không secure hoặc còn secret mặc định | `app/config.py` |
| 2 | Bearer token ngắn có thể được chấp nhận trong production | Token được cấu hình phải dài tối thiểu 32 ký tự; token rỗng vẫn cho phép tắt machine authentication | `app/config.py` |
| 3 | `/readyz` chỉ kiểm tra database và thư mục dữ liệu | Nếu `REDIS_URL` được đặt, readiness ping Redis thật; Redis hỏng trả HTTP 503 nên load balancer không chuyển traffic vào instance chưa sẵn sàng | `app/__init__.py`, `app/redis_client.py` |
| 4 | Khó nối một lỗi UI/API với access log | Mỗi request có `X-Request-ID`, `Server-Timing` và một access log gồm method/path/status/duration/request_id | `app/observability.py`, `app/__init__.py` |
| 5 | API success/error không mang mã truy vết | Envelope API giữ `data/error` để tương thích và thêm `meta.request_id`; error hỗ trợ `details` có cấu trúc | `app/modules/api/routes.py` |
| 6 | Pipeline task có thể giữ worker vô hạn; result backend tăng không giới hạn | Thêm soft/hard time limit, Redis visibility timeout, broker reconnect vô hạn và TTL cho Celery result | `app/worker.py` |
| 7 | Cấu hình mẫu để concurrency bằng 1 | Mẫu mới dùng 4 worker slot và khai báo đầy đủ lease, heartbeat, task timeout, visibility timeout, result expiry | `.env.example` |
| 8 | Chưa có regression test riêng cho hardening | Thêm 5 test cho production guard, request ID, Redis readiness và Celery safety | `tests/test_phase_a_hardening.py` |

### 10.3 Hợp đồng HTTP mới

Mọi response Web/API có hai header:

- `X-Request-ID`: dùng lại giá trị client gửi nếu hợp lệ, nếu không tự sinh UUID.
- `Server-Timing: app;dur=<milliseconds>`: thời gian xử lý trong Flask.

REST API giữ tương thích với client cũ:

```json
{
  "data": {},
  "error": null,
  "meta": {
    "request_id": "acceptance-request-1"
  }
}
```

Khi lỗi, `data=null`; `error` gồm `code`, `message` và có thể có
`details`. Người vận hành dùng `meta.request_id` để tìm đúng access log.

### 10.4 Cấu hình mới và giá trị mặc định

| Biến | Mặc định | Ý nghĩa |
|---|---:|---|
| `PIPELINE_MAX_CONCURRENT` | 4 trong file mẫu | Số task chạy đồng thời trên một worker |
| `PIPELINE_TASK_SOFT_TIME_LIMIT` | 3300 giây | Báo timeout mềm để task có cơ hội kết thúc |
| `PIPELINE_TASK_TIME_LIMIT` | 3600 giây | Worker cưỡng chế dừng task quá hạn |
| `CELERY_VISIBILITY_TIMEOUT` | 7200 giây | Thời gian Redis giữ task đã giao trước khi redelivery |
| `CELERY_RESULT_EXPIRES` | 86400 giây | Xóa result Celery sau 24 giờ |

Ràng buộc: hard time limit luôn lớn hơn soft time limit trong `Config`.
Lease/heartbeat vẫn là cơ chế phục hồi trạng thái pipeline bền vững; Celery
timeout là lớp bảo vệ tài nguyên bổ sung.

### 10.5 Kiểm thử và bằng chứng

- Targeted hardening + API regression: **20/20 OK**.
- Full suite: **138 tests**, **OK**, **6 skipped** (PostgreSQL integration chỉ
  chạy khi đặt `POSTGRES_TEST_DATABASE_URL` trỏ tới database `*_test`).
- Lần chạy đầu dùng biến `TEMP` của Windows/WSL làm 2 test chmod/path thất bại.
  Chạy lại với `TMPDIR=/tmp TEMP=/tmp TMP=/tmp` đạt toàn bộ; đây là khác biệt
  filesystem của môi trường test, không phải lỗi nghiệp vụ.
- `git diff --check`: không có lỗi whitespace.

### 10.6 Hạng mục chủ động chưa đưa vào đợt này

Các việc sau cần một đợt thiết kế/migration riêng, không ghép vào hardening để
tránh rủi ro dữ liệu đang phát triển:

- Alembic và migration version cho cả bảng SQLAlchemy lẫn delivery schema.
- API token đa người dùng lưu dạng hash, scope và expiry trong PostgreSQL.
- Pagination/retention job, audit log, pipeline và deployment.
- Cancel pipeline đang chạy và retry policy phân loại theo lỗi.
- Chuẩn hóa toàn bộ status legacy trong dữ liệu cũ.

Đây là backlog Phase A.3; ưu tiên tiếp theo nên là Alembic + pagination/retention,
sau đó mới token registry và pipeline cancellation.
