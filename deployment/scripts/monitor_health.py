#!/usr/bin/env python3
"""
SevaPath Production Health & Operational Security Monitoring Daemon (Phase 5.4).

Executes comprehensive 5-minute operational diagnostics:
1. HTTP Liveness & Readiness Probes (/health, /health?check=ready)
2. Local Backup Publication Freshness (archive/sevapath_backup_*.manifest.json)
3. Remote Cloudflare R2 Publication Verification (pointers/latest_verified.json & ciphertext existence)
   Trust boundary: VPS reports publication only; owner_qualification_status = UNKNOWN always.
4. Disk Space & Filesystem Inode Capacity
5. SQLite Write-Ahead Log (WAL) Size Boundaries
6. Bounded Read-Only SQLite Connectivity Diagnostic (mode=ro, SELECT 1, zero writes)
7. Systemd Backup Timer / Service State
8. TLS Certificate Expiration Monitoring (bounded local HTTPS TLS probe)
9. Configurable Alert Dispatch with Bounded Retries & Journald Failure Logging

Exit Codes:
- 0: HEALTHY
- 1: WARNING
- 2: CRITICAL
- 3: MONITORING EXECUTION FAILURE
"""

import argparse
import glob
import json
import logging
import os
import shutil
import socket
import sqlite3
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

# Configure logging to standard error / journald
logging.basicConfig(
    level=logging.INFO,
    format='{"timestamp": "%(asctime)s", "level": "%(levelname)s", "logger": "%(name)s", "message": "%(message)s"}'
)
logger = logging.getLogger("sevapath.monitor")

# Status Constants
STATUS_HEALTHY = "HEALTHY"
STATUS_WARNING = "WARNING"
STATUS_CRITICAL = "CRITICAL"
STATUS_UNKNOWN = "UNKNOWN"

# Exit Codes
EXIT_HEALTHY = 0
EXIT_WARNING = 1
EXIT_CRITICAL = 2
EXIT_FAILURE = 3


