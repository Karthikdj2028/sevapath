"""
SevaPath Phase 5.4 Operational Security, Telemetry & Monitoring Test Suite.

Test Classification:
- [BEHAVIORAL PYTHON]: Executes real Flask test client, SQLite, logging, and file I/O.
- [MOCKED EXTERNAL]: Mocks external commands/network (rclone, openssl, statvfs, socket/ssl).
- [STATIC CONFIG]: Inspects Nginx and systemd config files (does NOT prove Linux runtime execution on macOS).
"""

import hashlib
import json
import logging
import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from app import create_app, StructuredJsonFormatter
from deployment.scripts import monitor_health
from deployment.scripts.monitor_health import (
    STATUS_CRITICAL,
    STATUS_HEALTHY,
    STATUS_UNKNOWN,
    STATUS_WARNING,
    EXIT_CRITICAL,
    EXIT_HEALTHY,
    EXIT_WARNING,
    check_disk_and_inodes,
    check_publication_freshness,
    check_remote_publication,
    check_sqlite_readonly,
    check_tls_expiration,
    check_wal_size,
    run_all_checks,
    send_alert,
)


# ==============================================================================
# 1. HTTP Security Response Headers & HSTS Contracts [BEHAVIORAL PYTHON]
# ==============================================================================

def test_response_security_headers_nominal(client):
    """[BEHAVIORAL PYTHON] Verifies defense-in-depth security headers on direct Flask responses."""
    resp = client.get("/")
    assert resp.status_code == 200

    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "DENY"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "camera=()" in resp.headers.get("Permissions-Policy", "")
    assert "microphone=()" in resp.headers.get("Permissions-Policy", "")
    assert "geolocation=()" in resp.headers.get("Permissions-Policy", "")


def test_hsts_applied_only_on_https():
    """
    [BEHAVIORAL PYTHON] Verifies Strict-Transport-Security:
    - Absent on unencrypted HTTP requests.
    - Present on HTTPS requests with max-age=2592000 and no includeSubDomains/preload.
    """
    app = create_app("testing")
    client = app.test_client()

    http_resp = client.get("/", base_url="http://localhost")
    assert "Strict-Transport-Security" not in http_resp.headers

    https_resp = client.get("/", base_url="https://localhost")
    assert "Strict-Transport-Security" in https_resp.headers
    hsts_val = https_resp.headers.get("Strict-Transport-Security")
    assert hsts_val == "max-age=2592000"
    assert "includeSubDomains" not in hsts_val
    assert "preload" not in hsts_val


def test_csp_directives_exact_and_template_compatibility(client):
    """[BEHAVIORAL PYTHON] Verifies exact CSP directives and Phase 6 template compatibility."""
    resp = client.get("/service/income-certificate")
    assert resp.status_code == 200

    csp = resp.headers.get("Content-Security-Policy")
    assert csp is not None

    expected_directives = [
        "default-src 'self'",
        "script-src 'self' 'unsafe-inline'",
        "style-src 'self' 'unsafe-inline'",
        "img-src 'self' data:",
        "font-src 'self'",
        "connect-src 'self'",
        "frame-ancestors 'none'",
        "base-uri 'self'",
        "form-action 'self'",
    ]
    for directive in expected_directives:
        assert directive in csp, f"Expected directive '{directive}' missing from CSP: {csp}"


# ==============================================================================
# 2. Nginx Static Configuration, Rate Limits & Header Suppression [STATIC CONFIG]
# ==============================================================================

