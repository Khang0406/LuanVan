# Triển khai Platform lên cloud

## Kiến trúc runtime

Runtime production gồm:

1. **Flask Web/API** chạy Gunicorn trên K3s.
2. **Celery Worker** nhận task qua Redis, claim pipeline nguyên tử trong
   PostgreSQL và chạy `SOURCE → BUILD → TEST → PUSH → DEPLOY → VERIFY`.
3. **PostgreSQL** là nguồn dữ liệu chuẩn; **Redis** là broker/result/realtime.
4. **Build Worker VM** riêng có Docker Engine; Platform kết nối qua SSH private.
5. **K3s** chạy application từ immutable image đã push lên registry.

Web/worker không mount Docker socket. Khóa SSH có quyền tương đương root trên
Build Worker nên VM phải chuyên dụng, chỉ mở cổng 22 từ private CIDR của K3s.

Deployment Platform hiện giữ một Pod `Recreate` vì file secret store còn nằm
trên PVC `ReadWriteOnce`. Đây không còn là giới hạn của database/queue; việc mở
rộng nhiều Pod sẽ làm sau khi chuyển file secret sang Vault/External Secrets.

## Yêu cầu tối thiểu

- K3s control plane: 2 vCPU/4 GiB; worker: 2 vCPU/4 GiB trở lên.
- Build Worker: 4 vCPU/8 GiB, SSD 50 GiB trở lên.
- PostgreSQL 16 và Redis 7 managed hoặc Service bền vững, không nằm trong cùng
  lifecycle với Pod Platform.
- Cả hai VM ở cùng VPC/private network.
- Internet inbound chỉ qua Traefik/load balancer 80/443.
- DNS cho `platform.<domain>` và TLS.

## 1. Chuẩn bị Build Worker

```bash
ssh-keygen -t ed25519 -f /secure/path/platform-builder -C platform-builder
cp ansible/inventories/platform-builder.example.ini /tmp/platform-builder.ini
cp ansible/group_vars/platform_builders.example.yml \
  ansible/group_vars/platform_builders.yml

ANSIBLE_LOCAL_TEMP=/tmp/platform-ansible-local \
ansible-playbook \
  -i /tmp/platform-builder.ini \
  ansible/playbooks/install_platform_build_worker.yml
```

Điền private IP/public key trước khi chạy. Đối chiếu fingerprint SSH qua
console/provider; không tin mù quáng `ssh-keyscan`.

## 2. Build image bất biến

```bash
docker build -t docker.io/<organization>/delivery-platform:<git-sha> .
docker login --username <automation-user>
docker push docker.io/<organization>/delivery-platform:<git-sha>
```

Không dùng `latest`. Registry token push không được xuất hiện trong manifest,
pipeline log, job hoặc audit.

## 3. Chuẩn bị PostgreSQL và Redis

Nếu có SQLite legacy, chạy đầy đủ
[postgresql-cutover.md](postgresql-cutover.md). Với cài đặt mới:

```bash
DATABASE_URL='postgresql+psycopg2://platform:...@db/platform' \
  python scripts/manage_database.py upgrade
DATABASE_URL='postgresql+psycopg2://platform:...@db/platform' \
  python scripts/manage_database.py check
```

Không chạy web/worker trước khi `check` đạt Alembic head. Bật Redis persistence
và authentication/network policy theo dịch vụ đang dùng; PostgreSQL vẫn là
nguồn bền vững cho run `Queued` nếu Redis tạm mất.

## 4. Điền cấu hình

- Thay `BUILD_WORKER_PRIVATE_IP` trong `k8s/platform/configmap.yaml`.
- Thay `PLATFORM_ORG`, `PLATFORM_IMAGE_TAG` trong deployment.
- Tạo `platform-runtime` từ `secret.example.yaml` ngoài repository, gồm
  `DATABASE_URL`, `REDIS_URL`, Flask secret, password salt, bootstrap password
  và SMTP production.
- Tạo `platform-builder-ssh` trực tiếp từ private key/known_hosts.
- Giữ `PIPELINE_MAX_CONCURRENT=4`, `PIPELINE_MAX_QUEUED=100` hoặc điều chỉnh theo
  sức Build Worker.

```bash
kubectl create secret generic platform-builder-ssh \
  -n platform-system \
  --from-file=id_ed25519=/secure/path/platform-builder \
  --from-file=known_hosts=/secure/path/platform-builder-known-hosts
kubectl apply -f /secure/path/platform-runtime-secret.yaml
```

Không in/dump nội dung Secret trong terminal nghiệm thu.

## 5. Render, dry-run và deploy

```bash
kubectl kustomize k8s/platform > /tmp/platform-rendered.yaml
kubectl apply --dry-run=server -f /tmp/platform-rendered.yaml
kubectl apply -k k8s/platform
kubectl rollout status -n platform-system deployment/platform --timeout=180s
kubectl get pod,svc,pvc -n platform-system
```

Rendered manifest không được còn `PLATFORM_ORG`, `PLATFORM_IMAGE_TAG`,
`BUILD_WORKER_PRIVATE_IP` hay `REPLACE_`.

## 6. Smoke test

```bash
curl --fail https://PLATFORM_HOST/healthz
curl --fail https://PLATFORM_HOST/readyz
kubectl -n platform-system logs deployment/platform -c platform --tail=100
kubectl -n platform-system logs deployment/platform -c pipeline-worker --tail=100
```

Sau khi đăng nhập:

1. Xác nhận user/project/RBAC, subscription/quota và application lịch sử.
2. Lưu registry automation credential qua UI.
3. Trigger hai pipeline của hai application; kiểm tra Celery nhận task và giới
   hạn concurrency được giữ.
4. Restart web: run `Queued` vẫn còn.
5. Restart worker: queued run được phát lại; delivery trùng không chạy hai lần.
6. Deploy version B, rollback A và xác nhận history/audit.

## 7. Vận hành và rollback

- Backup PostgreSQL bằng `pg_dump --format=custom`; diễn tập restore định kỳ.
- Redis không thay thế database backup.
- Rotate registry token, SMTP credential, webhook secret và builder SSH key.
- Không prune Docker trong khi pipeline active.
- Rollback image Platform không được rollback database/PVC mù quáng. Đọc
  downgrade revision; nếu migration dữ liệu không đảo ngược thì restore backup.
- Nếu cutover SQLite thất bại trước khi mở traffic, dừng runtime mới và quay lại
  source/backup SQLite theo tài liệu cutover.
