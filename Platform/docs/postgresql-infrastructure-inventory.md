# PostgreSQL Infrastructure Inventory và cụm K3s GCP

Ngày hoàn thiện runtime: 2026-12-01

## Mục tiêu

Server Inventory và Cluster Inventory trước đây nằm trong
`app/data/servers.json` và `app/data/clusters.json`. Cách này không an toàn khi
Web chạy nhiều process/pod, không có transaction và khó kiểm soát cập nhật đồng
thời. Revision `0010_infrastructure_inventory` chuyển runtime state sang
PostgreSQL. Revision `0011_server_ip_index` tiếp tục loại bỏ
index unique trùng lặp; unique constraint vẫn bảo vệ Management IP.

## Schema

### `infrastructure_servers`

Lưu tên node, External/Management IP, Internal/Cluster IP, SSH user/port/key
reference, role, trạng thái SSH/Ansible/sudo, output gần nhất và cluster đang
tham gia. `management_ip` unique; một server chỉ thuộc tối đa một cluster.

### `infrastructure_clusters`

Lưu cluster ID, tên, External IP của master cho control-plane client,
Internal IP của master cho node join, trạng thái và timestamps. Quan hệ node
được truy ra từ `infrastructure_servers.cluster_id`.

## Luồng địa chỉ mạng

```text
Platform/Ansible --SSH--> management_ip (External IP trên GCP)
K3s nodes       --VPC---> internal_ip
Workers         --6443--> master_internal_ip
kubectl local   --TLS---> master management_ip
```

Máy VirtualBox/LAN không cần hai mạng riêng: để trống Internal IP thì hệ thống
dùng Management IP cho cả hai mục đích.

### External IP thay đổi sau khi bật lại VM Google Cloud

K3s dùng Internal IP trong VPC nên node có thể tự kết nối lại cụm dù External IP
đã đổi. Nền tảng dùng External IP đã lưu trong PostgreSQL để SSH và Ansible.
Vào **Máy chủ → chọn VM → Cập nhật External IP**, nhập địa chỉ mới rồi chạy lại
**Test SSH** và **Test Ansible**. Thao tác này giữ nguyên ID máy, Internal IP và
liên kết cụm; không cài lại K3s. Inventory Ansible cho từng máy được sinh lại
từ địa chỉ mới khi chạy test.

Nếu External IP của master đổi, kubeconfig trên máy chạy Platform và DNS/URL
Ingress đang trỏ đến IP cũ cũng cần được cập nhật riêng. Để tránh phải làm lại
sau mỗi lần bật VM, hãy gán static external IP cho các VM cần truy cập từ ngoài
VPC.

## Migration dữ liệu legacy

```bash
python scripts/manage_database.py upgrade
python scripts/import_infrastructure_inventory.py
python scripts/import_infrastructure_inventory.py --apply
```

Import là idempotent upsert, không xóa row PostgreSQL. Cluster JSON cũ chỉ được
import với `--include-clusters` và chỉ khi toàn bộ server được tham chiếu còn
tồn tại. Sau cutover, JSON chỉ là nguồn legacy/backup, không còn được Web,
API hoặc monitoring đọc làm runtime state.

## K3s credential và version

- K3s: `v1.34.13+k3s1`.
- Kubectl image: `v1.34.13`, cùng minor để đúng version-skew.
- `K3S_CLUSTER_TOKEN` có thể cấp qua environment.
- Nếu không cấu hình, hệ thống sinh token 48-byte tại
  `instance/k3s_cluster_token`, permission `0600`.
- `GRAFANA_ADMIN_PASSWORD` có thể cấp qua environment và phải dài ít nhất 16
  ký tự. Nếu không cấu hình, Control Plane sinh mật khẩu ngẫu nhiên tại
  `instance/grafana_admin_password`, permission `0600`.
- Playbook không còn mật khẩu Grafana mặc định và đã tắt truy cập dashboard ẩn
  danh. Mật khẩu mặc định của cụm nghiệm thu đã được thu hồi.
- Inventory generated được gitignore; UI Dry-run thay token và mật khẩu
  Grafana bằng `<redacted>`.

## Nghiệm thu GCP

| Node | Role | Management IP | Internal IP | K3s |
|---|---|---|---|---|
| ubuntu-1 | Master | `35.197.137.78` | `10.148.0.2` | Ready |
| ubuntu-2 | Worker | `136.85.96.164` | `10.148.0.3` | Ready |
| ubuntu-3 | Worker | `34.142.186.243` | `10.148.0.4` | Ready |

Cluster runtime: `cluster-261201051146`. CoreDNS, metrics-server, Traefik,
Prometheus, Grafana, node-exporter và kube-state-metrics đều Running/Completed
đúng trạng thái. Kubeconfig được đồng bộ về `~/.kube/config`.

Smoke test thực tế: trang đăng nhập và `/readyz` của Platform trả HTTP 200;
PostgreSQL/Redis đều `ok`; endpoint health của Prometheus và Grafana qua
NodePort đều trả HTTP 200.

Grafana chạy dưới subpath `/grafana` để tương thích iframe/proxy của Platform.
`GF_SERVER_ROOT_URL`, `GF_SERVER_SERVE_FROM_SUB_PATH` và embedding được cấu
hình ở cả playbook Ansible lẫn Web installer. Manifest Web dùng Kubernetes
Secret thay cho mật khẩu hard-code và provision sẵn dashboard
`cluster-overview`. Smoke test frontend xác nhận HTML, JavaScript asset đều
HTTP 200; dashboard chuyển đúng tới trang đăng nhập khi chưa xác thực.

Proxy Grafana trả redirect về trình duyệt và bảo toàn header `Set-Cookie` thay
vì tự theo redirect ở server. Điều này giữ phiên đăng nhập Grafana cho iframe;
trước khi sửa, asset đã tải được nhưng API dashboard trả 401 làm giao diện báo
`Dashboard not found`.

Prometheus được cấu hình thêm các job `node-exporter`, `kubernetes-cadvisor` và
`kube-state-metrics`. Dashboard trước đó trống vì playbook chỉ scrape kubelet và
pod có annotation, trong khi phần lớn panel phụ thuộc các metric
`node_cpu_seconds_total`, `container_cpu_usage_seconds_total` và
`kube_pod_info`. Nghiệm thu thực tế ghi nhận cả ba node-exporter, ba cAdvisor và
kube-state-metrics đều `up`; PromQL trả dữ liệu cho 3 node và 15 pod.

Dashboard version mới gắn datasource `Prometheus` trực tiếp vào toàn bộ panel
và target thay vì dựa vào default datasource phía trình duyệt. Grafana database
đã nạp revision mới với 38 datasource reference; truy vấn end-to-end qua
Grafana datasource API trả HTTP 200 và giá trị thực.

Kiểm thử local: 15/15 test migration/server/cluster và 233/233 full regression
đạt; 7 PostgreSQL integration test được skip khi không cấu hình database `_test`.

Backup trước migration:
`instance/platform-pre-infra-20261201.dump`.

## Rollback

Rollback database không tự gỡ workload khỏi VM:

1. Gỡ K3s bằng `ansible/playbooks/uninstall_k3s.yml` nếu thật sự muốn xóa cụm.
2. Khôi phục PostgreSQL từ backup hoặc downgrade Alembic về revision `0009`.
3. Giữ file JSON legacy cho đến khi nghiệm thu hoàn tất và commit code.