def test_nginx_exact_rate_limits_and_bursts():
    """
    [STATIC CONFIG] Verifies exact adopted per-minute rate limits and burst values in sevapath.conf.
    NOTE: This is a static configuration test and does NOT prove live Nginx runtime enforcement.
    """
    conf_path = os.path.join(os.path.dirname(__file__), "..", "deployment", "nginx", "sevapath.conf")
    with open(conf_path, "r", encoding="utf-8") as f:
        conf = f.read()

    assert "limit_req_status 429;" in conf

    # Exact per-minute zone definitions using $binary_remote_addr
    assert "limit_req_zone $binary_remote_addr zone=general_zone:10m rate=60r/m;" in conf
    assert "limit_req_zone $binary_remote_addr zone=pdf_zone:10m rate=5r/m;" in conf
    assert "limit_req_zone $binary_remote_addr zone=validation_zone:10m rate=15r/m;" in conf
    assert "limit_req_zone $binary_remote_addr zone=mutation_zone:10m rate=30r/m;" in conf
    assert "limit_req_zone $binary_remote_addr zone=session_zone:10m rate=10r/m;" in conf

    # Exact burst values at locations
    assert "limit_req zone=general_zone burst=20 nodelay;" in conf
    assert "limit_req zone=pdf_zone burst=2 nodelay;" in conf
    assert "limit_req zone=validation_zone burst=5 nodelay;" in conf
    assert "limit_req zone=mutation_zone burst=10 nodelay;" in conf
    assert "limit_req zone=session_zone burst=5 nodelay;" in conf


def test_nginx_route_coverage_header_suppression_and_cloudflare():
    """
    [STATIC CONFIG] Verifies route matching, upstream header suppression (proxy_hide_header),
    static location add_header inheritance, and Cloudflare disabled-by-default boundary.
    """
    conf_path = os.path.join(os.path.dirname(__file__), "..", "deployment", "nginx", "sevapath.conf")
    with open(conf_path, "r", encoding="utf-8") as f:
        conf = f.read()

    # Route coverage matching Flask blueprints
    assert "location ~* ^/service/[^/]+/download-pdf$" in conf
    assert "location = /api/validate-format" in conf
    assert "location ~* ^/api/(csrf-token|citizen/(session|rotate|logout))$" in conf
    assert "location ~* ^/api/service/[^/]+/(applicability|toggle|reset)$" in conf

    # Health check exempt from rate limits and restricted to loopback
    health_start = conf.find("location /health")
    assert health_start != -1
    health_block = conf[health_start:conf.find("}", health_start)]
    assert "allow 127.0.0.1;" in health_block
    assert "allow ::1;" in health_block
    assert "deny all;" in health_block
    assert "limit_req" not in health_block

    # Duplicate security header suppression via proxy_hide_header
    for header_name in (
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
        "Permissions-Policy",
        "Content-Security-Policy",
        "Strict-Transport-Security",
    ):
        assert f"proxy_hide_header {header_name};" in conf
        assert f"add_header {header_name} " in conf

    # Static location re-declares all security headers due to Nginx add_header inheritance
    static_start = conf.find("location /static/")
    assert static_start != -1
    static_block = conf[static_start:conf.find("}", static_start)]
    assert 'add_header X-Content-Type-Options "nosniff" always;' in static_block
    assert 'add_header X-Frame-Options "DENY" always;' in static_block
    assert 'add_header Referrer-Policy "strict-origin-when-cross-origin" always;' in static_block
    assert 'add_header Permissions-Policy' in static_block
    assert 'add_header Strict-Transport-Security "max-age=2592000" always;' in static_block
    assert 'add_header Content-Security-Policy' in static_block

    # Cloudflare trust boundary disabled by default
    assert "TOPOLOGY A: Direct Nginx Edge (ACTIVE DEFAULT)" in conf
    assert "TOPOLOGY B: Optional Cloudflare Proxy (DISABLED BY DEFAULT)" in conf
    assert "# real_ip_header CF-Connecting-IP;" in conf


# ==============================================================================
# 3. Privacy, Structured Logging & Pseudonymous Correlation [BEHAVIORAL PYTHON]
# ==============================================================================

def test_validation_endpoint_zero_payload_logging(client, caplog):
    """[BEHAVIORAL PYTHON] Verifies POST /api/validate-format never logs submitted values."""
    sensitive_phone = "9876543210"
    payload = {"field_type": "phone", "value": sensitive_phone, "lang": "en"}

    with caplog.at_level(logging.INFO, logger="sevapath"):
        resp = client.post("/api/validate-format", json=payload)
        assert resp.status_code == 200

    for record in caplog.records:
        assert sensitive_phone not in record.message
        assert sensitive_phone not in getattr(record, "path", "")
        formatted = StructuredJsonFormatter().format(record)
        assert sensitive_phone not in formatted


