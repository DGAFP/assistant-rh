"""Unit tests for the Mode M1 Kapsule data jobs CLI and deploy/ingestion manifests (#674)."""

from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
MANIFESTS_DIR = REPO_ROOT / "deploy" / "ingestion"

SPEC = importlib.util.spec_from_file_location("k8s_data_jobs", REPO_ROOT / "scripts" / "k8s_data_jobs.py")
assert SPEC and SPEC.loader
k8s_data_jobs = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(k8s_data_jobs)

FAKE_DIGESTS = {name: f"sha256:{idx + 1:064x}" for idx, name in enumerate(k8s_data_jobs.IMAGE_NAMES)}
NOW = datetime(2026, 12, 8, 22, 0, 0, tzinfo=timezone.utc)


def _parse(argv: list[str]):
    return k8s_data_jobs.build_parser().parse_args(argv)


def test_all_deploy_ingestion_manifests_parse_and_enforce_hardening() -> None:
    kustomization = yaml.safe_load((MANIFESTS_DIR / "kustomization.yaml").read_text(encoding="utf-8"))
    resources = kustomization["resources"]
    assert len(resources) == 9

    cronjobs = {}
    for filename in resources:
        path = MANIFESTS_DIR / filename
        assert path.is_file(), f"Missing manifest listed in kustomization.yaml: {filename}"
        docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8")) if isinstance(d, dict)]
        assert docs
        for doc in docs:
            assert doc["metadata"]["namespace"] == "assistant-rh-ingestion"
            if doc["kind"] == "CronJob":
                cronjobs[doc["metadata"]["name"]] = doc

    for name, doc in cronjobs.items():
        job_labels = doc["spec"]["jobTemplate"].get("metadata", {}).get("labels", {})
        assert job_labels.get("assistant-rh/pipeline"), f"{name} missing spec.jobTemplate.metadata.labels"

    data_cronjobs = {name: doc for name, doc in cronjobs.items() if name.startswith("data-")}
    assert set(data_cronjobs) == {
        "data-service-public-delta",
        "data-legifrance-delta",
        "data-pdf-mi-delta",
        "data-pdf-masa-delta",
        "data-pdf-matte-delta",
        "data-pdf-mso-delta",
    }
    for name, doc in data_cronjobs.items():
        spec = doc["spec"]
        assert spec["suspend"] is False, f"{name} must be active in production"
        assert spec["concurrencyPolicy"] == "Forbid"
        assert spec["timeZone"] == "Europe/Paris"
        job_spec = spec["jobTemplate"]["spec"]
        assert job_spec["backoffLimit"] == 0
        pod_spec = job_spec["template"]["spec"]
        assert pod_spec["serviceAccountName"] == "data-ingestion"
        assert pod_spec["automountServiceAccountToken"] is False
        assert pod_spec["nodeSelector"] == {"k8s.scaleway.com/workload": "ingestion"}
        assert pod_spec["tolerations"] == [
            {"key": "k8s.scaleway.com/workload", "operator": "Equal", "value": "ingestion", "effect": "NoSchedule"}
        ]
        assert pod_spec["securityContext"]["runAsNonRoot"] is True
        all_containers = list(pod_spec.get("initContainers") or []) + list(pod_spec["containers"])
        for container in all_containers:
            sc = container["securityContext"]
            assert sc["allowPrivilegeEscalation"] is False
            assert sc["readOnlyRootFilesystem"] is True
            assert sc["capabilities"] == {"drop": ["ALL"]}

    legi_pod = data_cronjobs["data-legifrance-delta"]["spec"]["jobTemplate"]["spec"]["template"]["spec"]
    legi_gate = legi_pod["containers"][0]["command"]
    assert legi_gate[legi_gate.index("--only-table") + 1] == "rag_chunks_dgafp"

    legi_apply = _parse(["run", "--source", "legifrance", "--mode", "apply", "--confirm-prod"])
    legi_job = k8s_data_jobs.build_job_manifest(legi_apply, digests=FAKE_DIGESTS, now=NOW)
    legi_cli_gate = legi_job["spec"]["template"]["spec"]["containers"][0]["command"]
    assert legi_cli_gate == legi_gate

    # Verify legifrance medallion fits on PRO2-XS (3800m / 14Gi allocatable).
    legi_medallion = legi_pod["initContainers"][0]
    assert legi_medallion["resources"]["requests"] == {"cpu": "2000m", "memory": "6Gi"}
    assert legi_medallion["resources"]["limits"] == {"cpu": "3500m", "memory": "10Gi"}


