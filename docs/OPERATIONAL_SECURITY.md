# SevaPath: Operational Security, Telemetry, Edge Protection & Incident Readiness Guide (Phase 5.4)

**Project:** SevaPath — Tamil Nadu Citizen Preparation Platform  
**Target Environment:** Linux VPS (Ubuntu 22.04 / 24.04 LTS), Systemd, Nginx, Gunicorn, SQLite WAL  
**Status:** Adopted Phase 5.4 Implementation  

---

## 1. Edge Security, Header Ownership & CSP Residual Limitations

SevaPath implements multi-layered edge protection across Nginx and Gunicorn/Flask with single authoritative header ownership.

### Authoritative Header Ownership & Duplicate Prevention

- **Flask (`app/__init__.py`):** Emits defense-in-depth security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Content-Security-Policy`, and HTTPS-only `Strict-Transport-Security`) for direct Flask and test-client access.
- **Nginx (`deployment/nginx/sevapath.conf`):** Uses `proxy_hide_header` on the Port 443 server block for all six overlapping security headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, `Permissions-Policy`, `Content-Security-Policy`, `Strict-Transport-Security`), then emits the single authoritative client-facing header set via `add_header ... always;`. This guarantees clients never receive duplicate headers.

| Header | Value | Purpose |
| :--- | :--- | :--- |
| `X-Content-Type-Options` | `nosniff` | Prevents browser MIME-type sniffing attacks on static files and user downloads. |
| `X-Frame-Options` | `DENY` | Completely prevents embedding SevaPath in iframes (anti-clickjacking). |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Protects citizen navigation privacy by stripping path and query on cross-origin requests. |
| `Permissions-Policy` | `camera=(), microphone=(), geolocation=(), payment=(), usb=(), vr=()` | Restricts browser hardware APIs not required by the civic platform. |
| `Strict-Transport-Security` | `max-age=2592000` | Applied strictly on HTTPS responses (`request.is_secure` / Port 443). Initial 30-day window (2,592,000s) without `includeSubDomains` or `preload`. |
| `Content-Security-Policy` | See below | Constrains execution origins for scripts, styles, fonts, images, and framing. |

### Content Security Policy (CSP) Directives

```http
Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'
```

#### Residual Risk & Rationale for `'unsafe-inline'`
- **Current Requirement:** Phase 6 citizen templates (`service_detail.html`) and `dfa_visualizer.js` rely on inline script/style blocks.
- **Residual Risk:** Allowing `'unsafe-inline'` leaves an execution surface if unescaped user-controlled HTML were ever injected into templates.
- **Mitigation & Future Hardening:** Jinja2 autoescaping is enforced across all templates, and user inputs are strictly validated. Future hardening will migrate inline blocks to external assets with nonce-based CSP without altering Phase 6 templates in this milestone.

#### Nginx `add_header` Inheritance
In Nginx, any `location` block that defines its own `add_header` directive (such as `location /static/` setting `Cache-Control`) drops all `add_header` directives from the parent `server` block. Consequently, `location /static/` explicitly re-declares all six security headers with `always`. All proxy locations (`/health`, PDF, validation, session, mutation, `/`) define no `add_header` directives and inherit the `server` block headers intact.

---

## 2. Edge Topologies: Direct Nginx vs. Optional Cloudflare Proxy

SevaPath supports two mutually exclusive edge networking topologies:

### Topology A: Direct Nginx Edge (ACTIVE DEFAULT)
- **Deployment:** Nginx directly terminates public TLS and receives client TCP connections.
- **Client IP Resolution:** `$remote_addr` contains the genuine TCP client address.
- **Trust Boundary:** Untrusted incoming `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Port`, and `CF-Connecting-IP` headers are discarded by Nginx. Nginx explicitly overwrites `X-Forwarded-For $remote_addr` when proxying to Gunicorn.

### Topology B: Optional Cloudflare Proxy (DISABLED BY DEFAULT)
- **Deployment:** Cloudflare CDN/WAF sits in front of the VPS.
- **Activation Procedure:**
  1. Un-comment the `set_real_ip_from` CIDR blocks, `real_ip_header CF-Connecting-IP;`, and `real_ip_recursive on;` in `deployment/nginx/sevapath.conf`.
  2. Only official Cloudflare edge IP ranges are trusted.
  3. Nginx translates `CF-Connecting-IP` into `$remote_addr`, and passes the sanitized real client IP to Gunicorn via `X-Forwarded-For`.
- **CIDR Maintenance:** Official Cloudflare IP ranges must be periodically verified from `https://www.cloudflare.com/ips-v4` and `https://www.cloudflare.com/ips-v6`.