def test_pseudonymous_session_reference_in_logging(client, caplog):
    """[BEHAVIORAL PYTHON] Verifies raw session tokens are never logged; only truncated SHA-256."""
    raw_token = "citizen_secret_session_token_999"
    expected_ref = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()[:12]

    client.set_cookie("sevapath_session", raw_token)

    with caplog.at_level(logging.INFO):
        resp = client.get("/")
        assert resp.status_code == 200

    found_session_ref = False
    for record in caplog.records:
        assert raw_token not in record.message
        formatted = StructuredJsonFormatter().format(record)
        assert raw_token not in formatted
        if getattr(record, "session_ref", None) == expected_ref:
            found_session_ref = True

    assert found_session_ref, "Expected truncated SHA-256 session_ref in structured logs"


def test_structured_json_formatter_contract():
    """[BEHAVIORAL PYTHON] Verifies StructuredJsonFormatter emits strictly single-line JSON."""
    formatter = StructuredJsonFormatter()
    record = logging.LogRecord(
        name="sevapath.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=100,
        msg="Test event message",
        args=(),
        exc_info=None
    )
    record.method = "GET"
    record.path = "/services"
    record.status_code = 200
    record.duration_ms = 4.5
    record.session_ref = "abcdef123456"

    line = formatter.format(record)
    assert "\n" not in line
    data = json.loads(line)
    assert data["level"] == "INFO"
    assert data["method"] == "GET"
    assert data["session_ref"] == "abcdef123456"


# ==============================================================================
# 4. Local & Remote R2 Publication Freshness & Trust Boundary
# ==============================================================================

def _write_phase53_manifest(archive_dir, backup_id: str, age_hours: float, ciphertext_bytes: int = 4096):
    ts = datetime.now(timezone.utc) - timedelta(hours=age_hours)
    manifest_data = {
        "backup_id": backup_id,
        "created_at": ts.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "schema_version": "1.0",
        "database_bytes": 8192,
        "database_sha256": "a" * 64,
        "ciphertext_bytes": ciphertext_bytes,
        "ciphertext_sha256": "b" * 64,
        "integrity_check": "ok",
        "foreign_key_check": "ok",
        "status": "PUBLISHED",
    }
    manifest_file = archive_dir / f"{backup_id}.manifest.json"
    manifest_file.write_text(json.dumps(manifest_data), encoding="utf-8")
    os.utime(manifest_file, (ts.timestamp(), ts.timestamp()))
    return manifest_file


def test_local_publication_freshness_thresholds(tmp_path):
    """
    [BEHAVIORAL PYTHON] Verifies Phase 5.3 local manifest freshness in archive/:
    <=6.0h healthy, 6.0-6.5h grace (healthy), >6.5h warning, >8.0h critical.
    """
    backup_dir = tmp_path / "backups"
    archive_dir = backup_dir / "archive"
    archive_dir.mkdir(parents=True)

    # Fresh (3.0h) -> HEALTHY
    f1 = _write_phase53_manifest(archive_dir, "sevapath_backup_20261201_100000_aaa111", 3.0)
    res = check_publication_freshness(str(backup_dir))
    assert res["status"] == STATUS_HEALTHY
    assert res["owner_qualification_status"] == STATUS_UNKNOWN
    f1.unlink()

    # Grace period (6.2h) -> HEALTHY (within grace)
    f2 = _write_phase53_manifest(archive_dir, "sevapath_backup_20261201_070000_bbb222", 6.2)
    res = check_publication_freshness(str(backup_dir))
    assert res["status"] == STATUS_HEALTHY
    assert "grace" in res["details"].lower()
    f2.unlink()

    # Aging (7.0h) -> WARNING
    f3 = _write_phase53_manifest(archive_dir, "sevapath_backup_20261201_060000_ccc333", 7.0)
    res = check_publication_freshness(str(backup_dir))
    assert res["status"] == STATUS_WARNING
    f3.unlink()

    # Stale (9.0h) -> CRITICAL
    f4 = _write_phase53_manifest(archive_dir, "sevapath_backup_20261201_040000_ddd444", 9.0)
    res = check_publication_freshness(str(backup_dir))
    assert res["status"] == STATUS_CRITICAL
    f4.unlink()

    # Missing manifests -> CRITICAL
    res = check_publication_freshness(str(backup_dir))
    assert res["status"] == STATUS_CRITICAL


