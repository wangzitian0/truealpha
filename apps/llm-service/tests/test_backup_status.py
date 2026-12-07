"""Tests for read-only backup_status SSOT reader (#2010)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from llm_service.config import Settings
from llm_service.services.admin_service import BACKUP_RPO_HOURS, read_backup_status


def test_backup_status_not_configured_without_paths() -> None:
    status = read_backup_status("", "")
    assert status["status"] == "not_configured"
    assert status["rpo_hours"] == BACKUP_RPO_HOURS
    assert "BACKUP_MANIFEST_PATH" in status["summary"]


def test_backup_status_reads_unix_epoch_manifest_and_rehearsal(tmp_path: Path) -> None:
    now = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
    manifest = tmp_path / "staging-manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "environment": "staging",
                "generated_at": int((now - timedelta(hours=30)).timestamp()),
                "artifacts": [
                    {
                        "service_id": "finance_report/postgres",
                        "created_at": int((now - timedelta(hours=2)).timestamp()),
                    },
                    {
                        "service_id": "truealpha/postgres",
                        "created_at": int((now - timedelta(hours=24)).timestamp()),
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    rehearsal = tmp_path / "restore-rehearsal-latest.json"
    rehearsal.write_text(
        json.dumps(
            {
                "ran_at": (now - timedelta(hours=20)).isoformat(),
                "infra2_sha": "8f3c54c79774f798",
                "ok": True,
                "services": {"truealpha/postgres": {"ok": True}},
            }
        ),
        encoding="utf-8",
    )

    fresh = read_backup_status(manifest, rehearsal, now=now)
    assert fresh["status"] == "fresh"
    assert fresh["age_hours"] == 24.0
    assert fresh["last_backup_at"] == "2026-12-06T10:00:00Z"
    assert fresh["last_rehearsal_at"] == "2026-12-06T14:00:00Z"
    assert fresh["rehearsal_ok"] is True

    stale = read_backup_status(manifest, rehearsal, now=now + timedelta(hours=170))
    assert stale["status"] == "stale"

    rehearsal.write_text(
        json.dumps(
            {
                "ran_at": (now - timedelta(hours=1)).isoformat(),
                "ok": False,
                "services": {"truealpha/postgres": {"ok": False, "error": "missing table"}},
            }
        ),
        encoding="utf-8",
    )
    failed = read_backup_status(manifest, rehearsal, now=now)
    assert failed["status"] == "failed"
    assert failed["rehearsal_ok"] is False
    assert "missing table" in failed["summary"]


def test_backup_status_handles_missing_and_corrupt_files(tmp_path: Path) -> None:
    missing = read_backup_status(tmp_path / "absent.json", "")
    assert missing["status"] == "not_recorded"

    corrupt = tmp_path / "bad.json"
    corrupt.write_text("{not-json", encoding="utf-8")
    failed = read_backup_status(corrupt, "")
    assert failed["status"] == "failed"
    assert "unreadable" in failed["summary"]


def test_settings_declares_backup_paths() -> None:
    assert "backup_manifest_path" in Settings.model_fields
    assert "restore_rehearsal_status_path" in Settings.model_fields
