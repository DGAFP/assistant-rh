#!/usr/bin/env python3
"""Operator CLI (Mode M1) to launch one-off data/ops Kubernetes Jobs in Kapsule (#674)."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFESTS_DIR = REPO_ROOT / "deploy" / "ingestion"
DEFAULT_REGISTRY = "rg.fr-par.scw.cloud/assistant-rh-production"
DEFAULT_NAMESPACE = "assistant-rh-ingestion"

IMAGE_NAMES = (
    "service-public-pipeline",
    "service-public-ingestion",
    "legifrance-bulk-dump",
    "legifrance-pipeline",
    "legifrance-ingestion",
    "pdf-sources-pipeline",
    "embeddings-job",
    "rag-health-exporter",
    "feedback-grist-sync",
)

PDF_MINISTRIES = frozenset({"mi", "masa", "matte", "mso"})
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
PLACEHOLDER_DIGEST = "sha256:" + "0" * 64
K8S_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")


def _security_context_pod() -> dict[str, Any]:
    return {
        "runAsNonRoot": True,
        "runAsUser": 10001,
        "runAsGroup": 10001,
        "fsGroup": 10001,
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def _security_context_container() -> dict[str, Any]:
    return {
        "allowPrivilegeEscalation": False,
        "readOnlyRootFilesystem": True,
        "capabilities": {"drop": ["ALL"]},
    }


def _data_container(
    name: str,
    image: str,
    command: list[str],
    *,
    cpu_req: str,
    mem_req: str,
    cpu_lim: str,
    mem_lim: str,
    secret_name: str = "ingestion-runtime",
    mount_data: bool = True,
) -> dict[str, Any]:
    mounts = [
        {"name": "database-ca", "mountPath": "/etc/scaleway-ca", "readOnly": True},
        {"name": "scratch-tmp", "mountPath": "/tmp"},
    ]
    if mount_data:
        mounts.insert(1, {"name": "scratch-data", "mountPath": "/app/data"})
    return {
        "name": name,
        "image": image,
        "command": command,
        "envFrom": [
            {"configMapRef": {"name": "data-ingestion-config"}},
            {"secretRef": {"name": secret_name}},
        ],
        "securityContext": _security_context_container(),
        "resources": {
            "requests": {"cpu": cpu_req, "memory": mem_req},
            "limits": {"cpu": cpu_lim, "memory": mem_lim},
        },
        "volumeMounts": mounts,
    }


def load_manifest_images(manifests_dir: Path, *, registry: str = DEFAULT_REGISTRY) -> dict[str, str]:
    """Read pinned image references from deploy/ingestion/image-digests.json and *.yaml."""
    images: dict[str, str] = {}
    digests_path = manifests_dir / "image-digests.json"
    clean_registry = registry.rstrip("/")
    if digests_path.is_file():
        raw = json.loads(digests_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for name, digest in raw.items():
                if name in IMAGE_NAMES and isinstance(digest, str) and DIGEST_RE.fullmatch(digest.strip()):
                    images[name] = f"{clean_registry}/{name}@{digest.strip()}"
    for path in sorted(manifests_dir.glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not isinstance(doc, dict):
                continue
            containers = _extract_containers(doc)
            for container in containers:
                ref = str(container.get("image") or "").strip()
                if not ref:
                    continue
                if "@" in ref:
                    base, suffix_val = ref.split("@", 1)
                    suffix = f"@{suffix_val}"
                elif ":" in ref.rsplit("/", 1)[-1]:
                    prefix_part, tag_val = ref.rsplit(":", 1)
                    base = prefix_part
                    suffix = f":{tag_val}"
                else:
                    base = ref
                    suffix = ""
                image_name = base.rsplit("/", 1)[-1]
                if image_name in IMAGE_NAMES:
                    images[image_name] = f"{clean_registry}/{image_name}{suffix}"
    return images


def load_feedback_grist_defaults(manifests_dir: Path) -> dict[str, str]:
    """Read GRIST_FEEDBACK_DOC_ID and GRIST_FEEDBACK_SINCE from feedback-grist-sync-cronjob.yaml."""
    path = manifests_dir / "feedback-grist-sync-cronjob.yaml"
    if not path.is_file():
        return {}
    result: dict[str, str] = {}
    for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
        if not isinstance(doc, dict) or doc.get("kind") != "CronJob":
            continue
        for container in _extract_containers(doc):
            for entry in container.get("env") or []:
                if isinstance(entry, dict) and entry.get("name") in {
                    "GRIST_FEEDBACK_DOC_ID",
                    "GRIST_FEEDBACK_SINCE",
                    "GRIST_API_BASE_URL",
                }:
                    result[str(entry["name"])] = str(entry.get("value") or "").strip()
    return result


def _extract_containers(doc: dict[str, Any]) -> list[dict[str, Any]]:
    spec = doc.get("spec")
    if not isinstance(spec, dict):
        return []
    kind = doc.get("kind")
    if kind == "CronJob":
        pod_spec = spec.get("jobTemplate", {}).get("spec", {}).get("template", {}).get("spec", {})
    elif kind in {"Deployment", "Job"}:
        pod_spec = spec.get("template", {}).get("spec", {})
    else:
        return []
    if not isinstance(pod_spec, dict):
        return []
    return list(pod_spec.get("initContainers") or []) + list(pod_spec.get("containers") or [])


def resolve_image(
    image_name: str,
    *,
    registry: str,
    digests: dict[str, str] | None = None,
    manifest_images: dict[str, str] | None = None,
    image_tag: str = "",
) -> str:
    if image_name not in IMAGE_NAMES:
        raise ValueError(f"Unknown image name: {image_name}")
    if digests and image_name in digests:
        digest = digests[image_name].strip()
        if not DIGEST_RE.fullmatch(digest):
            raise ValueError(f"Invalid digest for {image_name}: {digest!r}")
        if digest == PLACEHOLDER_DIGEST:
            raise ValueError(f"Refusing placeholder digest for {image_name}")
        return f"{registry.rstrip('/')}/{image_name}@{digest}"
    if image_tag:
        return f"{registry.rstrip('/')}/{image_name}:{image_tag}"
    if manifest_images and image_name in manifest_images:
        ref = manifest_images[image_name]
        if PLACEHOLDER_DIGEST in ref:
            raise ValueError(
                f"Image {image_name} still uses placeholder digest in manifests; "
                "pass --digests-file, --image-tag, or run pin-digests first."
            )
        return ref
    raise ValueError(f"Unable to resolve image reference for {image_name}")


def _effective_flags(args: argparse.Namespace) -> tuple[bool, bool, bool]:
    if args.mode in {"plan", "generate"}:
        return False, False, False
    return bool(args.run_ingestion), bool(args.run_embeddings), bool(args.run_gates)


def _validate_run_args(args: argparse.Namespace) -> None:
    if args.source == "r2":
        if args.mode == "apply" and not args.r2_reviewed_cache:
            raise ValueError("R2 apply requires --r2-reviewed-cache after human review.")
    elif args.mode == "generate":
        raise ValueError("--mode generate is only supported for --source r2.")

    if args.source == "legifrance-bulk-dump" and args.mode != "apply":
        raise ValueError("--source legifrance-bulk-dump only supports --mode apply (mutates bronze S3).")

    if args.wipe_existing_chunks:
        if args.source != "service-public":
            raise ValueError("--wipe-existing-chunks is only supported for --source service-public.")
        if args.delta:
            raise ValueError("--wipe-existing-chunks cannot be combined with --delta (pass --no-delta).")
        if args.mode != "apply" or not args.run_ingestion or not args.run_embeddings:
            raise ValueError("--wipe-existing-chunks requires --mode apply with both ingestion and embeddings enabled.")
        if args.embedding_only_column:
            raise ValueError("--wipe-existing-chunks cannot be combined with --embedding-only-column.")

    is_mutating = (
        args.mode in {"apply", "generate"}
        and args.source != "quality-gates"
        and not (args.source == "feedback-grist-sync" and args.grist_dry_run)
    )
    if args.target_env == "prod" and is_mutating and not args.confirm_prod:
        raise ValueError("Mutating production run requires explicit --confirm-prod.")


def build_job_manifest(
    args: argparse.Namespace,
    *,
    digests: dict[str, str] | None = None,
    manifest_images: dict[str, str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    _validate_run_args(args)
    run_ingestion, run_embeddings, run_gates = _effective_flags(args)

    def img(name: str) -> str:
        return resolve_image(
            name,
            registry=args.registry,
            digests=digests,
            manifest_images=manifest_images,
            image_tag=args.image_tag,
        )

    steps: list[dict[str, Any]] = []
    use_ingestion_pool = True
    scratch_size = "6Gi"
    deadline = 14400
    service_account = "data-ingestion"

    if args.source == "service-public":
        medallion_cmd = [
            "data-ingestion",
            "service-public",
            "medallion",
            "--fiche-config",
            args.service_public_fiche_config,
            "--target-env",
            args.target_env,
            "--no-embed",
        ]
        if args.mode == "apply":
            medallion_cmd.append("--sync-object-storage")
        if args.delta:
            medallion_cmd.extend(["--delta", "--from-grist"])
        steps.append(
            _data_container(
                "medallion",
                img("service-public-pipeline"),
                medallion_cmd,
                cpu_req="1000m",
                mem_req="2Gi",
                cpu_lim="2000m",
                mem_lim="4Gi",
            )
        )
        if run_ingestion:
            ingest_cmd = [
                "data-ingestion",
                "service-public",
                "ingest",
                "--fiche-config",
                args.service_public_fiche_config,
                "--target-env",
                args.target_env,
                "--from-object-storage",
                "--dsn-env",
                "SCW_POSTGRES_DSN",
            ]
            if args.delta:
                ingest_cmd.append("--delta")
            if args.wipe_existing_chunks:
                ingest_cmd.append("--wipe-existing-chunks")
            steps.append(
                _data_container(
                    "ingest",
                    img("service-public-ingestion"),
                    ingest_cmd,
                    cpu_req="500m",
                    mem_req="1Gi",
                    cpu_lim="1000m",
                    mem_lim="2Gi",
                )
            )
        if run_embeddings:
            emb_cmd = ["data-ingestion", "embeddings", "service-public", "--dsn-env", "SCW_POSTGRES_DSN"]
            if args.embedding_only_column:
                emb_cmd.extend(["--only-column", args.embedding_only_column])
            steps.append(
                _data_container(
                    "embeddings",
                    img("embeddings-job"),
                    emb_cmd,
                    cpu_req="1000m",
                    mem_req="4Gi",
                    cpu_lim="2000m",
                    mem_lim="8Gi",
                )
            )
        if run_gates:
            steps.append(
                _data_container(
                    "quality-gates",
                    img("embeddings-job"),
                    [
                        "data-ingestion",
                        "quality",
                        "gates",
                        "--target-env",
                        args.target_env,
                        "--source",
                        "service_public",
                        "--blocking",
                        "--dsn-env",
                        "RAG_HEALTH_POSTGRES_DSN",
                    ],
                    cpu_req="250m",
                    mem_req="512Mi",
                    cpu_lim="1000m",
                    mem_lim="1Gi",
                    secret_name="rag-health-runtime",
                    mount_data=False,
                )
            )
            steps.append(
                _data_container(
                    "embedding-coverage-gate",
                    img("embeddings-job"),
                    [
                        "data-ingestion",
                        "embeddings",
                        "service-public",
                        "--dsn-env",
                        "RAG_HEALTH_POSTGRES_DSN",
                        "--check-only",
                        "--coverage-min-pct",
                        "100",
                    ],
                    cpu_req="250m",
                    mem_req="512Mi",
                    cpu_lim="1000m",
                    mem_lim="1Gi",
                    secret_name="rag-health-runtime",
                    mount_data=False,
                )
            )

    elif args.source == "legifrance":
        scratch_size = "10Gi"
        deadline = 21600
        medallion_cmd = [
            "data-ingestion",
            "legifrance",
            "medallion",
            "--target-env",
            args.target_env,
            "--from-object-storage",
            "--no-embed",
        ]
        if args.mode == "apply":
            medallion_cmd.extend(["--sync-object-storage", "--delete-remote"])
        if args.delta:
            medallion_cmd.append("--delta")
        steps.append(
            _data_container(
                "medallion",
                img("legifrance-pipeline"),
                medallion_cmd,
                cpu_req="2000m",
                mem_req="6Gi",
                cpu_lim="3500m",
                mem_lim="10Gi",
            )
        )
        if run_ingestion:
            ingest_cmd = [
                "data-ingestion",
                "legifrance",
                "ingest",
                "--target-env",
                args.target_env,
                "--from-object-storage",
                "--load-all-artifacts",
                "--dsn-env",
                "SCW_POSTGRES_DSN",
            ]
            if args.delta:
                ingest_cmd.append("--delta")
            steps.append(
                _data_container(
                    "ingest",
                    img("legifrance-ingestion"),
                    ingest_cmd,
                    cpu_req="500m",
                    mem_req="1Gi",
                    cpu_lim="1000m",
                    mem_lim="2Gi",
                )
            )
        if run_embeddings:
            emb_cmd = ["data-ingestion", "embeddings", "legifrance", "--dsn-env", "SCW_POSTGRES_DSN"]
            if args.embedding_only_column:
                emb_cmd.extend(["--only-column", args.embedding_only_column])
            steps.append(
                _data_container(
                    "embeddings",
                    img("embeddings-job"),
                    emb_cmd,
                    cpu_req="1000m",
                    mem_req="4Gi",
                    cpu_lim="2000m",
                    mem_lim="8Gi",
                )
            )
        if run_gates:
            steps.append(
                _data_container(
                    "quality-gates",
                    img("embeddings-job"),
                    [
                        "data-ingestion",
                        "quality",
                        "gates",
                        "--target-env",
                        args.target_env,
                        "--source",
                        "legifrance",
                        "--blocking",
                        "--dsn-env",
                        "RAG_HEALTH_POSTGRES_DSN",
                    ],
                    cpu_req="250m",
                    mem_req="512Mi",
                    cpu_lim="1000m",
                    mem_lim="1Gi",
                    secret_name="rag-health-runtime",
                    mount_data=False,
                )
            )
            steps.append(
                _data_container(
                    "embedding-coverage-gate",
                    img("embeddings-job"),
                    [
                        "data-ingestion",
                        "embeddings",
                        "legifrance",
                        "--dsn-env",
                        "RAG_HEALTH_POSTGRES_DSN",
                        "--check-only",
                        "--only-table",
                        "rag_chunks_dgafp",
                        "--coverage-min-pct",
                        "100",
                    ],
                    cpu_req="250m",
                    mem_req="512Mi",
                    cpu_lim="1000m",
                    mem_lim="1Gi",
                    secret_name="rag-health-runtime",
                    mount_data=False,
                )
            )

    elif args.source == "legifrance-bulk-dump":
        scratch_size = "10Gi"
        deadline = 14400
        cmd = [
            "data-ingestion",
            "legifrance",
            "bulk-dump",
            "--target-env",
            args.target_env,
            "--article-ids-json",
            args.legifrance_article_ids_json,
            "--sync-object-storage",
            "--delete-local-archive",
        ]
        if args.target_env == "prod":
            cmd.append("--delete-remote")
        steps.append(
            _data_container(
                "bulk-dump",
                img("legifrance-bulk-dump"),
                cmd,
                cpu_req="1000m",
                mem_req="2Gi",
                cpu_lim="2000m",
                mem_lim="4Gi",
            )
        )

    elif args.source == "r2":
        deadline = 14400
        cmd = [
            "data-ingestion",
            "legifrance",
            "r2-summaries",
            "--mode",
            args.mode,
            "--target-env",
            args.target_env,
            "--cache-source-env",
            args.r2_cache_source_env,
            "--sync-object-storage",
            "--cache-dir",
            "/tmp/r2_summaries",
            "--out",
            "/tmp/r2-inspection.jsonl",
            "--dsn-env",
            "SCW_POSTGRES_DSN",
        ]
        if args.r2_reviewed_cache:
            cmd.append("--reviewed-cache")
        if args.r2_allow_cache_misses:
            cmd.append("--allow-cache-misses")
        if args.r2_limit > 0:
            cmd.extend(["--limit", str(args.r2_limit)])
        steps.append(
            _data_container(
                "r2-summaries",
                img("embeddings-job"),
                cmd,
                cpu_req="1000m",
                mem_req="2Gi",
                cpu_lim="2000m",
                mem_lim="4Gi",
            )
        )

    elif args.source in PDF_MINISTRIES:
        medallion_cmd = [
            "data-ingestion",
            args.source,
            "medallion",
            "--target-env",
            args.target_env,
        ]
        if args.mode == "plan":
            # Dry-run with --ingest inspects live DB checksums for delta reconciliation
            # without OCR, Grist writeback, DB writes, or S3 uploads.
            medallion_cmd.extend(["--ingest", "--dry-run"])
        else:
            medallion_cmd.append("--sync-object-storage")
            if run_ingestion:
                medallion_cmd.append("--ingest")
        steps.append(
            _data_container(
                "medallion-ingest",
                img("pdf-sources-pipeline"),
                medallion_cmd,
                cpu_req="1000m",
                mem_req="2Gi",
                cpu_lim="2000m",
                mem_lim="4Gi",
            )
        )
        if run_embeddings:
            emb_cmd = ["data-ingestion", "embeddings", args.source, "--dsn-env", "SCW_POSTGRES_DSN"]
            if args.embedding_only_column:
                emb_cmd.extend(["--only-column", args.embedding_only_column])
            steps.append(
                _data_container(
                    "embeddings",
                    img("embeddings-job"),
                    emb_cmd,
                    cpu_req="1000m",
                    mem_req="4Gi",
                    cpu_lim="2000m",
                    mem_lim="8Gi",
                )
            )
        if run_gates:
            steps.append(
                _data_container(
                    "embedding-coverage-gate",
                    img("embeddings-job"),
                    [
                        "data-ingestion",
                        "embeddings",
                        args.source,
                        "--dsn-env",
                        "RAG_HEALTH_POSTGRES_DSN",
                        "--check-only",
                        "--coverage-min-pct",
                        "100",
                        "--allow-empty-corpus",
                        args.source,
                    ],
                    cpu_req="250m",
                    mem_req="512Mi",
                    cpu_lim="1000m",
                    mem_lim="1Gi",
                    secret_name="rag-health-runtime",
                    mount_data=False,
                )
            )

    elif args.source == "quality-gates":
        use_ingestion_pool = False
        deadline = 1800
        steps.append(
            _data_container(
                "quality-gates",
                img("embeddings-job"),
                [
                    "data-ingestion",
                    "quality",
                    "gates",
                    "--target-env",
                    args.target_env,
                    "--source",
                    "service_public",
                    "--source",
                    "legifrance",
                    "--blocking",
                    "--dsn-env",
                    "RAG_HEALTH_POSTGRES_DSN",
                ],
                cpu_req="250m",
                mem_req="512Mi",
                cpu_lim="1000m",
                mem_lim="1Gi",
                secret_name="rag-health-runtime",
                mount_data=False,
            )
        )

    elif args.source == "feedback-grist-sync":
        use_ingestion_pool = False
        service_account = "feedback-grist-sync"
        deadline = 900
        grist_defaults = load_feedback_grist_defaults(args.manifests_dir) if args.manifests_dir.is_dir() else {}
        grist_doc_id = (args.grist_doc_id or grist_defaults.get("GRIST_FEEDBACK_DOC_ID") or "").strip()
        grist_since = (args.grist_since or grist_defaults.get("GRIST_FEEDBACK_SINCE") or "").strip()
        if not grist_doc_id or grist_doc_id == "REPLACE_WITH_GRIST_DOC_ID":
            raise ValueError(
                "GRIST_FEEDBACK_DOC_ID is missing or still a placeholder; "
                "pass --grist-doc-id or update deploy/ingestion/feedback-grist-sync-cronjob.yaml."
            )
        if not grist_since:
            raise ValueError("GRIST_FEEDBACK_SINCE is required; pass --grist-since or configure it in the CronJob.")
        cmd = ["python", "-m", "assistant_rh_rag_pipeline.feedback_grist_sync"]
        if args.grist_dry_run or args.mode == "plan":
            cmd.append("--dry-run")
        if args.grist_questions_window_hours is not None:
            cmd.extend(["--questions-window-hours", str(args.grist_questions_window_hours)])
        steps.append(
            {
                "name": "sync",
                "image": img("feedback-grist-sync"),
                "command": cmd,
                "env": [
                    {"name": "APP_SCALEWAY_ENV", "value": "production" if args.target_env == "prod" else "staging"},
                    {"name": "APP_DB_TARGET", "value": "scaleway"},
                    {"name": "PGSSLMODE", "value": "verify-ca"},
                    {"name": "PGSSLROOTCERT", "value": "/etc/scaleway-ca/postgres.pem"},
                    {
                        "name": "GRIST_API_BASE_URL",
                        "value": grist_defaults.get("GRIST_API_BASE_URL", "https://grist.numerique.gouv.fr"),
                    },
                    {"name": "GRIST_FEEDBACK_DOC_ID", "value": grist_doc_id},
                    {"name": "GRIST_FEEDBACK_TABLE_ID", "value": "Feedbacks"},
                    {"name": "GRIST_QUESTIONS_TABLE_ID", "value": "Questions"},
                    {"name": "GRIST_FEEDBACK_SINCE", "value": grist_since},
                ],
                "envFrom": [{"secretRef": {"name": "feedback-grist-runtime"}}],
                "securityContext": _security_context_container(),
                "resources": {
                    "requests": {"cpu": "50m", "memory": "192Mi"},
                    "limits": {"cpu": "500m", "memory": "512Mi"},
                },
                "volumeMounts": [
                    {"name": "database-ca", "mountPath": "/etc/scaleway-ca", "readOnly": True},
                    {"name": "scratch-tmp", "mountPath": "/tmp"},
                ],
            }
        )

    else:
        raise ValueError(f"Unsupported source: {args.source}")

    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S")
    job_name = args.job_name or f"manual-{args.source}-{args.mode}-{stamp}"
    if not K8S_NAME_RE.fullmatch(job_name):
        raise ValueError(f"Invalid Kubernetes job name: {job_name!r}")

    volumes: list[dict[str, Any]] = [
        {"name": "database-ca", "secret": {"secretName": "scaleway-database-ca"}},
        {"name": "scratch-tmp", "emptyDir": {"sizeLimit": "4Gi"}},
    ]
    if any(any(m["name"] == "scratch-data" for m in c.get("volumeMounts", [])) for c in steps):
        volumes.insert(1, {"name": "scratch-data", "emptyDir": {"sizeLimit": scratch_size}})

    pod_spec: dict[str, Any] = {
        "serviceAccountName": service_account,
        "automountServiceAccountToken": False,
        "restartPolicy": "Never",
        "imagePullSecrets": [{"name": "scw-registry"}],
        "securityContext": _security_context_pod(),
        "volumes": volumes,
    }
    if use_ingestion_pool:
        pod_spec["nodeSelector"] = {"k8s.scaleway.com/workload": "ingestion"}
        pod_spec["tolerations"] = [
            {"key": "k8s.scaleway.com/workload", "operator": "Equal", "value": "ingestion", "effect": "NoSchedule"}
        ]
    if len(steps) > 1:
        pod_spec["initContainers"] = steps[:-1]
    pod_spec["containers"] = [steps[-1]]

    pipeline_label = f"pdf-{args.source}" if args.source in PDF_MINISTRIES else args.source

    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name,
            "namespace": args.namespace,
            "labels": {
                "app": f"manual-{args.source}",
                "app.kubernetes.io/part-of": "assistant-rh",
                "assistant-rh/pipeline": pipeline_label,
                "assistant-rh/trigger": "manual-cli",
            },
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": deadline,
            "ttlSecondsAfterFinished": 604800,
            "template": {
                "metadata": {
                    "labels": {
                        "app": f"manual-{args.source}",
                        "app.kubernetes.io/part-of": "assistant-rh",
                        "assistant-rh/pipeline": pipeline_label,
                        "assistant-rh/trigger": "manual-cli",
                    }
                },
                "spec": pod_spec,
            },
        },
    }


def pin_digests_in_manifests(manifests_dir: Path, digests: dict[str, str], *, registry: str = DEFAULT_REGISTRY) -> list[Path]:
    """Update pinned @sha256:... image references across deploy/ingestion/*.yaml."""
    validated: dict[str, str] = {}
    for name, digest in digests.items():
        clean = str(digest).strip()
        if name not in IMAGE_NAMES:
            raise ValueError(f"Unknown image name in digests file: {name!r}")
        if not DIGEST_RE.fullmatch(clean):
            raise ValueError(f"Invalid digest for {name}: {clean!r}")
        if clean == PLACEHOLDER_DIGEST:
            raise ValueError(f"Refusing placeholder digest for {name}")
        validated[name] = clean

    changed: list[Path] = []
    digests_path = manifests_dir / "image-digests.json"
    existing_json: dict[str, str] = {}
    if digests_path.is_file():
        loaded_json = json.loads(digests_path.read_text(encoding="utf-8"))
        if isinstance(loaded_json, dict):
            existing_json = {str(k): str(v) for k, v in loaded_json.items()}
    merged_json = {**existing_json, **validated}
    rendered_json = json.dumps(merged_json, indent=2, sort_keys=True) + "\n"
    if not digests_path.is_file() or digests_path.read_text(encoding="utf-8") != rendered_json:
        digests_path.write_text(rendered_json, encoding="utf-8")
        changed.append(digests_path)

    clean_registry = registry.rstrip("/")
    for path in sorted(manifests_dir.glob("*.yaml")):
        original = path.read_text(encoding="utf-8")
        updated = original
        for name, digest in validated.items():
            pattern = re.compile(
                rf"(\bimage:\s*)[^\s/]+(?:/[^\s/:@]+)*/{re.escape(name)}(?:@sha256:[0-9a-f]{{64}}|:[A-Za-z0-9._-]+)"
            )
            updated = pattern.sub(rf"\g<1>{clean_registry}/{name}@{digest}", updated)
        if updated != original:
            path.write_text(updated, encoding="utf-8")
            changed.append(path)
    return changed