def test_remote_r2_valid_pointer_and_ciphertext(monkeypatch, tmp_path):
    """[MOCKED EXTERNAL] Verifies valid R2 pointer, matching local manifest, and ciphertext existence."""
    backup_id = "sevapath_backup_20261201_120000_abc123def456"
    published_at = (datetime.now(timezone.utc) - timedelta(hours=2.0)).strftime("%Y-%m-%dT%H:%M:%SZ")
    pointer_payload = {
        "latest_verified_id": backup_id,
        "published_at": published_at,
        "target_tier": "verified/daily",
        "ciphertext_path": f"verified/daily/{backup_id}.sqlite.enc",
        "manifest_path": f"manifests/daily/{backup_id}.manifest.json",
        "status": "PUBLISHED",
    }
    lsjson_payload = [{"Path": f"{backup_id}.sqlite.enc", "Name": f"{backup_id}.sqlite.enc", "Size": 4096}]

    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/rclone" if cmd == "rclone" else None)

    def mock_run(cmd, **kwargs):
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        if cmd[1] == "cat":
            proc.stdout = json.dumps(pointer_payload)
        elif cmd[1] == "lsjson":
            proc.stdout = json.dumps(lsjson_payload)
        return proc

    monkeypatch.setattr(subprocess, "run", mock_run)

    local_info = {"latest_backup_id": backup_id, "ciphertext_bytes": 4096}
    res = check_remote_publication(local_manifest_info=local_info)
    assert res["status"] == STATUS_HEALTHY
    assert res["remote_verified"] is True
    assert res["ciphertext_exists"] is True
    assert res["owner_qualification_status"] == STATUS_UNKNOWN


def test_remote_r2_missing_pointer(monkeypatch):
    """[MOCKED EXTERNAL] Verifies missing R2 pointer returns CRITICAL."""
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/rclone")

    def mock_run(cmd, **kwargs):
        proc = MagicMock()
        proc.returncode = 3
        proc.stdout = ""
        proc.stderr = "object not found: pointers/latest_verified.json"
        return proc

    monkeypatch.setattr(subprocess, "run", mock_run)
    res = check_remote_publication()
    assert res["status"] == STATUS_CRITICAL
    assert res["remote_verified"] is False
    assert res["owner_qualification_status"] == STATUS_UNKNOWN


def test_remote_r2_missing_ciphertext(monkeypatch):
    """[MOCKED EXTERNAL] Verifies pointer referencing a missing R2 ciphertext returns CRITICAL."""
    backup_id = "sevapath_backup_20261201_120000_missingenc"
    pointer_payload = {
        "latest_verified_id": backup_id,
        "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target_tier": "verified/daily",
        "ciphertext_path": f"verified/daily/{backup_id}.sqlite.enc",
        "manifest_path": f"manifests/daily/{backup_id}.manifest.json",
        "status": "PUBLISHED",
    }
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/rclone")

    def mock_run(cmd, **kwargs):
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        if cmd[1] == "cat":
            proc.stdout = json.dumps(pointer_payload)
        elif cmd[1] == "lsjson":
            proc.stdout = "[]"
        return proc

    monkeypatch.setattr(subprocess, "run", mock_run)
    res = check_remote_publication()
    assert res["status"] == STATUS_CRITICAL
    assert res["ciphertext_exists"] is False
    assert res["owner_qualification_status"] == STATUS_UNKNOWN


