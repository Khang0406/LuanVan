# Phase 1 — Ổn định luồng deploy GitHub

## Mục tiêu

Luồng tạo application dành cho người dùng chỉ nhận GitHub repository. Platform
phân tích repository, build các service thuộc source, giữ các backing service
nội bộ, triển khai lên K3s, kiểm tra rollout và cung cấp HTTPS cho Web/API.

## Thay đổi chính

### Luồng GitHub-only

- Form không còn lựa chọn tạo application trực tiếp từ Docker image.
- Backend ghi đè `source_type=github`, vì vậy request sửa thủ công cũng không
  thể mở lại luồng Docker image.
- Application cũ dùng image vẫn được đọc, deploy và rollback để không phá dữ
  liệu lịch sử.

### Phân tích repository

Thứ tự nguồn phân tích:

1. `platform.yaml` hoặc `platform.yml`;
2. Docker Compose;
3. các Dockerfile;
4. marker framework như `package.json`, `requirements.txt`, `pom.xml`.

Kết quả phân loại:

- `web`: có Kubernetes Service, chỉ có Ingress khi `public=true`;
- `worker`: không có Service và Ingress;
- `internal`: có ClusterIP Service nhưng không có Ingress;
- MySQL/PostgreSQL: managed database bằng StatefulSet/PVC/ClusterIP;
- Redis từ Compose: internal service dùng image nền, không build/push lại.

### Public route và port

- Người dùng chọn Public HTTPS hoặc Chỉ nội bộ cho Web/API.
- Có thể nhập public path, ví dụ `/booking` cho `booking.war`.
- Ingress luôn trỏ tới cùng port của Kubernetes Service và `targetPort` của
  container.
- Worker, database và Redis bị cưỡng chế private, kể cả khi form gửi `public`.

### Health probe

- Web/API và internal service mặc định có startup, readiness và liveness TCP
  probe trên container port.
- Có thể chọn HTTP probe và khai báo health path.
- Worker mặc định không có probe nếu không có endpoint phù hợp.
- Managed database dùng startup/readiness TCP probe riêng.

### Node.js và Next.js runtime

- Không còn cố định mọi project ở `node:18-alpine`.
- Thứ tự nhận phiên bản là `.nvmrc`, `.node-version`, `engines.node` trong
  `package.json`, yêu cầu của Next.js, rồi mới tới mặc định Node 20.
- Next.js `latest` hoặc phiên bản từ 16 được bảo đảm Node tối thiểu 20.9.
- Dockerfile tự sinh dùng multi-stage build: cài dependency, chạy
  `npm run build --if-present`, loại dev dependency và tạo runtime image với
  `NODE_ENV=production`.
- Dockerfile có sẵn dùng Node thấp hơn yêu cầu bị dừng tại BUILD với mã
  `RUNTIME_VERSION_INCOMPATIBLE`, thay vì đợi container crash sau deploy.
- Pipeline ghi nguồn quyết định runtime vào activity log để có thể kiểm tra lại.

### Celery Worker

- Production manifest chạy `pipeline-worker` cùng Web và tự restart bằng
  Kubernetes.
- Máy demo local có `scripts/install_user_services.py` để cài
  `platform-web.service`, `platform-worker.service` và `platform.target` dưới
  systemd user.

## Kiểm thử tự động

`tests/test_phase1_stabilization.py` kiểm tra:

- Compose nhận đúng Web, PostgreSQL và Redis;
- Redis không public và không bị build/push;
- Node runtime được nhận từ version file/`engines.node`/Next.js;
- Next.js có production build và runtime image đúng phiên bản;
- cấu hình Node không tương thích bị từ chối trước Docker build;
- public path, probe và port được truyền nhất quán vào manifest;
- chỉ Web sinh Ingress; Redis chỉ sinh ClusterIP.

Chạy hồi quy:

```bash
python -m unittest tests.test_phase1_stabilization \
  tests.test_phase_b1_networking tests.test_phase2 \
  tests.test_phase1_pipeline tests.test_phase_a41_projects \
  tests.test_phase_a52_quota_validation tests.test_phase_a53_kubernetes_quotas
```

## Nghiệm thu live

Một lần nghiệm thu hoàn chỉnh cần lưu bằng chứng cho:

1. SOURCE clone đúng commit;
2. BUILD chỉ build service thuộc source;
3. TEST kiểm tra container;
4. PUSH lưu image digest;
5. DEPLOY tạo workload/Service/Ingress/Certificate;
6. VERIFY xác nhận replica, pod, container và Service;
7. URL HTTPS trả mã thành công;
8. database/Redis không có Ingress;
9. rollback về deployment trước thành công.

Không ghi credential, token, Secret hoặc dữ liệu runtime vào tài liệu/Git.

## Kết quả kiểm tra ngày 2026-12-03

- Toàn bộ test suite: **258 test đạt**, 7 PostgreSQL integration test được skip
  vì không truyền database `_test`.
- Build thực tế SimpleApp thành công với Node 20 và Next.js 16.5; container
  production khởi động và trả HTTP 200 trên endpoint `/`.
- Source SimpleApp còn cảnh báo React 18 đã cũ với Next.js 16, cấu hình
  `next.config.mjs` có option không hợp lệ và `npm audit` báo dependency có lỗ
  hổng. Đây là cảnh báo của source, không còn là lỗi chọn runtime của Platform.
- Web và Celery Worker được chuyển sang `systemd --user`; cả hai service ở trạng
  thái `active`, Worker concurrency 4 báo `ready`.
- Ba node K3s đều `Ready`; các workload hiện hữu tiếp tục `Running`.
- Cấu hình Cinema cũ được harden mà không xóa dữ liệu:
  - Web route đổi từ `/` sang `/booking`;
  - `https://ctu-cinema-web.35-197-137-78.nip.io/booking/` trả HTTP 200;
  - database chuyển thành `internal`, Service `ClusterIP:3306`;
  - Ingress, Middleware và Certificate public cũ của database đã bị xóa;
  - Web và database rollout thành công `1/1`.
- Pipeline live GitHub → build/push → deploy → rollback chưa tự chạy trong lượt
  này vì thao tác sẽ push artifact mới lên registry và thay đổi workload Map.
  Cần phê duyệt riêng trước khi chạy bài nghiệm thu có tác động đó.