def test_service_public_apply_chain_and_plan_neutralization() -> None:
    # Plan mode neutralizes ingestion, embeddings, gates, and S3 writes, and requires no --confirm-prod.
    plan_args = _parse(["run", "--source", "service-public", "--target-env", "prod", "--mode", "plan"])
    plan_job = k8s_data_jobs.build_job_manifest(plan_args, digests=FAKE_DIGESTS, now=NOW)
    pod = plan_job["spec"]["template"]["spec"]
    assert "initContainers" not in pod
    assert [c["name"] for c in pod["containers"]] == ["medallion"]
    assert "--delta" in pod["containers"][0]["command"]
    assert "--from-grist" in pod["containers"][0]["command"]
    assert "--sync-object-storage" not in pod["containers"][0]["command"]

    # Legifrance plan mode also skips S3 sync / remote delete.
    legi_plan = _parse(["run", "--source", "legifrance", "--target-env", "prod", "--mode", "plan"])
    legi_job = k8s_data_jobs.build_job_manifest(legi_plan, digests=FAKE_DIGESTS, now=NOW)
    legi_cmd = legi_job["spec"]["template"]["spec"]["containers"][0]["command"]
    assert "--from-object-storage" in legi_cmd
    assert "--sync-object-storage" not in legi_cmd
    assert "--delete-remote" not in legi_cmd

    # Mutating prod apply without --confirm-prod fails closed.
    unconfirmed = _parse(["run", "--source", "service-public", "--target-env", "prod", "--mode", "apply"])
    with pytest.raises(ValueError, match="--confirm-prod"):
        k8s_data_jobs.build_job_manifest(unconfirmed, digests=FAKE_DIGESTS, now=NOW)

    # Confirmed apply builds the 5-step sequential chain with RO secret for gates.
    apply_args = _parse(
        ["run", "--source", "service-public", "--target-env", "prod", "--mode", "apply", "--confirm-prod"]
    )
    apply_job = k8s_data_jobs.build_job_manifest(apply_args, digests=FAKE_DIGESTS, now=NOW)
    pod = apply_job["spec"]["template"]["spec"]
    steps = list(pod["initContainers"]) + list(pod["containers"])
    assert [c["name"] for c in steps] == [
        "medallion",
        "ingest",
        "embeddings",
        "quality-gates",
        "embedding-coverage-gate",
    ]
    assert "--sync-object-storage" in steps[0]["command"]
    assert steps[3]["envFrom"][1] == {"secretRef": {"name": "rag-health-runtime"}}
    assert steps[4]["envFrom"][1] == {"secretRef": {"name": "rag-health-runtime"}}
    assert "--dsn-env" in steps[3]["command"] and "RAG_HEALTH_POSTGRES_DSN" in steps[3]["command"]


def test_pdf_plan_is_read_only_and_labels_match_cronjobs() -> None:
    plan_args = _parse(["run", "--source", "mi", "--target-env", "prod", "--mode", "plan"])
    plan_job = k8s_data_jobs.build_job_manifest(plan_args, digests=FAKE_DIGESTS, now=NOW)
    assert plan_job["metadata"]["labels"]["assistant-rh/pipeline"] == "pdf-mi"
    assert plan_job["spec"]["template"]["metadata"]["labels"]["assistant-rh/pipeline"] == "pdf-mi"
    cmd = plan_job["spec"]["template"]["spec"]["containers"][0]["command"]
    assert "--ingest" in cmd and "--dry-run" in cmd
    assert "--sync-object-storage" not in cmd

    apply_args = _parse(["run", "--source", "mi", "--target-env", "prod", "--mode", "apply", "--confirm-prod"])
    apply_job = k8s_data_jobs.build_job_manifest(apply_args, digests=FAKE_DIGESTS, now=NOW)
    steps = list(apply_job["spec"]["template"]["spec"]["initContainers"]) + list(
        apply_job["spec"]["template"]["spec"]["containers"]
    )
    assert "--sync-object-storage" in steps[0]["command"]
    assert "--ingest" in steps[0]["command"]
    assert "--dry-run" not in steps[0]["command"]