def test_remote_r2_invalid_pointer_json(monkeypatch):
    """[MOCKED EXTERNAL] Verifies malformed pointer JSON returns CRITICAL."""
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/rclone")

    def mock_run(cmd, **kwargs):
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = "{not-valid-json"
        proc.stderr = ""
        return proc

    monkeypatch.setattr(subprocess, "run", mock_run)
    res = check_remote_publication()
    assert res["status"] == STATUS_CRITICAL
    assert res["owner_qualification_status"] == STATUS_UNKNOWN


def test_remote_r2_mismatched_manifest_or_size(monkeypatch):
    """[MOCKED EXTERNAL] Verifies local/remote ID mismatch returns CRITICAL."""
    pointer_payload = {
        "latest_verified_id": "sevapath_backup_20261201_120000_remote",
        "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target_tier": "verified/daily",
        "ciphertext_path": "verified/daily/sevapath_backup_20261201_120000_remote.sqlite.enc",
        "manifest_path": "manifests/daily/sevapath_backup_20261201_120000_remote.manifest.json",
        "status": "PUBLISHED",
    }
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/rclone")

    def mock_run(cmd, **kwargs):
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = json.dumps(pointer_payload)
        proc.stderr = ""
        return proc

    monkeypatch.setattr(subprocess, "run", mock_run)
    local_info = {"latest_backup_id": "sevapath_backup_20261201_120000_local", "ciphertext_bytes": 4096}
    res = check_remote_publication(local_manifest_info=local_info)
    assert res["status"] == STATUS_CRITICAL
    assert "mismatch" in res["error"].lower()


def test_remote_r2_timeout_and_stale_publication(monkeypatch):
    """[MOCKED EXTERNAL] Verifies rclone timeout returns WARNING and stale remote pointer returns CRITICAL."""
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/rclone")

    # 1. Timeout
    def mock_timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=15)

    monkeypatch.setattr(subprocess, "run", mock_timeout)
    res_timeout = check_remote_publication()
    assert res_timeout["status"] == STATUS_WARNING
    assert "timeout" in res_timeout["error"].lower()

    # 2. Stale (> 8.0h)
    backup_id = "sevapath_backup_20261201_010000_stale"
    stale_ts = (datetime.now(timezone.utc) - timedelta(hours=10.0)).strftime("%Y-%m-%dT%H:%M:%SZ")
    pointer_payload = {
        "latest_verified_id": backup_id,
        "published_at": stale_ts,
        "target_tier": "verified/daily",
        "ciphertext_path": f"verified/daily/{backup_id}.sqlite.enc",
        "manifest_path": f"manifests/daily/{backup_id}.manifest.json",
        "status": "PUBLISHED",
    }

    def mock_stale(cmd, **kwargs):
        proc = MagicMock()
        proc.returncode = 0
        proc.stderr = ""
        if cmd[1] == "cat":
            proc.stdout = json.dumps(pointer_payload)
        elif cmd[1] == "lsjson":
            proc.stdout = json.dumps([{"Name": f"{backup_id}.sqlite.enc", "Size": 4096}])
        return proc

    monkeypatch.setattr(subprocess, "run", mock_stale)
    res_stale = check_remote_publication()
    assert res_stale["status"] == STATUS_CRITICAL
    assert res_stale["owner_qualification_status"] == STATUS_UNKNOWN


def test_owner_qualification_always_unknown_on_vps(tmp_path, monkeypatch):
    """
    [BEHAVIORAL PYTHON + MOCKED EXTERNAL]
    TRUST BOUNDARY INVARIANT: VPS must ALWAYS report owner_qualification_status == 'UNKNOWN'.
    """
    backup_dir = tmp_path / "backups"
    archive_dir = backup_dir / "archive"
    archive_dir.mkdir(parents=True)

    backup_id = "sevapath_backup_20261201_120000_trust"
    manifest_data = {
        "backup_id": backup_id,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "status": "PUBLISHED",
        "owner_qualification_status": "OWNER_QUALIFIED",
    }
    (archive_dir / f"{backup_id}.manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")

    local_res = check_publication_freshness(str(backup_dir))
    assert local_res["owner_qualification_status"] == STATUS_UNKNOWN

    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    remote_res = check_remote_publication(local_manifest_info=local_res)
    assert remote_res["owner_qualification_status"] == STATUS_UNKNOWN


