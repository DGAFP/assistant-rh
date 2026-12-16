import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def release(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "deploy/api"))
    import release

    return release


@pytest.fixture
def promotion(release):
    registry = "rg.fr-par.scw.cloud/assistant-rh-production"
    digest = "sha256:" + "d" * 64
    manifest = {
        "tag": "v0.15.4",
        "target": "production",
        "delivery_key": "release",
        "source_sha": "a" * 40,
        "definition_sha": "b" * 40,
        "chart_digest": "sha256:" + "c" * 64,
        "chart_version": "0.5.0",
        "registry": registry,
        "api": {"repository": registry + "/assistant-rh-api", "digest": digest},
        "candidate_manifest": {"api": {"digest": digest}},
        "deployment_id": 42,
        "runtime_verification": {"kind": release.RUNTIME_KIND, "marker": "e" * 32, "run_id": 100, "api_digest": digest},
    }
    image = manifest["api"]["repository"] + "@" + manifest["api"]["digest"]
    proof = {
        "schema": 1,
        "kind": release.RUNTIME_KIND,
        "scope": release.runtime_scope(manifest),
        "observed": {
            "flux_revision": manifest["chart_version"] + "@" + manifest["chart_digest"],
            "helm_app_version": manifest["source_sha"],
            "helm_tests_passed": True,
            "ready_replicas": 1,
            "serving_pods": [{"name": "api-pod", "image": image}],
        },
        "validator": "pcasad",
        "checked_at": "2026-12-16T19:47:17+00:00",
    }
    return manifest, proof, image


def test_technical_proof_closes_only_the_exact_promotion(monkeypatch, release, promotion):
    manifest, proof, _ = promotion
    done = []
    monkeypatch.setenv("RELEASE_VALIDATORS", "pcasad")
    monkeypatch.setattr(release, "asset", lambda record, name: {
        "uploader": {"login": "pcasad", "type": "User"},
    } if name == release.RUNTIME_ASSET else None)
    monkeypatch.setattr(release, "download", lambda record, name: json.dumps(proof))
    monkeypatch.setattr(release, "complete", done.append)
    release.wait_for_receipt({}, manifest)
    assert done == [manifest]
    with pytest.raises(RuntimeError, match="exact healthy deployment"):
        release.wait_for_receipt({}, {**manifest, "deployment_id": 43})
    assert done == [manifest]


@pytest.mark.parametrize("change", ["test_failed", "wrong_image", "zero_pods", "simulation"])
def test_unhealthy_or_simulated_observations_cannot_validate(release, promotion, change):
    manifest, proof, _ = promotion
    if change == "test_failed":
        proof["observed"]["helm_tests_passed"] = False
    elif change == "wrong_image":
        proof["observed"]["serving_pods"][0]["image"] = "wrong"
    elif change == "zero_pods":
        proof["observed"]["serving_pods"] = []
        proof["observed"]["ready_replicas"] = 0
    else:
        proof["mode"] = "simulation"
    with pytest.raises(RuntimeError, match="exact healthy deployment"):
        release.validate_runtime_proof(proof, manifest)


def test_technical_receipt_does_not_replace_staging_recipe(monkeypatch, release, promotion):
    manifest, _, _ = promotion
    staging = {**manifest, "target": "staging", "tag": "v0.15.4-rc.1"}
    with pytest.raises(RuntimeError, match="Invalid production"):
        release.delivery_validation({}, staging)
    staging.pop("runtime_verification")
    marker = object()
    monkeypatch.setattr(release, "receipt", lambda *args: marker)
    assert release.delivery_validation({}, staging) is marker


@pytest.mark.parametrize("asset", ["api", "candidate_manifest"])
def test_runtime_scope_rejects_digest_different_from_the_confirmed_digest(release, promotion, asset):
    manifest, _, _ = promotion
    image = manifest["api"] if asset == "api" else manifest["candidate_manifest"]["api"]
    image["digest"] = "sha256:" + "f" * 64
    with pytest.raises(RuntimeError, match="Invalid production"):
        release.runtime_scope(manifest)


def test_proof_tracks_pods_that_receive_traffic(release, promotion):
    _, _, image = promotion
    deployment = {"spec": {
        "replicas": 1,
        "selector": {"matchLabels": {"app": "assistant-rh-api"}},
        "template": {"spec": {"containers": [{"name": "api", "image": image}]}},
    }}
    pod = {
        "metadata": {"name": "api-pod", "uid": "pod-uid", "labels": {"app": "assistant-rh-api"}},
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "True"}],
            "containerStatuses": [{"name": "api", "ready": True, "imageID": image}],
        },
    }
    endpoint = {"targetRef": {"kind": "Pod", "namespace": "assistant-rh-api", "name": "api-pod", "uid": "pod-uid"},
                "conditions": {"ready": True, "serving": True}}
    slice_ = {"metadata": {"labels": {"kubernetes.io/service-name": "assistant-rh-api"}}, "endpoints": [endpoint]}
    assert release.serving_pods(deployment, [slice_], [pod], image) == [{"name": "api-pod", "image": image}]
    stale = deepcopy(pod)
    stale["metadata"].update(name="previous-pod", uid="stale-uid")
    stale["status"]["containerStatuses"][0]["imageID"] = "previous-image"
    slice_["endpoints"].append({**endpoint, "targetRef": {**endpoint["targetRef"], "name": "previous-pod", "uid": "stale-uid"}})
    with pytest.raises(RuntimeError, match="ready pod on the exact image"):
        release.serving_pods(deployment, [slice_], [pod, stale], image)


def test_record_requires_the_run_and_publishes_only_the_observed_proof(monkeypatch, release, promotion):
    manifest, proof, _ = promotion
    expected = manifest["runtime_verification"]
    uploads = []
    monkeypatch.setenv("RELEASE_VALIDATORS", "pcasad")
    monkeypatch.setattr(release, "release_for", lambda tag: {"tag_name": tag})
    monkeypatch.setattr(release, "read_manifest", lambda record: manifest)
    monkeypatch.setattr(release, "resolve_tag", lambda tag: manifest["source_sha"])
    monkeypatch.setattr(release, "asset", lambda *args: None)
    run = {
        "status": "in_progress", "event": "workflow_run", "head_branch": "main",
        "path": ".github/workflows/tagged-release.yml", "head_sha": manifest["definition_sha"],
        "repository": {"full_name": release.REPOSITORY}, "head_repository": {"full_name": release.REPOSITORY},
    }
    deployment = {"environment": "kapsule-production", "sha": manifest["source_sha"], "ref": manifest["tag"],
                  "payload": {"coordinator": "tagged-release-v1", "delivery_key": "release",
                              "production_promotion_run_id": expected["run_id"], "production_promotion_marker": expected["marker"]}}
    routes = {"/user": {"login": "pcasad"}, "deployments/42": deployment, "actions/runs/100": run}
    monkeypatch.setattr(release, "api", routes.__getitem__)
    monkeypatch.setattr(release, "observe_manifest", lambda *args, **kwargs: proof["observed"])
    monkeypatch.setattr(release, "upload", lambda record, name, data: uploads.append((name, json.loads(data))))
    args = SimpleNamespace(tag=manifest["tag"], marker=expected["marker"], run_id=100, deployment_id=42,
                           kubeconfig="test-readable-config", kubectl="kubectl")
    release.record_production_runtime(args)
    assert uploads[0][0] == release.RUNTIME_ASSET
    assert uploads[0][1]["scope"] == proof["scope"]
    run["status"] = "completed"
    with pytest.raises(RuntimeError, match="active trusted delivery"):
        release.record_production_runtime(args)
    assert len(uploads) == 1