def _kubectl_base(kubeconfig: Path | None) -> list[str]:
    cmd = ["kubectl"]
    if kubeconfig:
        cmd.extend(["--kubeconfig", str(kubeconfig)])
    return cmd


def _run_kubectl(cmd: list[str], *, stdin_text: str | None = None) -> str:
    result = subprocess.run(cmd, input=stdin_text, text=True, capture_output=True, check=False)
    if result.returncode != 0:
        if result.stdout.strip():
            print(result.stdout.strip(), file=sys.stderr)
        if result.stderr.strip():
            print(result.stderr.strip(), file=sys.stderr)
        raise RuntimeError(f"kubectl command failed ({result.returncode}): {' '.join(cmd)}")
    return result.stdout


def _wait_for_job(
    kube: list[str],
    namespace: str,
    job_name: str,
    timeout_seconds: int,
    *,
    poll_interval: float = 5.0,
    max_consecutive_errors: int = 6,
) -> tuple[int, str]:
    """Wait until Job reaches Complete or Failed (tolerating transient kubectl blips)."""
    deadline = time.monotonic() + max(1, int(timeout_seconds))
    consecutive_errors = 0
    while True:
        probe = subprocess.run(
            kube + ["-n", namespace, "get", f"job/{job_name}", "-o", "json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if probe.returncode != 0:
            err = probe.stderr.strip() or f"kubectl get job/{job_name} failed ({probe.returncode})"
            if "notfound" in err.lower() or "not found" in err.lower():
                return probe.returncode, err
            consecutive_errors += 1
            if consecutive_errors >= max_consecutive_errors or time.monotonic() >= deadline:
                return probe.returncode, err
            time.sleep(poll_interval)
            continue
        try:
            payload = json.loads(probe.stdout)
        except json.JSONDecodeError as exc:
            consecutive_errors += 1
            if consecutive_errors >= max_consecutive_errors or time.monotonic() >= deadline:
                return 1, f"Invalid JSON from kubectl get job/{job_name}: {exc}"
            time.sleep(poll_interval)
            continue
        consecutive_errors = 0
        status = payload.get("status") or {}
        for cond in status.get("conditions") or []:
            if not isinstance(cond, dict) or cond.get("status") != "True":
                continue
            if cond.get("type") == "Complete":
                return 0, ""
            if cond.get("type") == "Failed":
                reason = cond.get("reason") or "Failed"
                message = cond.get("message") or ""
                return 1, f"Job {namespace}/{job_name} failed ({reason}): {message}".strip()
        if time.monotonic() >= deadline:
            return 124, f"Timed out waiting {timeout_seconds}s for job/{job_name}"
        time.sleep(poll_interval)


def cmd_run(args: argparse.Namespace) -> int:
    digests = json.loads(args.digests_file.read_text(encoding="utf-8")) if args.digests_file else None
    manifest_images = (
        load_manifest_images(args.manifests_dir, registry=args.registry) if args.manifests_dir.is_dir() else {}
    )
    job = build_job_manifest(args, digests=digests, manifest_images=manifest_images)
    rendered = yaml.safe_dump(job, sort_keys=False)

    if args.dry_run:
        print(rendered)
        return 0

    kube = _kubectl_base(args.kubeconfig)
    _run_kubectl(kube + ["apply", "-f", "-"], stdin_text=rendered)
    job_name = job["metadata"]["name"]
    ns = job["metadata"]["namespace"]
    print(f"Created Job {ns}/{job_name}")

    if not args.wait:
        print(f"Follow logs with: kubectl -n {ns} logs -f job/{job_name} --all-containers=true --prefix=true")
        return 0

    exit_code, wait_error = _wait_for_job(kube, ns, job_name, int(job["spec"]["activeDeadlineSeconds"]))
    logs = subprocess.run(
        kube + ["-n", ns, "logs", f"job/{job_name}", "--all-containers=true", "--prefix=true"],
        capture_output=True,
        text=True,
        check=False,
    )
    if logs.stdout:
        print(logs.stdout)
    if logs.returncode != 0 and logs.stderr:
        print(logs.stderr.strip(), file=sys.stderr)
    if wait_error:
        print(wait_error, file=sys.stderr)
    return exit_code


def cmd_pin_digests(args: argparse.Namespace) -> int:
    digests = json.loads(args.digests_file.read_text(encoding="utf-8"))
    if not isinstance(digests, dict):
        raise ValueError("Digests file must contain a JSON object {image_name: sha256:...}.")
    changed = pin_digests_in_manifests(args.manifests_dir, digests, registry=args.registry)
    for path in changed:
        print(f"Updated {path}")
    if not changed:
        print("No manifest changed.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    run_p = sub.add_parser("run", help="Render or submit a one-off Kubernetes Job in assistant-rh-ingestion.")
    run_p.add_argument(
        "--source",
        choices=(
            "service-public",
            "legifrance",
            "legifrance-bulk-dump",
            "r2",
            "mi",
            "masa",
            "matte",
            "mso",
            "quality-gates",
            "feedback-grist-sync",
        ),
        required=True,
    )
    run_p.add_argument("--target-env", choices=("staging", "prod"), default="prod")
    run_p.add_argument("--mode", choices=("plan", "generate", "apply"), default="plan")
    run_p.add_argument("--delta", action=argparse.BooleanOptionalAction, default=True)
    run_p.add_argument("--run-ingestion", action=argparse.BooleanOptionalAction, default=True)
    run_p.add_argument("--run-embeddings", action=argparse.BooleanOptionalAction, default=True)
    run_p.add_argument("--run-gates", action=argparse.BooleanOptionalAction, default=True)
    run_p.add_argument("--wipe-existing-chunks", action="store_true")
    run_p.add_argument("--embedding-only-column", default="")
    run_p.add_argument("--service-public-fiche-config", default="config/service_public_fiches.json")
    run_p.add_argument("--legifrance-article-ids-json", default="config/legifrance_article_cids.json")
    run_p.add_argument("--r2-reviewed-cache", action="store_true")
    run_p.add_argument("--r2-cache-source-env", choices=("staging", "prod"), default="staging")
    run_p.add_argument("--r2-limit", type=int, default=0)
    run_p.add_argument("--r2-allow-cache-misses", action="store_true")
    run_p.add_argument("--grist-dry-run", action="store_true")
    run_p.add_argument("--grist-doc-id", default="")
    run_p.add_argument("--grist-since", default="")
    run_p.add_argument("--grist-questions-window-hours", type=int, default=None)
    run_p.add_argument("--confirm-prod", action="store_true", help="Explicit confirmation required for mutating prod runs.")
    run_p.add_argument("--registry", default=DEFAULT_REGISTRY)
    run_p.add_argument("--digests-file", type=Path, default=None)
    run_p.add_argument("--manifests-dir", type=Path, default=DEFAULT_MANIFESTS_DIR)
    run_p.add_argument("--image-tag", default="")
    run_p.add_argument("--namespace", default=DEFAULT_NAMESPACE)
    run_p.add_argument("--kubeconfig", type=Path, default=None)
    run_p.add_argument("--job-name", default="")
    run_p.add_argument("--wait", action="store_true")
    run_p.add_argument("--dry-run", action="store_true")
    run_p.set_defaults(func=cmd_run)

    pin_p = sub.add_parser("pin-digests", help="Pin image @sha256:... digests across deploy/ingestion/*.yaml.")
    pin_p.add_argument("--digests-file", type=Path, required=True)
    pin_p.add_argument("--manifests-dir", type=Path, default=DEFAULT_MANIFESTS_DIR)
    pin_p.add_argument("--registry", default=DEFAULT_REGISTRY)
    pin_p.set_defaults(func=cmd_pin_digests)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
