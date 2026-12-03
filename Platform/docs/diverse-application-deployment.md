# Triển khai đa dạng application

## Mục tiêu

Hệ thống dùng mô hình **phân tích → đề xuất → người dùng xác nhận**. Platform
không chạy mã nguồn khi phân tích repository và không tự bật database chỉ dựa
trên phỏng đoán.

## Deployment profile

Form tạo application hỗ trợ:

- Auto detect;
- Dockerfile;
- Static web;
- PHP/Apache;
- Node.js;
- Python;
- Java Maven/Gradle;
- Go;
- Custom Dockerfile.

Nếu repository có Dockerfile, pipeline ưu tiên Dockerfile đã khai báo. Nếu không
có và profile cho phép, pipeline sinh Dockerfile phù hợp trong build context của
từng service. Profile `Dockerfile` và `Custom` bắt buộc repository phải cung cấp
Dockerfile, tránh âm thầm triển khai sai runtime.

## Phân tích repository

Nút `Phân tích repository` thực hiện shallow clone vào thư mục tạm, sau đó chỉ
đọc cấu trúc file. Kết quả gồm:

- commit SHA;
- runtime/profile đề xuất;
- port mặc định;
- danh sách Dockerfile;
- file SQL;
- dấu hiệu MySQL/PostgreSQL;
- các công nghệ được phát hiện.

Thứ tự ưu tiên là `platform.yaml`, Docker Compose, toàn bộ Dockerfile, rồi các
thư mục có marker runtime như `package.json`, `requirements.txt`,
`composer.json`, `pom.xml`, `build.gradle` hoặc `go.mod`. Kết quả là danh sách
service để review; giao diện tự điền danh sách nhưng người dùng vẫn được sửa,
thêm hoặc xóa trước khi tạo application.

URL, branch và ref được kiểm tra trước khi gọi Git. Thư mục tạm được xóa sau khi
phân tích. Tên file từ repository được escape trước khi đưa lên giao diện.

## Multi-service build

Mỗi service có cấu hình riêng:

- Docker image;
- build context;
- Dockerfile path;
- command và args;
- port và replica;
- biến môi trường;
- loại workload;
- phạm vi public/internal.
- runtime profile riêng;
- lựa chọn nhận managed database binding.

Pipeline build và push một image bất biến cho từng service. Dockerfile tự sinh
được đặt trong đúng build context, nên repository dạng `frontend/`, `backend/`
không còn dùng nhầm Dockerfile chung ở root.

Chỉ service được bind database mới nhận `DB_HOST`, `DB_PORT`, `DB_NAME`,
`DB_USER` và `DB_PASSWORD`. Một init container nhỏ chờ database mở port trước
khi container ứng dụng bắt đầu; các service khác không nhận database Secret.

## Loại workload

### Web/API

Sinh `Deployment` và Kubernetes `Service`; có thể dùng ClusterIP, NodePort hoặc
LoadBalancer.

### Worker

Sinh `Deployment` nhưng không sinh Kubernetes Service và không public port.
Bước VERIFY kiểm tra rollout/pod nhưng không yêu cầu Service. Worker cũng không
bị tính nhầm vào quota số Kubernetes Service.

## Database và SQL initialization

Managed database hỗ trợ MySQL và PostgreSQL. Với source GitHub, người dùng có
thể chọn một file `.sql` tương đối trong repository. Pipeline:

1. đọc đúng file từ source checkout;
2. từ chối path traversal, file không tồn tại, không phải `.sql` hoặc lớn hơn
   1 MiB;
3. sinh ConfigMap và mount vào `/docker-entrypoint-initdb.d`;
4. image database chỉ chạy file khi PVC được khởi tạo lần đầu.

Redeploy giữ lại PVC database. Chỉ PVC gắn nhãn
`platform/retain-policy=Delete` mới bị cleanup, khắc phục nguy cơ mất dữ liệu của
luồng cũ.

## Bảo mật

- Repository analyzer chỉ chấp nhận URL GitHub hợp lệ.
- Không thực thi script/package của repository trong bước phân tích.
- Password database lưu ở secret store và truyền bằng `secretKeyRef`.
- Manifest preview/history không chứa Secret.
- Manifest apply trên disk có permission `0600`.
- Dữ liệu do repository trả về được escape trước khi hiển thị.

## Tương thích

Application cũ không có các field mới tiếp tục dùng:

- profile `auto`;
- workload `web`;
- build context `.`;
- Dockerfile `Dockerfile`.

`managed_database` cũ tiếp tục được chuyển thành StatefulSet khi render và
verify.

## File thay đổi

| File | Nội dung |
| --- | --- |
| `app/templates/applications/form.html` | Analyzer, profile, workload và build config theo service |
| `app/templates/applications/detail.html` | Hiển thị profile/workload/build configuration |
| `app/ui/routes.py` | Endpoint phân tích repository có RBAC và CSRF |
| `app/modules/pipeline/build.py` | Repository analyzer và Dockerfile generator đa runtime |
| `app/modules/applications/service.py` | Parse/validate profile, workload và build path |
| `app/modules/pipeline/engine.py` | Chuẩn bị SQL initialization an toàn |
| `app/modules/deployments/manifest.py` | Worker không sinh Service; mount SQL đúng StatefulSet |
| `app/modules/deployments/kubectl.py` | Verify worker và giữ PVC database khi redeploy |
| `app/modules/quotas/service.py` | Worker không chiếm quota Kubernetes Service |

## Phạm vi chưa triển khai

- CronJob theo lịch;
- database bên ngoài cluster;
- GitLab/Bitbucket source;
- buildpack/Nixpacks;
- tự chạy framework migration command.

Các phần này có thể bổ sung độc lập mà không thay đổi mô hình application vừa
chuẩn hóa.
