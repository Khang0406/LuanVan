# Hướng dẫn chạy UI prototype

```bash
cd Platform
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run.py
```

Truy cập `http://127.0.0.1:8000`.

## Chạy Ansible trên Windows

Khi cài cluster từ Windows, Platform chạy Ansible trong Linux container qua
Docker Desktop. Cần bật Docker Desktop Linux engine và để SSH private key mặc
định tại `%USERPROFILE%\.ssh\id_ed25519`. Cài Ansible native trên Windows không
được dùng cho thao tác cài cluster.

## Công nghệ cần chuẩn bị cho giai đoạn backend

- Ubuntu management server.
- Python/Flask.
- Ansible.
- kubectl.
- Docker.
- K3s/Kubernetes target VMs.
- GitHub + Docker Registry/GHCR.
