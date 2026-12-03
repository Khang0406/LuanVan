# Đơn giản hóa Owner và role thành viên project

Ngày triển khai: 2026-11-30

## Mục tiêu

Giao diện project chỉ còn ba khái niệm dễ hiểu:

```text
Platform Admin  → quản trị toàn bộ nền tảng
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

Tiếp tục bypass project boundary phục vụ quản trị hệ thống, recovery và phê
duyệt subscription. Đây là global role, không phải role được Owner gán cho member.

## Thêm và đổi quyền thành viên

- Chỉ Owner hoặc Platform Admin thấy và gọi được thao tác quản lý member.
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
Owner/Platform Admin chọn member Active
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
