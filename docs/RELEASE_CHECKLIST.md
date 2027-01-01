# Production Release Checklist

Use this checklist before cutting any production release of **Smart Traffic Management**. Every step maps to the workflows, scripts, and runtime endpoints in this repository.

## 1. Pre-Release Verification

- [ ] Confirm `main` is up to date and the working tree is clean (`git status`).
- [ ] Run byte-compilation across all runtime packages and entrypoints:
  ```bash
  python3 -m compileall -q core detection signal_control dashboard scripts main.py wsgi.py
  ```
- [ ] Run the automated test suite on Python 3.11+ and confirm all checks pass:
  ```bash
  pytest -q
  ```
- [ ] Verify pinned detector model weights and SHA-256 digests:
  ```bash
  python3 scripts/download_models.py --check
  ```
- [ ] Review `config/system_config.json` and `.env.example` for any new or renamed configuration keys, and verify `docs/DEPLOYMENT.md` and `docs/API.md` reflect all user-facing changes.
- [ ] Confirm all CI workflows (`.github/workflows/ci.yml`) are green on the release commit.

## 2. SemVer Tagging

Follow [Semantic Versioning 2.0.0](https://semver.org/) (`MAJOR.MINOR.PATCH[-prerelease]`):
- **MAJOR**: breaking API, database schema, or configuration changes.
- **MINOR**: backwards-compatible features or new endpoints.
- **PATCH**: backwards-compatible bug fixes or security patches.

- [ ] Preview the next version and tag using the release helper CLI:
  ```bash
  python3 scripts/bump_version.py --current <CURRENT_VERSION> --part <major|minor|patch> --dry-run --json
  ```
- [ ] If tracking a version file (e.g., `VERSION`), update it explicitly:
  ```bash
  python3 scripts/bump_version.py --version-file VERSION --part <major|minor|patch> --write --json
  ```
- [ ] Create an annotated git tag matching `vMAJOR.MINOR.PATCH` on the verified release commit:
  ```bash
  git tag -a v<NEW_VERSION> -m "Release v<NEW_VERSION>"
  git push origin v<NEW_VERSION>
  ```

## 3. CHANGELOG Update

- [ ] Move entries from `[Unreleased]` into a new `[<NEW_VERSION>] - YYYY-MM-DD` section in `CHANGELOG.md`.
- [ ] Group changes clearly under **Added**, **Changed**, **Fixed**, **Security**, and **Breaking Changes** (if any).
- [ ] Include migration notes for any new environment variables, SQLite schema changes, or model weight updates.
- [ ] Add/update the tag comparison link at the bottom of `CHANGELOG.md` (e.g., `v<PREVIOUS_VERSION>...v<NEW_VERSION>`).

## 4. Security & SBOM Checks

- [ ] Confirm the `SBOM & Provenance` workflow (`.github/workflows/sbom.yml`) runs on the `v*.*.*` tag and produces:
  - `sbom-cyclonedx.json` (CycloneDX JSON)
  - `sbom-spdx.json` (SPDX JSON)
  - Build provenance attestation via `actions/attest-build-provenance`.
- [ ] Review dependency pins in `requirements.txt`, `requirements-cpu.txt`, and `requirements-gpu.txt` for known CVEs.
- [ ] Confirm no secrets, `.env` files, or raw model weights are staged or committed (`git ls-files`).
- [ ] Verify production environment settings on target hosts:
  - `.env` permissions are `0600`
  - `TRAFFIC_SECRET_KEY`, `TRAFFIC_API_KEY`, and `TRAFFIC_ADMIN_PASSWORD` are strong, unique values
  - `TRAFFIC_COOKIE_SECURE=1` when deployed behind TLS
  - Container runs as non-root (`UID 10001`), read-only root filesystem, dropped capabilities, and `no-new-privileges`.

## 5. Docker Image Smoke Test

- [ ] Build the release Docker image locally or in CI:
  ```bash
  docker build -t smart-traffic:v<NEW_VERSION> .
  ```
- [ ] Start a smoke-test container with ephemeral credentials and verify `/healthz` and `/readyz`:
  ```bash
  docker run -d --name traffic-smoke -p 127.0.0.1:5000:5000 \
    -e TRAFFIC_ADMIN_PASSWORD='ChangeMe!123456' \
    -e TRAFFIC_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_hex(32))')" \
    smart-traffic:v<NEW_VERSION>

  curl -fsS http://127.0.0.1:5000/healthz
  curl -fsS http://127.0.0.1:5000/readyz
  ```
- [ ] Inspect container logs for unexpected tracebacks or permission errors (`docker logs traffic-smoke`), then remove the smoke container (`docker rm -f traffic-smoke`).
- [ ] Confirm a single gunicorn worker (`--workers 1 --threads 8`) is configured so in-process signal state and live worker remain consistent.

## 6. Post-Release Monitoring

- [ ] Verify liveness and readiness endpoints after rollout:
  ```bash
  curl -fsS http://127.0.0.1:5000/healthz
  curl -fsS http://127.0.0.1:5000/readyz
  ```
- [ ] Scrape `/metrics` (with `X-API-Key` or authenticated session) and confirm healthy FPS, worker state, vehicle counts, and zero unexpected error spikes.
- [ ] Monitor rotating application logs under `logs/` and `docker compose logs -f --tail=100` during the first 15–30 minutes after deployment.
- [ ] Verify the SQLite WAL database (`data/traffic.db`) is writable and take a fresh pre/post-release backup:
  ```bash
  sqlite3 data/traffic.db ".backup '/backup/traffic-$(date +%F).db'"
  ```
- [ ] Review `/api/audit` for expected startup/login events and confirm retention settings (`retention.days`, `retention.purge_on_start`) match host policy.
- [ ] Keep the previous image tag and SQLite backup ready for immediate rollback if `/readyz` fails or error rates spike.