def _parse_iso_utc(raw_ts: str) -> datetime:
    """Parses ISO-8601 UTC timestamp strings (with Z or explicit offset)."""
    if not raw_ts or not isinstance(raw_ts, str):
        raise ValueError("Missing or invalid ISO timestamp")
    if raw_ts.endswith("Z"):
        dt = datetime.fromisoformat(raw_ts[:-1] + "+00:00")
    else:
        dt = datetime.fromisoformat(raw_ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _evaluate_freshness_hours(elapsed_hours: float) -> Tuple[str, str]:
    """
    Evaluates publication freshness against adopted thresholds:
    - <= 6.0h: HEALTHY
    - 6.0h < elapsed <= 6.5h: HEALTHY (grace period)
    - > 6.5h, <= 8.0h: WARNING
    - > 8.0h: CRITICAL
    """
    if elapsed_hours > 8.0:
        return STATUS_CRITICAL, f"Backup publication is stale: {elapsed_hours:.1f}h old (critical threshold > 8.0h)"
    if elapsed_hours > 6.5:
        return STATUS_WARNING, f"Backup publication is aging: {elapsed_hours:.1f}h old (warning threshold > 6.5h)"
    if elapsed_hours > 6.0:
        return STATUS_HEALTHY, f"Backup publication within grace period: {elapsed_hours:.1f}h old (6.0h-6.5h grace)"
    return STATUS_HEALTHY, f"Backup publication is fresh: {elapsed_hours:.1f}h old (target <= 6.0h)"


def check_liveness_and_readiness(base_url: str, timeout_sec: float = 5.0) -> Dict[str, Any]:
    """Probes application liveness (/health) and database readiness (/health?check=ready)."""
    result = {
        "check": "liveness_readiness",
        "status": STATUS_HEALTHY,
        "liveness_status_code": None,
        "readiness_status_code": None,
        "details": {},
        "error": None
    }

    live_url = f"{base_url.rstrip('/')}/health"
    try:
        req = urllib.request.Request(live_url, headers={"User-Agent": "SevaPath-HealthMonitor/1.0"})
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            result["liveness_status_code"] = resp.status
            body = json.loads(resp.read().decode("utf-8"))
            result["details"]["liveness"] = body
            if resp.status != 200 or body.get("status") != "healthy":
                result["status"] = STATUS_CRITICAL
                result["error"] = f"Liveness probe returned unexpected status: {resp.status}, body: {body}"
                return result
    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Liveness probe connection failed: {e}"
        return result

    ready_url = f"{base_url.rstrip('/')}/health?check=ready"
    try:
        req = urllib.request.Request(ready_url, headers={"User-Agent": "SevaPath-HealthMonitor/1.0"})
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            result["readiness_status_code"] = resp.status
            body = json.loads(resp.read().decode("utf-8"))
            result["details"]["readiness"] = body
            if resp.status != 200 or body.get("status") != "ready":
                result["status"] = STATUS_CRITICAL
                result["error"] = f"Readiness probe returned unexpected status: {resp.status}, body: {body}"
                return result
    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Readiness probe connection failed: {e}"
        return result

    return result


def check_publication_freshness(backup_dir: str) -> Dict[str, Any]:
    """
    Inspects local publication freshness from Phase 5.3 backup manifests
    (${BACKUP_DIR}/archive/sevapath_backup_*.manifest.json).

    TRUST BOUNDARY STRICT ENFORCEMENT:
    - The VPS can report only publication freshness.
    - owner_qualification_status MUST ALWAYS report 'UNKNOWN'.
    - Never claim OWNER_QUALIFIED based on local manifests, R2 pointers,
      ciphertext hashes, or backup publication state.
    """
    result = {
        "check": "local_publication_freshness",
        "status": STATUS_HEALTHY,
        "owner_qualification_status": STATUS_UNKNOWN,  # Immutable boundary invariant
        "latest_backup_id": None,
        "created_at": None,
        "elapsed_hours": None,
        "ciphertext_bytes": None,
        "details": "",
        "error": None
    }

    if not os.path.isdir(backup_dir):
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Backup directory does not exist: {backup_dir}"
        return result

    archive_dir = os.path.join(backup_dir, "archive")
    search_dir = archive_dir if os.path.isdir(archive_dir) else backup_dir
    manifests = glob.glob(os.path.join(search_dir, "sevapath_backup_*.manifest.json"))

    if not manifests:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"No Phase 5.3 backup manifests (sevapath_backup_*.manifest.json) found in {search_dir}"
        return result

    manifests.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    latest_manifest_path = manifests[0]

    try:
        with open(latest_manifest_path, "r", encoding="utf-8") as f:
            manifest = json.load(f)

        backup_id = manifest.get("backup_id")
        created_at_raw = manifest.get("created_at")
        pub_status = manifest.get("status")
        ciphertext_bytes = manifest.get("ciphertext_bytes")

        if not backup_id or not created_at_raw:
            raise ValueError("Manifest missing required 'backup_id' or 'created_at' field")
        if pub_status != "PUBLISHED":
            raise ValueError(f"Unexpected manifest status '{pub_status}'; expected 'PUBLISHED'")

        result["latest_backup_id"] = backup_id
        result["created_at"] = created_at_raw
        result["ciphertext_bytes"] = ciphertext_bytes

        created_dt = _parse_iso_utc(created_at_raw)
        now_dt = datetime.now(timezone.utc)
        elapsed_hours = max(0.0, (now_dt - created_dt).total_seconds() / 3600.0)
        result["elapsed_hours"] = round(elapsed_hours, 2)

        status, details = _evaluate_freshness_hours(elapsed_hours)
        result["status"] = status
        result["details"] = details

    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Failed to parse latest manifest {latest_manifest_path}: {e}"

    return result


def check_remote_publication(
    r2_remote: str = "cloudflare-r2",
    r2_bucket: str = "sevapath-backups",
    r2_enabled: bool = True,
    local_manifest_info: Optional[Dict[str, Any]] = None,
    timeout_sec: float = 15.0
) -> Dict[str, Any]:
    """
    Verifies offsite Cloudflare R2 backup publication via read-only rclone queries:
    1. Fetches ${R2_REMOTE}:${R2_BUCKET}/pointers/latest_verified.json.
    2. Validates pointer schema (latest_verified_id, published_at, ciphertext_path, manifest_path, status).
    3. Evaluates pointer published_at freshness.
    4. Cross-checks consistency with local manifest (backup_id and ciphertext_bytes when available).
    5. Confirms referenced remote ciphertext object exists in R2.

    SECURITY & TRUST BOUNDARY:
    - Uses existing read-only rclone configuration; never exposes credentials.
    - Never writes or modifies R2 pointers.
    - Never decrypts backups or accesses the Age private key.
    - owner_qualification_status MUST ALWAYS remain 'UNKNOWN'.
    """
    result = {
        "check": "remote_publication_verification",
        "status": STATUS_HEALTHY,
        "owner_qualification_status": STATUS_UNKNOWN,  # Immutable boundary invariant
        "remote_verified": False,
        "pointer_id": None,
        "published_at": None,
        "elapsed_hours": None,
        "ciphertext_path": None,
        "ciphertext_exists": False,
        "details": "",
        "error": None
    }

    if not r2_enabled:
        result["status"] = STATUS_WARNING
        result["details"] = "Remote R2 verification is disabled (R2_ENABLED=false); offsite publication unverified."
        return result

    if not shutil.which("rclone"):
        result["status"] = STATUS_WARNING
        result["error"] = "rclone binary not found; remote R2 publication cannot be verified."
        return result

    pointer_uri = f"{r2_remote}:{r2_bucket}/pointers/latest_verified.json"

    # 1. Fetch pointers/latest_verified.json (read-only)
    try:
        proc = subprocess.run(
            ["rclone", "cat", pointer_uri],
            capture_output=True,
            text=True,
            timeout=timeout_sec
        )
    except subprocess.TimeoutExpired:
        result["status"] = STATUS_WARNING
        result["error"] = f"Timeout after {timeout_sec}s reading R2 pointer {pointer_uri}"
        return result
    except Exception as e:
        result["status"] = STATUS_WARNING
        result["error"] = f"Failed to execute rclone for {pointer_uri}: {e}"
        return result

    if proc.returncode != 0:
        err_line = (proc.stderr or "").strip().splitlines()[0] if proc.stderr else f"exit code {proc.returncode}"
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Missing or unreadable R2 pointer {pointer_uri}: {err_line}"
        return result

    # 2. Parse & validate pointer JSON
    try:
        pointer = json.loads(proc.stdout)
        if not isinstance(pointer, dict):
            raise ValueError("Pointer JSON root must be an object")

        required_fields = ("latest_verified_id", "published_at", "ciphertext_path", "manifest_path", "status")
        for field in required_fields:
            if not pointer.get(field):
                raise ValueError(f"Pointer JSON missing required field: {field}")

        if pointer["status"] != "PUBLISHED":
            raise ValueError(f"Unexpected pointer status '{pointer['status']}'; expected 'PUBLISHED'")

        pointer_id = pointer["latest_verified_id"]
        published_at_raw = pointer["published_at"]
        ciphertext_path = pointer["ciphertext_path"]

        result["pointer_id"] = pointer_id
        result["published_at"] = published_at_raw
        result["ciphertext_path"] = ciphertext_path

        published_dt = _parse_iso_utc(published_at_raw)
        elapsed_hours = max(0.0, (datetime.now(timezone.utc) - published_dt).total_seconds() / 3600.0)
        result["elapsed_hours"] = round(elapsed_hours, 2)
    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Malformed R2 pointer JSON at {pointer_uri}: {e}"
        return result

    # 3. Consistency check against local manifest (if local manifest was parsed)
    if local_manifest_info and local_manifest_info.get("latest_backup_id"):
        local_id = local_manifest_info["latest_backup_id"]
        if pointer_id != local_id:
            result["status"] = STATUS_CRITICAL
            result["error"] = (
                f"Local/remote publication mismatch: local manifest is '{local_id}', "
                f"but R2 pointer references '{pointer_id}'."
            )
            return result

    # 4. Verify referenced remote ciphertext object exists
    ciphertext_uri = f"{r2_remote}:{r2_bucket}/{ciphertext_path}"
    try:
        ls_proc = subprocess.run(
            ["rclone", "lsjson", ciphertext_uri],
            capture_output=True,
            text=True,
            timeout=timeout_sec
        )
    except subprocess.TimeoutExpired:
        result["status"] = STATUS_WARNING
        result["error"] = f"Timeout after {timeout_sec}s verifying remote ciphertext {ciphertext_uri}"
        return result
    except Exception as e:
        result["status"] = STATUS_WARNING
        result["error"] = f"Failed to execute rclone lsjson for {ciphertext_uri}: {e}"
        return result

    if ls_proc.returncode != 0:
        err_line = (ls_proc.stderr or "").strip().splitlines()[0] if ls_proc.stderr else f"exit code {ls_proc.returncode}"
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Remote ciphertext verification failed for {ciphertext_uri}: {err_line}"
        return result

    try:
        entries = json.loads(ls_proc.stdout)
        if not isinstance(entries, list) or len(entries) == 0:
            result["status"] = STATUS_CRITICAL
            result["error"] = f"Referenced remote ciphertext object does not exist: {ciphertext_uri}"
            return result

        remote_size = entries[0].get("Size")
        if remote_size is not None and remote_size <= 0:
            result["status"] = STATUS_CRITICAL
            result["error"] = f"Referenced remote ciphertext object is empty (Size={remote_size}): {ciphertext_uri}"
            return result

        if (
            local_manifest_info
            and local_manifest_info.get("ciphertext_bytes") is not None
            and remote_size is not None
            and remote_size != local_manifest_info["ciphertext_bytes"]
        ):
            result["status"] = STATUS_CRITICAL
            result["error"] = (
                f"Remote ciphertext size ({remote_size} bytes) mismatches local manifest "
                f"({local_manifest_info['ciphertext_bytes']} bytes) for {pointer_id}."
            )
            return result

        result["ciphertext_exists"] = True
        result["remote_verified"] = True
    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Failed to parse rclone lsjson output for {ciphertext_uri}: {e}"
        return result

    # 5. Evaluate remote publication freshness
    fresh_status, fresh_details = _evaluate_freshness_hours(result["elapsed_hours"])
    result["status"] = fresh_status
    result["details"] = f"R2 pointer '{pointer_id}' and ciphertext verified. {fresh_details}"
    return result


def check_disk_and_inodes(target_path: str) -> Dict[str, Any]:
    """
    Evaluates filesystem free capacity and inode utilization.

    Clearly distinguishes byte thresholds from percentage thresholds:
    - Disk:
      * Warning: free_bytes < 100MB OR disk_used_percent >= 85.0%
      * Critical: free_bytes < 50MB OR disk_used_percent >= 90.0%
    - Inodes:
      * Warning: inode_used_percent >= 80.0%
      * Critical: inode_used_percent >= 90.0%
    """
    result = {
        "check": "disk_and_inodes",
        "status": STATUS_HEALTHY,
        "disk": {},
        "inodes": {},
        "details": "",
        "error": None
    }

    try:
        stat_target = target_path if os.path.exists(target_path) else os.path.dirname(os.path.abspath(target_path))
        stat = os.statvfs(stat_target)

        total_bytes = stat.f_blocks * stat.f_frsize
        free_bytes = stat.f_bavail * stat.f_frsize
        used_bytes = total_bytes - (stat.f_bfree * stat.f_frsize)
        disk_used_pct = round((used_bytes / total_bytes * 100.0), 2) if total_bytes > 0 else 0.0

        free_mb = round(free_bytes / (1024 * 1024), 2)
        total_mb = round(total_bytes / (1024 * 1024), 2)

        result["disk"] = {
            "total_bytes": total_bytes,
            "free_bytes": free_bytes,
            "free_mb": free_mb,
            "total_mb": total_mb,
            "used_percent": disk_used_pct
        }

        total_inodes = stat.f_files
        free_inodes = stat.f_favail
        used_inodes = total_inodes - free_inodes
        inode_used_pct = round((used_inodes / total_inodes * 100.0), 2) if total_inodes > 0 else 0.0

        result["inodes"] = {
            "total_inodes": total_inodes,
            "free_inodes": free_inodes,
            "used_percent": inode_used_pct
        }

        disk_status = STATUS_HEALTHY
        disk_reason = []
        if free_bytes < 50 * 1024 * 1024 or disk_used_pct >= 90.0:
            disk_status = STATUS_CRITICAL
            if free_bytes < 50 * 1024 * 1024:
                disk_reason.append(f"free space {free_mb}MB < 50MB")
            if disk_used_pct >= 90.0:
                disk_reason.append(f"disk utilization {disk_used_pct}% >= 90%")
        elif free_bytes < 100 * 1024 * 1024 or disk_used_pct >= 85.0:
            disk_status = STATUS_WARNING
            if free_bytes < 100 * 1024 * 1024:
                disk_reason.append(f"free space {free_mb}MB < 100MB")
            if disk_used_pct >= 85.0:
                disk_reason.append(f"disk utilization {disk_used_pct}% >= 85%")

        inode_status = STATUS_HEALTHY
        inode_reason = []
        if inode_used_pct >= 90.0:
            inode_status = STATUS_CRITICAL
            inode_reason.append(f"inode utilization {inode_used_pct}% >= 90%")
        elif inode_used_pct >= 80.0:
            inode_status = STATUS_WARNING
            inode_reason.append(f"inode utilization {inode_used_pct}% >= 80%")

        if disk_status == STATUS_CRITICAL or inode_status == STATUS_CRITICAL:
            result["status"] = STATUS_CRITICAL
        elif disk_status == STATUS_WARNING or inode_status == STATUS_WARNING:
            result["status"] = STATUS_WARNING
        else:
            result["status"] = STATUS_HEALTHY

        reasons = disk_reason + inode_reason
        result["details"] = (
            f"Disk: {free_mb}MB free ({disk_used_pct}% used), Inodes: {inode_used_pct}% used. "
            + (f"Alert triggers: [{', '.join(reasons)}]" if reasons else "Nominal capacity.")
        )

    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Failed to read filesystem capacity: {e}"

    return result


def check_wal_size(database_path: str) -> Dict[str, Any]:
    """
    Inspects SQLite Write-Ahead Log (.sqlite-wal) size.

    Thresholds:
    - Healthy: <= 100MB
    - Warning: > 100MB, <= 250MB
    - Critical: > 250MB
    """
    result = {
        "check": "wal_size",
        "status": STATUS_HEALTHY,
        "wal_bytes": 0,
        "wal_mb": 0.0,
        "details": "",
        "error": None
    }

    wal_path = f"{database_path}-wal"
    if not os.path.exists(wal_path):
        result["details"] = "WAL file does not exist (0 bytes active WAL)."
        return result

    try:
        wal_bytes = os.path.getsize(wal_path)
        wal_mb = round(wal_bytes / (1024 * 1024), 2)
        result["wal_bytes"] = wal_bytes
        result["wal_mb"] = wal_mb

        if wal_bytes > 250 * 1024 * 1024:
            result["status"] = STATUS_CRITICAL
            result["details"] = f"WAL file exceeds critical threshold: {wal_mb}MB > 250MB"
        elif wal_bytes > 100 * 1024 * 1024:
            result["status"] = STATUS_WARNING
            result["details"] = f"WAL file exceeds warning threshold: {wal_mb}MB > 100MB"
        else:
            result["status"] = STATUS_HEALTHY
            result["details"] = f"WAL file nominal: {wal_mb}MB <= 100MB"

    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Failed to inspect WAL file {wal_path}: {e}"

    return result


def check_sqlite_readonly(database_path: str, timeout_sec: float = 2.0) -> Dict[str, Any]:
    """
    Executes a genuinely read-only SQLite connectivity diagnostic (URI ?mode=ro).

    Safety & Scope Contracts:
    - Compatible with strict read-only systemd filesystem sandboxing (ProtectSystem=strict).
    - Bounded to 2.0 seconds (busy_timeout = 2000ms).
    - Executes 'SELECT 1;' only; zero writes, zero WAL/SHM mutations.
    - Connection is closed in every execution path (finally block).
    - LIMITATION: Proves database file readability and SQLite query responsiveness only.
      It does NOT claim to verify SQLite writer-lock acquisition.
    """
    result = {
        "check": "sqlite_readonly_diagnostic",
        "diagnostic_scope": "read_only_connectivity",
        "status": STATUS_HEALTHY,
        "duration_ms": None,
        "details": "",
        "error": None
    }

    if not os.path.isfile(database_path):
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Database file not found: {database_path}"
        return result

    conn = None
    try:
        abs_db = os.path.abspath(database_path)
        conn = sqlite3.connect(f"file:{abs_db}?mode=ro", uri=True, timeout=timeout_sec)
        cursor = conn.cursor()
        cursor.execute("PRAGMA busy_timeout = 2000;")

        start_time = time.monotonic()
        row = cursor.execute("SELECT 1;").fetchone()
        duration = round((time.monotonic() - start_time) * 1000, 2)

        if not row or row[0] != 1:
            result["status"] = STATUS_CRITICAL
            result["error"] = "Read-only SELECT 1 diagnostic returned unexpected result."
            return result

        result["duration_ms"] = duration
        result["status"] = STATUS_HEALTHY
        result["details"] = (
            f"Read-only SQLite diagnostic completed in {duration}ms "
            "(verifies readability only; does not test writer-lock acquisition)."
        )

    except (sqlite3.OperationalError, sqlite3.DatabaseError) as e:
        result["status"] = STATUS_WARNING
        result["error"] = f"Read-only SQLite diagnostic failed: {e}"
        result["details"] = "SQLite read-only query failed within 2-second diagnostic window."
    except Exception as e:
        result["status"] = STATUS_CRITICAL
        result["error"] = f"Unexpected failure during read-only SQLite diagnostic: {e}"
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass

    return result


def check_tls_expiration(
    tls_host: Optional[str] = None,
    tls_port: int = 443,
    tls_server_name: Optional[str] = None,
    cert_path: Optional[str] = None,
    timeout_sec: float = 5.0
) -> Dict[str, Any]:
    """
    Inspects TLS certificate expiration date.

    Preferred production mode: bounded TLS handshake probe to the local HTTPS endpoint
    (e.g. 127.0.0.1:443) so the unprivileged monitor never requires access to
    /etc/letsencrypt or private key directories.
    Fallback/offline mode: reads a specific public certificate file if cert_path is passed.

    Thresholds:
    - Healthy: > 30 days
    - Warning: <= 30 days, > 7 days
    - Critical: <= 7 days (or expired)
    """
    result = {
        "check": "tls_expiration",
        "status": STATUS_HEALTHY,
        "days_remaining": None,
        "expiry_date": None,
        "probe_target": None,
        "details": "",
        "error": None
    }

    pem_input: Optional[str] = None
    openssl_cmd = ["openssl", "x509", "-enddate", "-noout"]

    if tls_host:
        result["probe_target"] = f"{tls_host}:{tls_port}"
        try:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            with socket.create_connection((tls_host, tls_port), timeout=timeout_sec) as sock:
                with ctx.wrap_socket(sock, server_hostname=tls_server_name or tls_host) as ssock:
                    der_cert = ssock.getpeercert(binary_form=True)
                    if not der_cert:
                        result["status"] = STATUS_WARNING
                        result["error"] = "TLS endpoint did not present a peer certificate."
                        return result
                    pem_input = ssl.DER_cert_to_PEM_cert(der_cert)
        except Exception as e:
            result["status"] = STATUS_WARNING
            result["error"] = f"TLS probe to {tls_host}:{tls_port} failed: {e}"
            return result
    elif cert_path:
        if not os.path.isfile(cert_path):
            result["status"] = STATUS_WARNING
            result["error"] = f"Certificate path does not exist: {cert_path}"
            return result
        result["probe_target"] = cert_path
        openssl_cmd.extend(["-in", cert_path])
    else:
        result["status"] = STATUS_HEALTHY
        result["details"] = "No TLS host or certificate path configured. TLS check skipped."
        return result

    try:
        proc = subprocess.run(
            openssl_cmd,
            input=pem_input,
            capture_output=True,
            text=True,
            timeout=timeout_sec
        )
        if proc.returncode != 0:
            result["status"] = STATUS_WARNING
            result["error"] = f"openssl returned non-zero ({proc.returncode}): {proc.stderr.strip()}"
            return result

        output = proc.stdout.strip()
        prefix = "notAfter="
        if not output.startswith(prefix):
            result["status"] = STATUS_WARNING
            result["error"] = f"Unexpected openssl output: {output}"
            return result

        date_str = output[len(prefix):].strip()
        expiry_dt = datetime.strptime(date_str, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        result["expiry_date"] = expiry_dt.isoformat()

        remaining_days = round((expiry_dt - datetime.now(timezone.utc)).total_seconds() / 86400.0, 1)
        result["days_remaining"] = remaining_days

        if remaining_days <= 7.0:
            result["status"] = STATUS_CRITICAL
            result["details"] = f"TLS certificate expires in {remaining_days} days (critical threshold <= 7d)."
        elif remaining_days <= 30.0:
            result["status"] = STATUS_WARNING
            result["details"] = f"TLS certificate expires in {remaining_days} days (warning threshold <= 30d)."
        else:
            result["status"] = STATUS_HEALTHY
            result["details"] = f"TLS certificate valid for {remaining_days} days (target > 30d)."

    except Exception as e:
        result["status"] = STATUS_WARNING
        result["error"] = f"Failed to inspect TLS certificate expiration: {e}"

    return result


def check_backup_timer(timer_unit: str = "sevapath-backup.timer") -> Dict[str, Any]:
    """Inspects systemd backup timer status if systemctl is available."""
    result = {
        "check": "backup_timer",
        "status": STATUS_HEALTHY,
        "active_state": None,
        "details": "",
        "error": None
    }

    if not shutil.which("systemctl"):
        result["status"] = STATUS_HEALTHY
        result["details"] = "systemctl not available on this platform (macOS/container). Timer check skipped."
        return result

    try:
        proc = subprocess.run(
            ["systemctl", "is-active", timer_unit],
            capture_output=True,
            text=True,
            timeout=5
        )
        state = proc.stdout.strip()
        result["active_state"] = state

        if state == "active":
            result["status"] = STATUS_HEALTHY
            result["details"] = f"Systemd timer {timer_unit} is active."
        else:
            result["status"] = STATUS_CRITICAL
            result["details"] = f"Systemd timer {timer_unit} is not active (state: '{state}')."

    except Exception as e:
        result["status"] = STATUS_WARNING
        result["error"] = f"Failed to query systemctl for {timer_unit}: {e}"

    return result


def send_alert(webhook_url: Optional[str], payload: Dict[str, Any], max_retries: int = 2, timeout_sec: float = 5.0) -> bool:
    """
    Dispatches alert payload to configured webhook with safe timeouts and bounded retries.

    If delivery fails, logs a clear critical message to journald/stderr.
    Never exposes webhook credentials or secrets.
    """
    if not webhook_url:
        logger.info("No ALERT_WEBHOOK_URL configured. Alert dispatch skipped.")
        return True

    data = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "SevaPath-HealthMonitor/1.0"
    }

    attempts = max_retries + 1
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(webhook_url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                if 200 <= resp.status < 300:
                    logger.info(f"Alert successfully dispatched on attempt {attempt}/{attempts}.")
                    return True
                logger.warning(f"Alert webhook returned non-2xx status: {resp.status} (attempt {attempt}/{attempts})")
        except Exception as e:
            logger.warning(f"Alert dispatch attempt {attempt}/{attempts} failed: {e}")
            if attempt < attempts:
                time.sleep(1.0)

    logger.critical(
        f"CRITICAL: Alert delivery failed after {attempts} attempts to configured webhook endpoint. "
        f"Alert summary: [{payload.get('summary')}]. Health status: [{payload.get('overall_status')}]."
    )
    return False


def run_all_checks(
    base_url: str = "http://127.0.0.1:8000",
    database_path: str = "/opt/sevapath/shared/instance/sevapath.sqlite",
    backup_dir: str = "/var/backups/sevapath",
    r2_remote: str = "cloudflare-r2",
    r2_bucket: str = "sevapath-backups",
    r2_enabled: bool = True,
    tls_host: Optional[str] = None,
    tls_port: int = 443,
    tls_server_name: Optional[str] = None,
    cert_path: Optional[str] = None,
) -> Tuple[str, Dict[str, Any], int]:
    """Executes all operational checks, evaluates overall status, and calculates exit code."""
    checks = []

    # 1. HTTP probes
    checks.append(check_liveness_and_readiness(base_url))

    # 2. Local publication freshness
    local_pub = check_publication_freshness(backup_dir)
    checks.append(local_pub)

    # 3. Remote R2 pointer & ciphertext verification
    checks.append(
        check_remote_publication(
            r2_remote=r2_remote,
            r2_bucket=r2_bucket,
            r2_enabled=r2_enabled,
            local_manifest_info=local_pub,
        )
    )

    # 4. Capacity & Inodes
    checks.append(check_disk_and_inodes(database_path))

    # 5. SQLite WAL size
    checks.append(check_wal_size(database_path))

    # 6. Read-only SQLite diagnostic
    checks.append(check_sqlite_readonly(database_path))

    # 7. Systemd backup timer
    checks.append(check_backup_timer())

    # 8. TLS certificate expiration
    if tls_host or cert_path:
        checks.append(
            check_tls_expiration(
                tls_host=tls_host,
                tls_port=tls_port,
                tls_server_name=tls_server_name,
                cert_path=cert_path,
            )
        )

    has_critical = any(c.get("status") == STATUS_CRITICAL for c in checks)
    has_warning = any(c.get("status") == STATUS_WARNING for c in checks)

    if has_critical:
        overall_status = STATUS_CRITICAL
        exit_code = EXIT_CRITICAL
    elif has_warning:
        overall_status = STATUS_WARNING
        exit_code = EXIT_WARNING
    else:
        overall_status = STATUS_HEALTHY
        exit_code = EXIT_HEALTHY

    report = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "overall_status": overall_status,
        "owner_qualification_status": STATUS_UNKNOWN,  # Strict boundary invariant
        "checks": checks,
        "summary": f"Health check completed with status {overall_status}."
    }

    return overall_status, report, exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="SevaPath Production Health & Security Monitor")
    parser.add_argument("--base-url", default=os.environ.get("MONITOR_BASE_URL", "http://127.0.0.1:8000"), help="Gunicorn or Nginx base URL")
    parser.add_argument("--database-path", default=os.environ.get("DATABASE_PATH", "/opt/sevapath/shared/instance/sevapath.sqlite"), help="Path to SQLite database")
    parser.add_argument("--backup-dir", default=os.environ.get("BACKUP_DIR", "/var/backups/sevapath"), help="Path to local backup directory")
    parser.add_argument("--r2-remote", default=os.environ.get("R2_REMOTE", "cloudflare-r2"), help="rclone remote name")
    parser.add_argument("--r2-bucket", default=os.environ.get("R2_BUCKET", "sevapath-backups"), help="R2 bucket name")
    parser.add_argument("--r2-enabled", default=os.environ.get("R2_ENABLED", "true"), help="Whether R2 verification is enabled (true/false)")
    parser.add_argument("--tls-host", default=os.environ.get("MONITOR_TLS_HOST", "127.0.0.1"), help="Local HTTPS endpoint host for TLS probe")
    parser.add_argument("--tls-port", type=int, default=int(os.environ.get("MONITOR_TLS_PORT", "443")), help="Local HTTPS endpoint port")
    parser.add_argument("--tls-server-name", default=os.environ.get("SEVAPATH_DOMAIN"), help="SNI server name for TLS probe")
    parser.add_argument("--cert-path", default=os.environ.get("SSL_CERT_PATH"), help="Optional fallback path to public SSL certificate")
    parser.add_argument("--webhook-url", default=os.environ.get("ALERT_WEBHOOK_URL"), help="Alert webhook destination URL")
    args = parser.parse_args()

    r2_enabled_bool = str(args.r2_enabled).strip().lower() == "true"

    try:
        status, report, exit_code = run_all_checks(
            base_url=args.base_url,
            database_path=args.database_path,
            backup_dir=args.backup_dir,
            r2_remote=args.r2_remote,
            r2_bucket=args.r2_bucket,
            r2_enabled=r2_enabled_bool,
            tls_host=args.tls_host,
            tls_port=args.tls_port,
            tls_server_name=args.tls_server_name,
            cert_path=args.cert_path,
        )

        log_msg = json.dumps(report, ensure_ascii=False)
        if status == STATUS_CRITICAL:
            logger.critical(log_msg)
            send_alert(args.webhook_url, report)
        elif status == STATUS_WARNING:
            logger.warning(log_msg)
            send_alert(args.webhook_url, report)
        else:
            logger.info(log_msg)

        return exit_code

    except Exception as e:
        logger.critical(f"FATAL: Monitoring execution failure: {e}")
        return EXIT_FAILURE


if __name__ == "__main__":
    sys.exit(main())