---

## 3. Rate Limiting Zones & Route/Method Coverage

Nginx enforces deterministic per-minute request quotas using `$binary_remote_addr` and returns HTTP `429 Too Many Requests` (`limit_req_status 429;`):

| Zone Name | Scope / Target Endpoints | Rate | Burst | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `general_zone` | `/`, `/services`, `/service/<slug>`, `/set-language/*`, `/service/<slug>/print` | `60r/m` | `20 nodelay` | Prevents aggressive crawling of public catalog pages. |
| `pdf_zone` | `/service/<slug>/download-pdf` | `5r/m` | `2 nodelay` | Throttles CPU- and memory-intensive ReportLab compilation. |
| `validation_zone` | `/api/validate-format` | `15r/m` | `5 nodelay` | Protects regex validation engine from enumeration/scraping. |
| `mutation_zone` | `/api/service/<slug>/applicability`, `/toggle`, `/reset` | `30r/m` | `10 nodelay` | Protects SQLite transaction serialization during DFA mutations. |
| `session_zone` | `/api/csrf-token`, `/api/citizen/session`, `/rotate`, `/logout` | `10r/m` | `5 nodelay` | Mitigates session creation floods. |
| **Exempt** | `/health`, `/health?check=ready` | Exempt | N/A | Restricted strictly to `allow 127.0.0.1; allow ::1; deny all;`. |

> [!NOTE]
> **HTTP Method Behavior:** Nginx `location` blocks match URI paths across **all** HTTP methods. Any request (including `GET`, `POST`, `HEAD`, `OPTIONS`) hitting a rate-limited location consumes quota from that zone before Gunicorn/Flask evaluates method rules.

---

## 4. Logging Privacy, Zero-Payload Integrity & Pseudonymous Correlation

SevaPath enforces privacy-preserving telemetry in `app/__init__.py`:
- **Single-Line Structured JSON:** Emits single-line JSON log records with `timestamp`, `level`, `logger`, `message`, `method`, `path`, `status_code`, `duration_ms`, and `session_ref`.
- **Zero-Payload Logging:** Request bodies, form inputs, `/api/validate-format` payloads, and PII (names, phone numbers, email addresses, government IDs) are **never** logged.
- **Pseudonymous Session Correlation:** Logs only `SHA-256(raw_token)[:12]`; raw cookies/tokens and raw client IPs are never logged by default.
- **Fault Tolerance:** Logging hooks are wrapped in defensive `try...except` blocks so logging errors never disrupt application requests.

---

## 5. Periodic Health & Operational Security Monitor (`monitor_health.py`)

The automated health daemon runs every 5 minutes under systemd (`sevapath-monitor.timer`).

### Local vs. Remote R2 Publication Verification

`monitor_health.py` separates local publication freshness from remote R2 publication verification:

1. **Local Publication (`check_publication_freshness`):**
   - Inspects `${BACKUP_DIR}/archive/sevapath_backup_*.manifest.json` (Phase 5.3 manifest schema).
   - Evaluates `created_at` age:
     - `<= 6.0h`: Healthy
     - `6.0h – 6.5h`: Grace period (Healthy)
     - `> 6.5h – 8.0h`: Warning
     - `> 8.0h`: Critical
2. **Remote R2 Publication (`check_remote_publication`):**
   - Uses read-only `rclone cat ${R2_REMOTE}:${R2_BUCKET}/pointers/latest_verified.json` (default `cloudflare-r2:sevapath-backups/pointers/latest_verified.json`) with a 15-second bounded timeout.
   - Validates pointer fields (`latest_verified_id`, `published_at`, `target_tier`, `ciphertext_path`, `manifest_path`, `status == "PUBLISHED"`).
   - Cross-checks `latest_verified_id` against the latest local manifest's `backup_id`.
   - Verifies the referenced remote ciphertext object exists via `rclone lsjson ${R2_REMOTE}:${R2_BUCKET}/${ciphertext_path}` and matches `ciphertext_bytes` when local manifest metadata is available.
   - Never silently marks remote verification successful when R2 is unreachable: timeouts/unavailable `rclone` return `WARNING`; missing pointers, missing ciphertext objects, malformed JSON, mismatches, or stale pointers (`> 8.0h`) return `CRITICAL`.