def test_r2_and_wipe_guardrails() -> None:
    # R2 apply without --r2-reviewed-cache is rejected.
    r2_apply = _parse(["run", "--source", "r2", "--target-env", "prod", "--mode", "apply", "--confirm-prod"])
    with pytest.raises(ValueError, match="--r2-reviewed-cache"):
        k8s_data_jobs.build_job_manifest(r2_apply, digests=FAKE_DIGESTS, now=NOW)

    # R2 generate mutates prod Gold S3 cache, so prod requires --confirm-prod (staging does not).
    r2_gen_unconfirmed = _parse(["run", "--source", "r2", "--target-env", "prod", "--mode", "generate", "--r2-limit", "50"])
    with pytest.raises(ValueError, match="--confirm-prod"):
        k8s_data_jobs.build_job_manifest(r2_gen_unconfirmed, digests=FAKE_DIGESTS, now=NOW)

    r2_gen = _parse(
        ["run", "--source", "r2", "--target-env", "prod", "--mode", "generate", "--r2-limit", "50", "--confirm-prod"]
    )
    job = k8s_data_jobs.build_job_manifest(r2_gen, digests=FAKE_DIGESTS, now=NOW)
    cmd = job["spec"]["template"]["spec"]["containers"][0]["command"]
    assert "--mode" in cmd and "generate" in cmd
    assert "--limit" in cmd and "50" in cmd

    # Wipe guardrail rejects default --delta as well as --no-run-embeddings.
    wipe_with_delta = _parse(
        [
            "run",
            "--source",
            "service-public",
            "--target-env",
            "prod",
            "--mode",
            "apply",
            "--confirm-prod",
            "--wipe-existing-chunks",
        ]
    )
    with pytest.raises(ValueError, match="--no-delta"):
        k8s_data_jobs.build_job_manifest(wipe_with_delta, digests=FAKE_DIGESTS, now=NOW)

    bad_wipe = _parse(
        [
            "run",
            "--source",
            "service-public",
            "--target-env",
            "prod",
            "--mode",
            "apply",
            "--confirm-prod",
            "--no-delta",
            "--wipe-existing-chunks",
            "--no-run-embeddings",
        ]
    )
    with pytest.raises(ValueError, match="--wipe-existing-chunks"):
        k8s_data_jobs.build_job_manifest(bad_wipe, digests=FAKE_DIGESTS, now=NOW)


def test_feedback_grist_sync_dry_run_runs_on_apps_pool_without_confirm_prod() -> None:
    # Placeholder GRIST_FEEDBACK_DOC_ID must be rejected.
    missing_doc = _parse(
        [
            "run",
            "--source",
            "feedback-grist-sync",
            "--mode",
            "apply",
            "--grist-dry-run",
            "--grist-doc-id",
            "REPLACE_WITH_GRIST_DOC_ID",
        ]
    )
    with pytest.raises(ValueError, match="GRIST_FEEDBACK_DOC_ID"):
        k8s_data_jobs.build_job_manifest(missing_doc, digests=FAKE_DIGESTS, now=NOW)

    # Default --mode plan forces --dry-run (safe read-only without --confirm-prod).
    plan_args = _parse(
        [
            "run",
            "--source",
            "feedback-grist-sync",
            "--target-env",
            "prod",
            "--grist-doc-id",
            "doc-prod-123",
            "--grist-since",
            "2026-12-01",
        ]
    )
    plan_job = k8s_data_jobs.build_job_manifest(plan_args, digests=FAKE_DIGESTS, now=NOW)
    assert "--dry-run" in plan_job["spec"]["template"]["spec"]["containers"][0]["command"]

    # Mutating --mode apply without --grist-dry-run requires --confirm-prod.
    unconfirmed_apply = _parse(
        [
            "run",
            "--source",
            "feedback-grist-sync",
            "--target-env",
            "prod",
            "--mode",
            "apply",
            "--grist-doc-id",
            "doc-prod-123",
            "--grist-since",
            "2026-12-01",
        ]
    )
    with pytest.raises(ValueError, match="--confirm-prod"):
        k8s_data_jobs.build_job_manifest(unconfirmed_apply, digests=FAKE_DIGESTS, now=NOW)

    args = _parse(
        [
            "run",
            "--source",
            "feedback-grist-sync",
            "--target-env",
            "prod",
            "--mode",
            "apply",
            "--grist-dry-run",
            "--grist-doc-id",
            "doc-prod-123",
            "--grist-since",
            "2026-12-01",
            "--grist-questions-window-hours",
            "0",
        ]
    )
    job = k8s_data_jobs.build_job_manifest(args, digests=FAKE_DIGESTS, now=NOW)
    pod = job["spec"]["template"]["spec"]
    assert "nodeSelector" not in pod
    assert pod["serviceAccountName"] == "feedback-grist-sync"
    container = pod["containers"][0]
    cmd = container["command"]
    assert "--dry-run" in cmd
    assert "--questions-window-hours" in cmd and "0" in cmd
    env_map = {e["name"]: e["value"] for e in container["env"]}
    assert env_map["GRIST_FEEDBACK_DOC_ID"] == "doc-prod-123"
    assert env_map["GRIST_FEEDBACK_SINCE"] == "2026-12-01"


