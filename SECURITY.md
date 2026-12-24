# Security Policy

## Supported Versions

Security fixes and hardening updates are provided for the latest code on the `main` branch and the most recent release. Older commits and unsupported Python runtimes do not receive backported security patches.

| Version / Branch | Python Support | Security Updates |
| --- | --- | --- |
| `main` (latest) | 3.11, 3.12 | Supported |
| `< 0.1.0` / older commits | Any | Not supported |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues, pull requests, or discussions.

Instead, report vulnerabilities responsibly using one of the following private channels:

1. **GitHub Security Advisories (Preferred):** Use the **Security → Advisories → Report a vulnerability** workflow in the [`mendumohanpramodh-debug/smart-traffic-management`](https://github.com/mendumohanpramodh-debug/smart-traffic-management/security/advisories) repository.
2. **Direct Maintainer Contact:** If private vulnerability reporting is unavailable, contact `@mendumohanpramodh-debug` directly via GitHub profile contact channels with `[SECURITY]` in the subject line.

To help us triage and reproduce the issue quickly, please include:

- A clear description of the vulnerability and its potential impact (e.g., authentication bypass, privilege escalation, credential disclosure, DoS, path traversal).
- Affected endpoints, files, or configuration options.
- Step-by-step reproduction instructions or a minimal proof of concept.
- Your environment details (OS, Python version, Docker vs. bare-metal, reverse proxy setup).
- Any suggested mitigations or patches, if available.

## Response Timeline

We are committed to addressing security reports promptly and transparently:

| Stage | Target Timeline |
| --- | --- |
| Initial acknowledgement | Within 48 hours |
| Triage & severity assessment | Within 5 business days |
| Status updates during remediation | At least every 7 days |
| Fix development & release | Critical/High: target 14 days; Medium/Low: target 30–60 days |
| Coordinated public disclosure | After a fix is released (or 90 days from report, whichever comes first) |

We kindly ask that you give maintainers reasonable time to investigate and release a fix before disclosing details publicly.

## Security Best Practices for Deployment

Smart Traffic Management includes built-in application security controls (PBKDF2-SHA256 password hashing, server-side SQLite session tracking and revocation, role-based access control, CSRF protection on mutations, rate limiting, upload validation, path-traversal protection, and credential redaction for camera URLs). To operate the application securely in production, follow these deployment practices:

### 1. Secrets & Credentials
- **Set a persistent, high-entropy `TRAFFIC_SECRET_KEY`** (at least 64 hex characters, e.g. `python -c "import secrets; print(secrets.token_hex(32))"`). Rotating this key invalidates active sessions.
- **Replace the bootstrap admin password immediately** on first start, or provide a strong `TRAFFIC_ADMIN_PASSWORD` (16+ characters). Create individual named accounts with least-privilege roles (`viewer`, `operator`, `admin`) rather than sharing the bootstrap account.
- **Protect `.env` files**: keep `.env` at mode `0600` owned by the service user, store production secrets in a secret manager, and never commit `.env` to version control.
- **Set `TRAFFIC_API_KEY`** when exposing `/metrics` or programmatic API access, and restrict those routes to your management network.
- **Camera URL credentials**: While the application redacts embedded credentials in `camera_source` URLs before logging or UI display, prefer network-isolated camera VLANs and dedicated low-privilege RTSP accounts.

### 2. Network & TLS
- **Always terminate TLS at a reverse proxy** (e.g., nginx or Caddy) using TLS 1.2+ and enable HSTS once HTTPS is verified.
- **Bind the application to loopback (`127.0.0.1:5000`)** so the Flask/Gunicorn port is never directly reachable from untrusted networks.
- **Set `TRAFFIC_COOKIE_SECURE=1`** whenever serving over HTTPS so session cookies are only sent over encrypted connections.
- **Set `TRAFFIC_TRUST_PROXY=1` only behind a trusted reverse proxy** that overwrites `X-Forwarded-For` (otherwise clients could spoof their IP for rate limiting and audit logs).

### 3. Runtime & Container Hardening
- **Run with a single Gunicorn worker (`--workers 1 --threads 8`)**: the capture loop, signal state, and in-process rate limiter require a single process. Place an external rate limiter (e.g., nginx `limit_req`) in front of public-facing endpoints.
- **Use the hardened container defaults** in `docker-compose.yml`: non-root user (UID `10001`), read-only root filesystem, all Linux capabilities dropped, and `no-new-privileges`.
- **Keep `models.allow_download` set to `false`** in production and verify detector weights with `python scripts/download_models.py --check` (SHA-256 verification).
- **Cap concurrent MJPEG streams** appropriately for your host's bandwidth and memory budget.

### 4. Data, Auditing & Operations
- **Monitor and ship logs/audit trails off-host**: authentication events, overrides, uploads, user changes, and purges are recorded in SQLite and application logs.
- **Encrypt backups at rest** (`data/traffic.db` and `data/violations/` evidence snapshots) and review local privacy/data-protection requirements for camera footage.
- **Keep dependencies and host OS patched** regularly, and review the full go-live security checklist in [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md#10-security-checklist-before-go-live).
