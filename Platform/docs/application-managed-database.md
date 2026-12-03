# Managed database khi tạo application

## Mục tiêu

Form tạo application có một mục database riêng. Người dùng không cần khai báo
MySQL/PostgreSQL như một service thông thường, vì database cần thêm lưu trữ bền
vững, Secret và cách kiểm tra rollout riêng.

## Luồng sử dụng

1. Mở `Applications` và chọn `Tạo application`.
2. Nhập application và source như bình thường.
3. Mở `Cơ sở dữ liệu (tuỳ chọn)`.
4. Bật `Tạo database riêng cho application`.
5. Chọn MySQL 8 hoặc PostgreSQL 16, nhập username, password và dung lượng.
6. Tạo application rồi chạy pipeline.

Tên database và tên service có thể để trống. Hệ thống tự sinh tên database từ
tên application và dùng `mysql` hoặc `postgresql` làm tên service.

## Tài nguyên Kubernetes được sinh

Mỗi database tạo:

- một `StatefulSet` chạy một replica;
- một PVC với dung lượng do người dùng khai báo;
- một `ClusterIP Service`, không public database ra ngoài cluster;
- các biến cấu hình không nhạy cảm trong workload;
- mật khẩu qua `secretKeyRef` từ Kubernetes Secret của application.

Service chính tự nhận các biến kết nối chung:

- `DB_HOST`;
- `DB_PORT`;
- `DB_NAME`;
- `DB_USER`;
- `DB_PASSWORD` qua Secret.

## Bảo mật

Password chỉ được nhận từ form một lần và ghi vào application secret store. Nó
không nằm trong payload application, deployment history, manifest được lưu hay
log hoạt động. Manifest dùng để apply có quyền file `0600`; manifest preview và
deployment history không chứa Kubernetes Secret. Form cũng không điền lại
password khi validation thất bại.

MySQL sử dụng hai secret key `DB_PASSWORD` và `DB_ROOT_PASSWORD`. PostgreSQL sử
dụng `DB_PASSWORD`. Các biến môi trường gốc của image database tham chiếu tới
những key này bằng `secretKeyRef`.

## Validation

- Chỉ hỗ trợ `mysql` và `postgresql`.
- Password tối thiểu 8 ký tự.
- Tên database và username chỉ gồm chữ, số và dấu gạch dưới, không bắt đầu bằng
  số.
- Storage dùng định dạng Kubernetes như `1Gi`, `512Mi`.
- Database được tính vào quota CPU, RAM, pod, service, PVC và storage trước khi
  application được lưu.

## Tương thích cấu hình cũ

Manifest và bước VERIFY vẫn nhận `managed_database` cũ khi application chưa có
`databases[]`. Workload database được kiểm tra bằng `StatefulSet`, khắc phục lỗi
pipeline tìm nhầm `Deployment <application>-mysql`.

## File thay đổi

| File | Nội dung |
| --- | --- |
| `app/templates/applications/form.html` | Form database tuỳ chọn và trạng thái bật/tắt field |
| `app/templates/applications/detail.html` | Hiển thị engine, host nội bộ, workload và storage, không lộ password |
| `app/modules/applications/service.py` | Parse/validate database, nối biến kết nối, lưu password vào secret store |
| `app/modules/deployments/manifest.py` | Sinh StatefulSet/PVC/Service, mount path theo engine và `secretKeyRef` |
| `app/modules/deployments/kubectl.py` | VERIFY đúng database StatefulSet và hỗ trợ dữ liệu cũ |
| `app/modules/deployments/service.py` | Ghi database vào deployment history |
| `app/modules/pipeline/engine.py` | Lưu deployment history bằng manifest đã loại Secret |
| `app/ui/routes.py` | Manifest preview không trả secret value |

## Kiểm thử thực tế sau khi môi trường sẵn sàng

1. Tạo một application Docker có MySQL và một application có PostgreSQL.
2. Kiểm tra payload không chứa plaintext password.
3. Chạy pipeline và kiểm tra StatefulSet, PVC, Service, Secret trong namespace.
4. Xác nhận service chính nhận đủ `DB_*`.
5. Ghi dữ liệu, redeploy và xác nhận dữ liệu còn trong PVC.
6. Thử storage/quota vượt giới hạn và xác nhận request bị từ chối trước deploy.