# ==============================================================================
# 5. Capacity, WAL & Read-Only SQLite Diagnostic [BEHAVIORAL / MOCKED]
# ==============================================================================

def test_disk_and_inode_thresholds(monkeypatch, tmp_path):
    """[MOCKED EXTERNAL] Verifies byte vs percentage disk thresholds and inode thresholds."""
    class MockStatVFS:
        def __init__(self, f_blocks, f_bfree, f_bavail, f_files, f_favail, f_frsize=4096):
            self.f_blocks = f_blocks
            self.f_bfree = f_bfree
            self.f_bavail = f_bavail
            self.f_files = f_files
            self.f_favail = f_favail
            self.f_frsize = f_frsize

    monkeypatch.setattr(os, "statvfs", lambda path: MockStatVFS(2621440, 2097152, 2097152, 1000000, 900000))
    assert check_disk_and_inodes(str(tmp_path))["status"] == STATUS_HEALTHY

    monkeypatch.setattr(os, "statvfs", lambda path: MockStatVFS(40960, 20480, 20480, 1000000, 900000))
    assert check_disk_and_inodes(str(tmp_path))["status"] == STATUS_WARNING

    monkeypatch.setattr(os, "statvfs", lambda path: MockStatVFS(2621440, 367001, 367001, 1000000, 900000))
    assert check_disk_and_inodes(str(tmp_path))["status"] == STATUS_WARNING

    monkeypatch.setattr(os, "statvfs", lambda path: MockStatVFS(2621440, 7680, 7680, 1000000, 900000))
    assert check_disk_and_inodes(str(tmp_path))["status"] == STATUS_CRITICAL

    monkeypatch.setattr(os, "statvfs", lambda path: MockStatVFS(2621440, 2097152, 2097152, 1000000, 180000))
    assert check_disk_and_inodes(str(tmp_path))["status"] == STATUS_WARNING

    monkeypatch.setattr(os, "statvfs", lambda path: MockStatVFS(2621440, 2097152, 2097152, 1000000, 80000))
    assert check_disk_and_inodes(str(tmp_path))["status"] == STATUS_CRITICAL


def test_wal_size_thresholds(tmp_path):
    """[BEHAVIORAL PYTHON] Verifies SQLite WAL size boundaries (100MB warning, 250MB critical)."""
    db_path = tmp_path / "test.sqlite"
    db_path.write_text("sqlite", encoding="utf-8")
    wal_path = tmp_path / "test.sqlite-wal"

    assert check_wal_size(str(db_path))["status"] == STATUS_HEALTHY

    with open(wal_path, "wb") as f:
        f.seek(10 * 1024 * 1024 - 1)
        f.write(b"\0")
    assert check_wal_size(str(db_path))["status"] == STATUS_HEALTHY

    with open(wal_path, "wb") as f:
        f.seek(120 * 1024 * 1024 - 1)
        f.write(b"\0")
    assert check_wal_size(str(db_path))["status"] == STATUS_WARNING

    with open(wal_path, "wb") as f:
        f.seek(260 * 1024 * 1024 - 1)
        f.write(b"\0")
    assert check_wal_size(str(db_path))["status"] == STATUS_CRITICAL


