# Đơn giản hóa Owner và role thành viên project

Ngày triển khai: 2026-11-30

## Mục tiêu

Giao diện project chỉ còn ba khái niệm dễ hiểu:

```text
Platform Admin  → quản trị hạ tầng, xem project và ứng dụng
Owner           → chủ sở hữu duy nhất của một project
Member          → Developer hoặc Viewer
```

Operator, Auditor và `project_admin` không bị xóa khỏi catalog/database để giữ
tương thích với dữ liệu cũ. Chúng không còn xuất hiện trong form thêm/đổi quyền
thành viên. Quyền Owner được xác định duy nhất bằng `projects.owner_user_id`,
không suy luận từ role legacy.

## Quyền hiện hành

### Owner

- quản lý project và thành viên;
- tạo/sửa/xóa application;
- deploy, rollback, scale;
- xem monitoring và audit;
- gửi yêu cầu thay đổi gói;
- chuyển ownership cho một member Active khác.

Owner vẫn có membership role nội bộ `project_admin` để tương thích schema, nhưng
chỉ record trùng `owner_user_id` mới nhận `project:manage` và `member:manage`.
Một membership legacy mang `project_admin` không thể trở thành Owner thứ hai.

### Developer

- role mặc định khi Owner thêm thành viên;
- tạo/sửa/xóa application;
- deploy, rollback, scale;
- xem log và monitoring;
- không quản lý project/member hoặc gói/quota.

### Viewer

- xem application, deployment history, log/monitoring và quota;
- không tạo/sửa/xóa/deploy/rollback/scale;
- không quản lý thành viên.

### Platform Admin

Có thể xem mọi project và ứng dụng, monitoring và audit; xem người tạo project
(qua audit `PROJECT_CREATE`) và người tạo ứng dụng (qua `user_id`). Dự án cũ
không có audit tạo project sẽ hiển thị "Không rõ" thay vì nhầm với Owner hiện tại.
Platform Admin vẫn quản trị hạ tầng, duyệt gói và đồng bộ quota. Đây là global
role, không phải role được Owner gán cho member. Admin được tạo project khi chọn
một Developer đang hoạt động làm Owner ngay lúc tạo, và được tạo ứng dụng trong
project đang chọn, triển khai ứng dụng và quản lý thành viên. Quyền
`deployment:execute` bao gồm chạy pipeline, deploy lại và khởi động lại ứng dụng.
Admin không được chuyển Owner, tạo API token cho project, sửa/xóa ứng dụng,
rollback hay scale. Backend và UI dùng chung kiểm tra này.

## Thêm và đổi quyền thành viên

- Owner và Platform Admin thấy và gọi được thao tác quản lý member.
- Chỉ tài khoản đã xác minh, `Active` mới được thêm.
- Form chỉ chấp nhận `developer` hoặc `viewer`; backend cũng kiểm tra allow-list,
  nên không thể gửi thủ công `operator`, `auditor` hoặc `project_admin`.
- Member mới mặc định là Developer.
- Owner không thể bị đổi role, disable hoặc remove.
- Membership legacy được hiển thị nhãn `(legacy)` và Owner có thể chuyển về
  Developer/Viewer.

## Chuyển ownership

Quy trình:

```text
Owner chọn member Active
→ nhập lại mật khẩu hiện tại
→ transaction đổi owner_user_id
→ Owner mới nhận project_admin nội bộ
→ Owner cũ trở thành Developer
→ ghi PROJECT_OWNER_TRANSFER
```

Backend từ chối target ngoài project, membership Disabled, tài khoản chưa
Active, chính Owner hiện tại hoặc mật khẩu xác nhận sai. Sau chuyển quyền, mọi
request và API token được đánh giá lại theo owner mới; token của owner cũ không
còn sử dụng được scope quản lý member/project.

## File thay đổi

- `app/modules/authorization/service.py`: owner-only permission và role options.
- `app/modules/projects/service.py`: Active-account check, giới hạn member role,
  chuyển ownership nguyên tử.
- `app/modules/projects/routes.py`: default Developer, route transfer và audit.
- `app/__init__.py`: hiển thị Owner trên thanh điều hướng.
- `app/templates/projects/detail.html`: UI ba role đơn giản và form transfer.
- `tests/test_phase_a41_projects.py`: member mặc định và chặn account Pending.
- `tests/test_phase_a42_rbac.py`: role allow-list, owner duy nhất và transfer.

## Không thay đổi schema

Không cần Alembic revision mới. Các bảng/foreign key hiện tại đã biểu diễn được
Owner và membership. Giữ role legacy tránh migration phá dữ liệu và cho phép
rollback code an toàn.

## Cập nhật quyền Admin (2026-12-06)

Quyền Admin trên project được giới hạn trong `PLATFORM_ADMIN_PROJECT_PERMISSIONS`:
`application:create`, `application:read`, `deployment:execute`,
`member:manage`, `monitoring:read`, `audit:read` và `quota:manage`.
Admin không còn bypass các quyền sửa project/ứng dụng. API token cũ của Admin
cũng bị giới hạn bởi bộ quyền này khi sử dụng.
