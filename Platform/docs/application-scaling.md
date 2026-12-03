# Scale application theo service

## Phạm vi

Platform hỗ trợ scale thủ công từng service của một application thay vì buộc
mọi service dùng cùng số replica. Luồng xử lý dùng chung cho Web UI và REST API:

```text
RBAC service:scale
→ khóa project và tính quota
→ kiểm tra max_replicas của service
→ kubectl scale Deployment
→ cập nhật application state
→ ghi Job và Audit Log
```

## Web UI

Trang chi tiết application, mục **Services**, hiển thị cho từng service:

- replica cấu hình trong PostgreSQL;
- số `ready/desired` lấy trực tiếp từ Kubernetes;
- nút `Scale down`, `Áp dụng` và `Scale up`;
- giới hạn nhập từ `0` đến giá trị nhỏ hơn giữa giới hạn service và
  `SCALE_MAX_REPLICAS`.

Scale về `0` dừng toàn bộ Pod của service nhưng vẫn giữ Deployment, Service và
cấu hình. Scale up phải còn quota của project. Scale down luôn được phép nếu nó
giải phóng tài nguyên, kể cả khi project đang vượt quota do đổi gói.

## REST API

```http
POST /api/v1/applications/{application_id}/scale
Content-Type: application/json

{
  "service": "web",
  "replicas": 3
}
```

API chấp nhận session có CSRF hoặc Bearer token có scope `service:scale`. Kết
quả thành công trả application, service, replica mới và trạng thái scale down.
Các lỗi quota trả `QUOTA_EXCEEDED`; lỗi gọi Kubernetes trả
`KUBERNETES_SCALE_FAILED`.

## Quy tắc an toàn

- Backend luôn kiểm tra permission; ẩn nút trên UI không thay thế authorization.
- Quota chỉ tính chênh lệch tài nguyên của service được chọn.
- Không ghi replica mới nếu Kubernetes từ chối lệnh scale.
- Service đang bật HPA không được scale thủ công vì HPA sẽ ghi đè giá trị.
- Mọi thao tác được ghi vào Job Log, Activity Log và Audit Log.
- Chỉ Deployment của service được scale; managed database không nằm trong luồng
  này vì scale StatefulSet database cần quy trình dữ liệu riêng.

## Kiểm thử

- Scale một service không làm thay đổi service khác.
- Scale up tính đúng CPU, RAM và pod tăng thêm trong quota.
- Scale down được phép khi project đã vượt quota.
- RBAC chặn user thiếu `service:scale`.
- Web và REST API gọi cùng service layer.
- HPA chặn manual scaling trước khi gọi `kubectl`.
- Full regression: `243` test đạt, `7` PostgreSQL integration test được skip khi
  không cấu hình database `_test`.