def test_readonly_sqlite_diagnostic_behavior(tmp_path):
    """
    [BEHAVIORAL PYTHON] Verifies read-only SQLite diagnostic (?mode=ro, SELECT 1):
    - Works cleanly even on a read-only (0444) database file in a read-only directory (0555).
    - Never modifies database contents.
    - Explicitly documents read-only diagnostic scope.
    """
    ro_dir = tmp_path / "ro_instance"
    ro_dir.mkdir()
    db_path = ro_dir / "diag.sqlite"

    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE test_data (id INTEGER PRIMARY KEY, val TEXT);")
    conn.execute("INSERT INTO test_data (val) VALUES ('persisted');")
    conn.commit()
    conn.close()

    # Enforce strict read-only permissions
    os.chmod(db_path, 0o444)
    os.chmod(ro_dir, 0o555)
    try:
        res = check_sqlite_readonly(str(db_path), timeout_sec=2.0)
        assert res["status"] == STATUS_HEALTHY
        assert res["diagnostic_scope"] == "read_only_connectivity"
        assert res["duration_ms"] is not None
        assert "does not test writer-lock acquisition" in res["details"]
    finally:
        os.chmod(ro_dir, 0o755)
        os.chmod(db_path, 0o644)

    # Verify database contents untouched
    verify_conn = sqlite3.connect(str(db_path))
    assert verify_conn.execute("SELECT val FROM test_data;").fetchall() == [("persisted",)]
    verify_conn.close()


def test_readonly_sqlite_diagnostic_missing_file(tmp_path):
    """[BEHAVIORAL PYTHON] Verifies missing database returns CRITICAL."""
    res = check_sqlite_readonly(str(tmp_path / "nonexistent.sqlite"))
    assert res["status"] == STATUS_CRITICAL


# ==============================================================================
# 6. TLS Probe, Alert Transport & Exit Codes
# ==============================================================================

def test_tls_expiration_calculations_and_probe_failure(tmp_path, monkeypatch):
    """
    [MOCKED EXTERNAL] Verifies:
    - TLS expiry calculation thresholds (>30d healthy, <=30d warning, <=7d critical).
    - TLS probe connection timeout/failure returns WARNING cleanly.
    """
    cert_file = tmp_path / "test_cert.pem"
    cert_file.write_text("DUMMY CERTIFICATE", encoding="utf-8")
    cert_path = str(cert_file)

    def mock_subprocess(days_from_now: float):
        expiry_dt = datetime.now(timezone.utc) + timedelta(days=days_from_now)
        fmt_str = expiry_dt.strftime("%b %d %H:%M:%S %Y GMT")
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = f"notAfter={fmt_str}\n"
        return mock_proc

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: mock_subprocess(45))
    assert check_tls_expiration(cert_path=cert_path)["status"] == STATUS_HEALTHY

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: mock_subprocess(20))
    assert check_tls_expiration(cert_path=cert_path)["status"] == STATUS_WARNING

    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: mock_subprocess(4))
    assert check_tls_expiration(cert_path=cert_path)["status"] == STATUS_CRITICAL

    # TLS network probe failure / timeout
    def mock_connect_timeout(*args, **kwargs):
        raise socket.timeout("timed out")

    monkeypatch.setattr(socket, "create_connection", mock_connect_timeout)
    probe_res = check_tls_expiration(tls_host="127.0.0.1", tls_port=443, timeout_sec=1.0)
    assert probe_res["status"] == STATUS_WARNING
    assert "failed" in probe_res["error"].lower()


def test_tls_probe_success_with_mocked_socket(monkeypatch):
    """[MOCKED EXTERNAL] Verifies bounded local TLS probe path without filesystem cert access."""
    class MockSSLSock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def getpeercert(self, binary_form=False):
            return b"DER_BYTES" if binary_form else {}

    class MockSock:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: MockSock())
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", lambda self, sock, server_hostname=None: MockSSLSock())
    monkeypatch.setattr(ssl, "DER_cert_to_PEM_cert", lambda der: "-----BEGIN CERTIFICATE-----\nMII\n-----END CERTIFICATE-----\n")

    expiry_dt = datetime.now(timezone.utc) + timedelta(days=60)
    mock_proc = MagicMock()
    mock_proc.returncode = 0
    mock_proc.stdout = f"notAfter={expiry_dt.strftime('%b %d %H:%M:%S %Y GMT')}\n"
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: mock_proc)

    res = check_tls_expiration(tls_host="127.0.0.1", tls_port=443, tls_server_name="sevapath.example")
    assert res["status"] == STATUS_HEALTHY
    assert res["probe_target"] == "127.0.0.1:443"