### R2 Monitoring Credential Requirements & Restrictions
- The monitoring service uses the VPS's existing read-only `rclone` configuration (`/etc/sevapath/rclone.conf` / `production.env` within `ReadOnlyPaths=/etc/sevapath`).
- Credentials are never passed on the command line or logged in error output.
- The monitor never writes or modifies R2 pointers, never decrypts backups, and never holds the Age private key.

### Trust Boundary: Publication vs. Owner Qualification

> [!IMPORTANT]
> The VPS environment possesses zero knowledge of the offline Age private key or the Owner Qualification Ledger.

- Both `local_publication_freshness`, `remote_publication_verification`, and the overall report **unconditionally** emit:
  ```json
  "owner_qualification_status": "UNKNOWN"
  ```
- `OWNER_QUALIFIED` is **never** inferred from local manifests, R2 pointers, ciphertext existence, or checksums. Owner qualification remains an offline owner-workstation operation.

---

## 6. SQLite Read-Only Diagnostic & TLS Probe Design

### SQLite Read-Only Diagnostic (`check_sqlite_readonly`)
- Connects using SQLite read-only URI mode (`file:<path>?mode=ro`, `uri=True`) with `busy_timeout = 2000ms` and executes `SELECT 1;`.
- Compatible with `ProtectSystem=strict` and `ReadOnlyPaths=/opt/sevapath/shared/instance` (zero database or `-shm`/`-wal` writes).
- **Explicit Limitation:** This diagnostic proves database file readability and SQLite query responsiveness within 2 seconds. It **cannot** and does **not** claim to verify SQLite writer-lock acquisition.

### TLS Certificate Inspection (`check_tls_expiration`)
- Probes the local HTTPS endpoint (`127.0.0.1:443` with SNI `SEVAPATH_DOMAIN`) over a bounded 5-second TLS socket handshake to retrieve the served leaf certificate and inspect `notAfter` via `openssl x509 -enddate -noout`.
- Avoids granting the unprivileged `sevapath` user filesystem access to `/etc/letsencrypt` or private key directories.
- Thresholds: Warning `<= 30 days`, Critical `<= 7 days`.

### Threshold Reference Table

| Diagnostic Check | Warning Threshold | Critical Threshold |
| :--- | :--- | :--- |
| **Local / Remote Publication** | `> 6.5h` elapsed (6.0h–6.5h grace) | `> 8.0h` elapsed, missing, or mismatch |
| **Disk Free Space** | `< 100 MB` free **OR** `>= 85%` used | `< 50 MB` free **OR** `>= 90%` used |
| **Inode Utilization** | `>= 80%` used | `>= 90%` used |
| **SQLite WAL Size** | `> 100 MB` | `> 250 MB` |
| **SQLite Read-Only Check** | Query failure / timeout (2s) | Database file missing |
| **TLS Certificate** | `<= 30 days` remaining (or probe error) | `<= 7 days` remaining |

---

## 7. Incident Response, Alerting & Rollback

- **Diagnostic-First SQLite Response:** Never automatically restart Gunicorn on SQLite warnings, never run `PRAGMA integrity_check` during peak traffic, and never delete `-wal`/`-shm` files. Inspect with `ps aux | grep gunicorn` and `PRAGMA wal_checkpoint(PASSIVE);` if WAL grows abnormally.
- **Alert Transport:** Dispatches JSON reports to `ALERT_WEBHOOK_URL` (from `/etc/sevapath/production.env`) with 5s timeout and 2 retries (3 attempts). Failures emit a `CRITICAL` event to `journald`.
- **Systemd Installation (Linux VPS Only):** Copy `sevapath-monitor.service` and `sevapath-monitor.timer` to `/etc/systemd/system/`, run `sudo systemctl daemon-reload`, and `sudo systemctl enable --now sevapath-monitor.timer`.

---

## 8. Linux-Only Deployment Verification Still Required

Static configuration tests on macOS (`tests/test_operational_security.py`) do **not** verify Linux runtime behavior. The following checks must be executed on the Linux VPS during deployment:
1. `sudo nginx -t` to validate Nginx configuration syntax.
2. Live HTTP/HTTPS curl tests against Nginx to verify `429` rate-limit enforcement across all 5 zones and single non-duplicated security headers.
3. `sudo systemd-analyze verify /etc/systemd/system/sevapath-monitor.service /etc/systemd/system/sevapath-monitor.timer`.
4. `sudo systemctl start sevapath-monitor.service && sudo journalctl -u sevapath-monitor.service -n 20` to verify `ProtectSystem=strict`, read-only SQLite access, `rclone` R2 pointer inspection, and local TLS probe execution as user `sevapath`.
