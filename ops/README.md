# ScenariGo Linux Self-Hosting & Operations Runbook

This runbook documents how to self-host ScenariGo (`Nginx + FastAPI + PostgreSQL`) on Ubuntu — locally via **WSL2** on Windows 11 or directly on a **free-tier Oracle Cloud / AWS EC2 Ubuntu VM** — and run automated health checks and JSON log diagnostics via `systemd` or `cron`.

---

## 1. Windows 11 + 16 GB RAM WSL2 Hygiene (Recommended First Step)

By default, WSL2 can retain up to 50% of host RAM (~7.6 GB on a 16 GB laptop) for Linux filesystem caches. Create or update `C:\Users\<YourUser>\.wslconfig` to bound WSL2 cleanly:

```ini
[wsl2]
memory=4GB
processors=4
swap=2GB
autoMemoryReclaim=gradual
```

Apply changes from PowerShell:

```powershell
wsl --shutdown
```

### Install Ubuntu on WSL2 with `systemd` Enabled

1. Install Ubuntu from PowerShell (creates your Linux user interactively on first boot):
   ```powershell
   wsl --install -d Ubuntu
   ```
2. Inside the Ubuntu terminal, enable `systemd` so `systemctl`, `journalctl`, and `systemd` timers work identically to a cloud Ubuntu server:
   ```bash
   sudo tee /etc/wsl.conf >/dev/null <<'EOF'
   [boot]
   systemd=true
   EOF
   ```
3. Restart WSL2 from PowerShell (`wsl --shutdown`), reopen Ubuntu, and confirm `systemd` is PID 1:
   ```bash
   ps -p 1 -o comm=
   # Expected output: systemd
   ```
4. In **Docker Desktop -> Settings -> Resources -> WSL Integration**, toggle **Ubuntu** on and click **Apply & Restart**.

---

## 2. Boot the Containerized Production Stack

From the ScenariGo repository root (in Ubuntu WSL2 or a cloud Ubuntu VM):

```bash
cp .env.example .env
mkdir -p logs/nginx ops/reports
docker compose up -d --build
```

Verify all 3 services are healthy and check memory consumption against the `<= 896 MB` combined container ceiling:

```bash
docker compose ps
docker stats --no-stream
```

Verify Nginx reverse proxy routing and live PostgreSQL connectivity:

```bash
curl -s http://127.0.0.1:8088/health | python3 -m json.tool
# Expected: "status": "ok", "database": {"backend": "postgresql", "healthy": true}
```

Open `http://127.0.0.1:8088` in your browser to interact with ScenariGo through Nginx.

---

## 3. Run Linux Diagnostic CLI Scripts Manually

### Health-Check Probe (`ops/healthcheck.sh`)
Probes `/health`, measures HTTP latency, checks Docker container health states, runs `pg_isready` inside PostgreSQL, and outputs JSON (exit `0` = healthy, `1` = degraded/down):

```bash
chmod +x ops/healthcheck.sh ops/parse_logs.py
bash ops/healthcheck.sh --output ops/reports/healthcheck.jsonl
```

### Nginx & API Log Parser (`ops/parse_logs.py`)
Parses Nginx JSON access logs and Nginx error logs into a structured JSON error and latency report:

```bash
python3 ops/parse_logs.py \
  --access-log logs/nginx/access.json.log \
  --error-log logs/nginx/error.log \
  --since-minutes 60 \
  --output ops/reports/error-summary.json
```

Add `--fail-on-5xx` in CI or alerting jobs to return exit code `1` whenever HTTP `5xx` or upstream gateway errors occur.

---

## 4. Automate with `systemd` Services & Timers (or `cron`)

### Option A: `systemd` (Standard on Ubuntu 22.04 / 24.04)

Replace `/opt/scenarigo` with your actual repository path (for example `/mnt/c/Users/.../ScenariGo` in WSL2 or `/opt/scenarigo` on a VM), then install and activate the units:

```bash
REPO_DIR="$(pwd)"
for f in ops/systemd/*; do
  sed "s|/opt/scenarigo|${REPO_DIR}|g" "$f" | sudo tee "/etc/systemd/system/$(basename "$f")" >/dev/null
done

sudo systemctl daemon-reload
sudo systemctl enable --now scenarigo.service
sudo systemctl enable --now scenarigo-healthcheck.timer
sudo systemctl enable --now scenarigo-logsummary.timer
```

Inspect active timers and service logs:

```bash
systemctl list-timers --all | grep scenarigo
sudo systemctl start scenarigo-healthcheck.service
journalctl -u scenarigo-healthcheck.service -n 20 --no-pager
```

### Option B: `cron` (Lightweight Alternative)

Inspect [crontab.example](./crontab.example) and install entries with `crontab -e`.

---

## 5. Deploying 1-to-1 to a Cloud Ubuntu VM (Oracle Cloud / AWS EC2)

1. Provision an Ubuntu 22.04 or 24.04 VM and configure the host firewall:
   ```bash
   sudo ufw allow OpenSSH
   sudo ufw allow 80/tcp
   sudo ufw allow 443/tcp
   sudo ufw enable
   ```
2. Install Docker Engine + Docker Compose plugin on Ubuntu, clone ScenariGo into `/opt/scenarigo`, and create `.env`:
   ```bash
   cp .env.example .env
   # Edit .env: set a strong POSTGRES_PASSWORD, NGINX_PORT=80, and UVICORN_WORKERS=2
   ```
3. Boot the stack and install the `systemd` units from Section 4.
4. Shipping future releases after CI passes on `main`:
   ```bash
   cd /opt/scenarigo
   git pull origin main
   docker compose up -d --build
   ```

---

## 6. Production Troubleshooting & Laptop Teardown

| Scenario | Command |
| :--- | :--- |
| Inspect live Nginx / FastAPI / Postgres logs | `docker compose logs -f --tail 100 nginx backend` |
| Diagnose `502 Bad Gateway` | `docker compose ps` + `cat logs/nginx/error.log` + `docker compose logs backend --tail 100` |
| Inspect PostgreSQL scenarios table | `docker compose exec postgres psql -U scenarigo -d scenarigo -c "SELECT scenario_id, is_active, is_modified FROM scenarios;"` |
| Check open listening ports & memory | `ss -tulpn` / `free -h` / `df -h` |
| Reclaim RAM on laptop after lab session | `docker compose down` (and `wsl --shutdown` in PowerShell if desired) |