def test_legifrance_bulk_dump_rejects_plan_mode_and_resolves_from_image_digests(tmp_path: Path) -> None:
    plan_dump = _parse(["run", "--source", "legifrance-bulk-dump", "--target-env", "prod", "--mode", "plan"])
    with pytest.raises(ValueError, match="only supports --mode apply"):
        k8s_data_jobs.build_job_manifest(plan_dump, digests=FAKE_DIGESTS, now=NOW)

    k8s_data_jobs.pin_digests_in_manifests(tmp_path, FAKE_DIGESTS)
    loaded = k8s_data_jobs.load_manifest_images(tmp_path)
    assert loaded["legifrance-bulk-dump"].endswith("@" + FAKE_DIGESTS["legifrance-bulk-dump"])


def test_legifrance_db_writer_skips_ddl_for_non_owner_even_with_different_index_names() -> None:
    from assistant_rh_data_engineering.legifrance.db import (
        LEGACY_TARGET_COLUMNS,
        MODERN_TARGET_COLUMNS,
        LegifranceDbWriter,
    )

    executed: list[str] = []

    class FakeCursor:
        def __init__(self) -> None:
            self._last = ""

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, query, params=None):
            text = str(query)
            self._last = text
            executed.append(text)

        def fetchone(self):
            if "pg_tables" in self._last:
                return (False,)  # table exists, current_user is non-owner (assistant_rh_ingestion)
            return None

        def fetchall(self):
            return []

    class FakeConn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cursor(self):
            return FakeCursor()

        def commit(self):
            pass

    writer = LegifranceDbWriter(dsn="postgresql://synthetic/db")
    writer._connect = lambda: FakeConn()  # type: ignore[method-assign]
    writer._column_types = lambda conn, table: {  # type: ignore[method-assign]
        col: "text" for col in ({**LEGACY_TARGET_COLUMNS, **MODERN_TARGET_COLUMNS})
    }
    writer.ensure_legacy_target_table()
    writer.ensure_modern_target_table()
    assert not any(
        "CREATE TABLE" in q or "CREATE INDEX" in q or "CREATE UNIQUE INDEX" in q or "ALTER TABLE" in q
        for q in executed
    )


def test_wait_for_job_returns_immediately_on_failed_condition(monkeypatch: pytest.MonkeyPatch) -> None:
    import json
    import subprocess

    calls = {"n": 0}

    def fake_run(cmd, **kwargs):
        calls["n"] += 1
        # First call simulates a transient API server blip; second returns Failed.
        if calls["n"] == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="503 Service Unavailable")
        payload = {
            "status": {
                "conditions": [
                    {"type": "Failed", "status": "True", "reason": "BackoffLimitExceeded", "message": "Job failed"}
                ]
            }
        }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(k8s_data_jobs.subprocess, "run", fake_run)
    code, err = k8s_data_jobs._wait_for_job(["kubectl"], "assistant-rh-ingestion", "job-x", 14400, poll_interval=0.01)
    assert code == 1
    assert calls["n"] == 2
    assert "BackoffLimitExceeded" in err


def test_pin_digests_updates_manifests_and_rejects_placeholders(tmp_path: Path) -> None:
    for path in MANIFESTS_DIR.glob("*.yaml"):
        (tmp_path / path.name).write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "image-digests.json").write_text(
        (MANIFESTS_DIR / "image-digests.json").read_text(encoding="utf-8"), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="placeholder"):
        k8s_data_jobs.pin_digests_in_manifests(tmp_path, {"embeddings-job": k8s_data_jobs.PLACEHOLDER_DIGEST})

    changed = k8s_data_jobs.pin_digests_in_manifests(tmp_path, FAKE_DIGESTS)
    assert len(changed) == 9  # image-digests.json + 6 data cronjobs + rag-health-exporter + feedback-grist-sync

    loaded = k8s_data_jobs.load_manifest_images(tmp_path)
    for name in k8s_data_jobs.IMAGE_NAMES:
        assert loaded[name].endswith("@" + FAKE_DIGESTS[name])

    # pin-digests with a different --registry must rewrite all 8 YAML manifests as well as image-digests.json.
    staging_registry = "rg.fr-par.scw.cloud/assistant-rh-staging"
    changed_staging = k8s_data_jobs.pin_digests_in_manifests(tmp_path, FAKE_DIGESTS, registry=staging_registry)
    assert len(changed_staging) == 8  # all 8 YAML files rewritten to staging registry
    loaded_staging = k8s_data_jobs.load_manifest_images(tmp_path, registry=staging_registry)
    for name in k8s_data_jobs.IMAGE_NAMES:
        assert loaded_staging[name] == f"{staging_registry}/{name}@{FAKE_DIGESTS[name]}"
