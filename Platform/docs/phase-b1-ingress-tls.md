# Phase B.1 — Traefik Ingress và TLS

## Mục tiêu đã triển khai

- Service mới mặc định là `Internal` và dùng `ClusterIP`.
- Web/API service có thể đăng ký hostname và path public; worker/database luôn private.
- Hostname/path được chuẩn hóa, kiểm tra và giữ chỗ trong PostgreSQL.
- Ràng buộc duy nhất ngăn hai application dùng cùng một cặp hostname/path.
- Manifest sinh `Ingress` chuẩn `networking.k8s.io/v1`, chọn `ingressClassName: traefik`.
- HTTPS dùng annotation `cert-manager.io/cluster-issuer` và TLS Secret riêng cho từng service.
- Traefik Middleware bắt buộc mọi request HTTP chuyển vĩnh viễn sang HTTPS.
- Trang application hiển thị URL, trạng thái Ingress, Certificate và DNS.
- DNS được đối chiếu với External IP của cluster; domain trỏ sang máy chủ khác hiển thị `Mismatch`.
- Web/API service public để trống hostname sẽ nhận URL nip.io tự động từ IP cluster.
- Custom domain thuộc `example.com/.net/.org`, chưa có DNS hoặc trỏ sai cluster bị từ chối trước deploy.
- Route của application cũ có thể cấu hình ngay trên trang chi tiết rồi Deploy/Apply lại.
- NodePort cũ vẫn được hỗ trợ để không làm gián đoạn application hiện tại.

## Nhật ký thay đổi theo thành phần

### Control Plane và PostgreSQL

- `app/models.py`: thêm model `ApplicationRoute` liên kết project.
- `migrations/versions/0012_application_routes.py`: tạo bảng, index và unique constraint.
- `app/modules/networking/service.py`: validate hostname/path, giữ chỗ route, cấu hình/gỡ route, đọc trạng thái Kubernetes và DNS.
- `app/modules/applications/service.py`: parse cấu hình Ingress khi tạo application; route được giữ chỗ trong cùng luồng kiểm tra quota.
- `app/modules/quotas/service.py`: tính lại quota khi chuyển một application từ internal sang public.
- Khi xóa application, route reservation cũng được giải phóng.

### Kubernetes và Traefik

- `app/modules/deployments/manifest.py`: sinh Ingress Traefik, entrypoint, ClusterIssuer và TLS Secret riêng theo service.
- `app/modules/deployments/kubectl.py`: ưu tiên URL Ingress HTTPS khi cập nhật URL application.
- `ansible/playbooks/install_cert_manager.yml`: cài cert-manager đã ghim version, chờ rollout và tạo hai ClusterIssuer.

### Web UI

- `app/templates/applications/form.html`: thêm hostname/path/TLS cho từng service; service mới mặc định private.
- `app/templates/applications/detail.html`: sửa route cho application hiện hữu và hiển thị Ingress/TLS/DNS status.
- `app/ui/routes.py`: endpoint cập nhật route có RBAC, quota validation và audit log.

### Kiểm thử

- `tests/test_phase_b1_networking.py`: validate domain/path, sinh manifest, private default, unique route và phát hiện DNS trỏ sai cluster.
- Toàn bộ test suite tại thời điểm hoàn thiện nền B.1: **247 test đạt, 7 PostgreSQL integration test được skip** vì biến `POSTGRES_TEST_DATABASE_URL` không được cấu hình.
- Sau tối ưu URL HTTPS mặc định và validation custom domain: **28 kiểm thử networking/project/quota đạt**.
- Hồi quy riêng deploy/quota: **63 test đạt**.
- Migration PostgreSQL runtime đã nâng từ `0011_server_ip_index` lên `0012_application_routes` sau khi backup.
- Backup trước migration: `/tmp/platform-before-b1.dump` (file cục bộ, không commit Git).

### Trạng thái cluster khi nghiệm thu

- Traefik: `1/1 Available`.
- cert-manager controller, webhook và cainjector: `1/1 Running`.
- `letsencrypt-staging`: `Ready=True`.
- `letsencrypt-prod`: `Ready=True`.

## Database migration

```bash
source .venv/bin/activate
python scripts/manage_database.py upgrade
```

Migration `0012_application_routes` tạo bảng `application_routes` với hai ràng buộc:

- một route `hostname + path` chỉ thuộc một application;
- một service chỉ có một route đang hoạt động.

## Cài cert-manager và ClusterIssuer

Cluster K3s 1.34 dùng cert-manager `v1.21.3`, là bản được ghim để triển khai có thể lặp lại.

```bash
export ACME_EMAIL="admin@example.com"
ansible-playbook -i ansible/inventories/generated/cluster.ini ansible/playbooks/install_cert_manager.yml
kubectl get pods -n cert-manager
kubectl get clusterissuer
```

Playbook cài cert-manager vào cụm được chọn qua kubeconfig của Master và tạo cả `letsencrypt-staging` lẫn `letsencrypt-prod`. Khi tạo cụm mới, `install_k3s_cluster.yml` tự chạy bước này sau khi K3s và monitoring sẵn sàng; khi chỉ thêm Worker, bước này được bỏ qua. Platform mặc định dùng production. Có thể kiểm thử staging bằng:

```bash
export CERT_MANAGER_CLUSTER_ISSUER=letsencrypt-staging
```

Sau khi đổi biến môi trường cần khởi động lại Web và Celery worker để application mới nhận cấu hình.

## Điều kiện để HTTPS được cấp thật

1. Domain phải có bản ghi A/AAAA trỏ đến External IP của cluster.
2. Firewall Google Cloud phải mở TCP 80 và 443 đến node chạy Traefik.
3. Traefik và cert-manager phải ở trạng thái Ready.
4. Hostname/path không được application khác giữ chỗ.
5. Chạy lại pipeline/deploy sau khi lưu public route.

Lệnh kiểm tra:

```bash
kubectl get ingress,certificate,certificaterequest,order,challenge -A
kubectl describe certificate <tls-secret-name> -n <project-namespace>
```

## Quy trình sử dụng

1. Mở application → Services → Cấu hình public domain.
2. Nhập hostname, path và bật HTTPS.
3. Lưu route; hệ thống kiểm tra quota và trùng route.
4. Chạy Deploy/Apply.
5. Theo dõi ba trạng thái Ingress, TLS và DNS trên trang application.

## Phạm vi chưa thuộc B.1

- Không tự mua hoặc tự quản lý DNS provider.
- Không hỗ trợ wildcard certificate.
- NetworkPolicy và cô lập traffic thuộc Phase B.2.
- Traffic split/canary thuộc Phase D.

## Tài liệu chính thức

- cert-manager installation: https://cert-manager.io/docs/installation/kubectl/
- cert-manager HTTP-01: https://cert-manager.io/docs/configuration/acme/http01/
- Traefik Kubernetes Ingress: https://doc.traefik.io/traefik/providers/kubernetes-ingress/
- Kubernetes Ingress: https://kubernetes.io/docs/concepts/services-networking/ingress/
