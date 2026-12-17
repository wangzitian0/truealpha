"""Release identity contract: RELEASE_ID / ENV_MANIFEST_PATH hashing & Settings resolution (#784, #1367)."""

from __future__ import annotations

from pathlib import Path

import pytest
from data_engine import release_identity
from data_engine.config import Settings

pytestmark = pytest.mark.gate
REPO = Path(__file__).resolve().parents[3]
CONSTANT_ID = "release-manifest:c2df9469104c19bee89d8104e3df0041d2740e1e34b1b93aa3e66baf150cf57f"


def test_release_identity_measures_manifest_and_migrations(tmp_path: Path) -> None:
    manifest, migs = REPO / release_identity.ENV_MANIFEST_PATH, REPO / "db/migrations"
    assert release_identity.ENV_MANIFEST_PATH.as_posix() == "apps/data-engine/required-env.generated.json"
    assert manifest.is_file()
    a = release_identity.measure(git_commit_sha="v0.0.49", migrations_path=migs, env_manifest_path=manifest)
    b = release_identity.measure(git_commit_sha="v0.0.50", migrations_path=migs, env_manifest_path=manifest)
    assert a.manifest_id == f"release-manifest:{a.content_sha256}" and len(a.content_sha256) == 64
    assert a.manifest_id != b.manifest_id and a.manifest_id != CONSTANT_ID
    assert a.payload["environment_contract_sha256"] == release_identity.environment_contract_sha256(manifest)
    with pytest.raises(RuntimeError, match="environment manifest"):
        release_identity.measure(git_commit_sha="v0.0.49", migrations_path=migs, env_manifest_path=tmp_path / "x.json")
    with pytest.raises(RuntimeError, match="migration set"):
        release_identity.measure(
            git_commit_sha="v0.0.49", migrations_path=tmp_path / "missing", env_manifest_path=manifest
        )


def test_settings_resolves_canonical_release_keys_only(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("RELEASE_ID", "CAPTURE_APPROVED_BY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("RELEASE_MANIFEST_ID", "release-manifest:" + "e" * 64)
    monkeypatch.setenv("TRUEALPHA_CAPTURE_APPROVED_BY", "zitian")
    retired = Settings(_env_file=None)
    assert retired.release_id == "" and retired.capture_approved_by == ""
    monkeypatch.setenv("RELEASE_ID", "release-manifest:" + "f" * 64)
    monkeypatch.setenv("IMAGE_DIGEST", "sha256:" + "d" * 64)
    monkeypatch.setenv("CONFIGURATION_SHA256", "a" * 64)
    monkeypatch.setenv("CAPTURE_APPROVED_BY", "wangzitian0")
    s = Settings(_env_file=None)
    assert (s.release_id, s.image_digest, s.configuration_sha256, s.capture_approved_by) == (
        "release-manifest:" + "f" * 64,
        "sha256:" + "d" * 64,
        "a" * 64,
        "wangzitian0",
    )