def test_alert_transport_bounded_retries(caplog):
    """[BEHAVIORAL PYTHON] Verifies alert dispatch retry limit and journald critical log on failure."""
    payload = {"summary": "Disk Space Critical", "overall_status": STATUS_CRITICAL}

    with caplog.at_level(logging.WARNING):
        success = send_alert("http://127.0.0.1:59999/nonexistent", payload, max_retries=1, timeout_sec=0.1)
        assert success is False

    critical_logs = [r for r in caplog.records if r.levelname == "CRITICAL"]
    assert len(critical_logs) >= 1
    assert "Alert delivery failed after 2 attempts" in critical_logs[0].message


def test_monitoring_exit_codes_and_overall_aggregation(monkeypatch):
    """[MOCKED EXTERNAL] Verifies exit codes: 0 HEALTHY, 1 WARNING, 2 CRITICAL."""
    monkeypatch.setattr(monitor_health, "check_liveness_and_readiness", lambda *args, **kwargs: {"status": STATUS_HEALTHY})
    monkeypatch.setattr(monitor_health, "check_publication_freshness", lambda *args, **kwargs: {"status": STATUS_HEALTHY})
    monkeypatch.setattr(monitor_health, "check_remote_publication", lambda *args, **kwargs: {"status": STATUS_HEALTHY})
    monkeypatch.setattr(monitor_health, "check_disk_and_inodes", lambda *args, **kwargs: {"status": STATUS_HEALTHY})
    monkeypatch.setattr(monitor_health, "check_wal_size", lambda *args, **kwargs: {"status": STATUS_HEALTHY})
    monkeypatch.setattr(monitor_health, "check_sqlite_readonly", lambda *args, **kwargs: {"status": STATUS_HEALTHY})
    monkeypatch.setattr(monitor_health, "check_backup_timer", lambda *args, **kwargs: {"status": STATUS_HEALTHY})

    status, _, code = run_all_checks()
    assert status == STATUS_HEALTHY
    assert code == EXIT_HEALTHY

    monkeypatch.setattr(monitor_health, "check_wal_size", lambda *args, **kwargs: {"status": STATUS_WARNING})
    status, _, code = run_all_checks()
    assert status == STATUS_WARNING
    assert code == EXIT_WARNING

    monkeypatch.setattr(monitor_health, "check_remote_publication", lambda *args, **kwargs: {"status": STATUS_CRITICAL})
    status, _, code = run_all_checks()
    assert status == STATUS_CRITICAL
    assert code == EXIT_CRITICAL


# ==============================================================================
# 7. Systemd Monitoring Unit Sandboxing Contracts [STATIC CONFIG]
# ==============================================================================

def test_systemd_monitor_units_contracts():
    """
    [STATIC CONFIG] Verifies sevapath-monitor.service and sevapath-monitor.timer contracts.
    NOTE: Static file inspection only; Linux runtime verification requires systemd on Linux.
    """
    service_path = os.path.join(os.path.dirname(__file__), "..", "deployment", "systemd", "sevapath-monitor.service")
    timer_path = os.path.join(os.path.dirname(__file__), "..", "deployment", "systemd", "sevapath-monitor.timer")

    with open(service_path, "r", encoding="utf-8") as f:
        service_content = f.read()

    assert "User=sevapath" in service_content
    assert "Group=sevapath" in service_content
    assert "ProtectSystem=strict" in service_content
    assert "NoNewPrivileges=true" in service_content
    assert "MemoryDenyWriteExecute=true" in service_content
    assert "ReadOnlyPaths=/opt/sevapath /opt/sevapath/shared/instance /var/backups/sevapath /etc/sevapath" in service_content
    active_lines = [
        line.strip() for line in service_content.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    active_text = "\n".join(active_lines)
    assert "/etc/letsencrypt" not in active_text
    assert "ReadWritePaths=/opt/sevapath/shared/instance" not in active_text
    assert "TimeoutSec=60" in service_content

    with open(timer_path, "r", encoding="utf-8") as f:
        timer_content = f.read()

    assert "OnUnitActiveSec=5min" in timer_content
    assert "Persistent=true" in timer_content
    assert "WantedBy=timers.target" in timer_content
