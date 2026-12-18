"""Technical proof for a confirmed Assistant RH production promotion."""

import hashlib
import re

from staging_recipe import DIGEST, SHA, TAG, serialized

OPERATOR_KIND = "assistant-rh.production.operator-runtime.v1"
RUNTIME_ASSET = "production-runtime.json"
RUNTIME_KIND = "assistant-rh.production.runtime.v1"


def runtime_scope(manifest):
    verification = manifest.get("runtime_verification") or {}
    version = TAG.fullmatch(manifest.get("tag", ""))
    approved_digest = verification.get("api_digest", "")
    if (
        manifest.get("target") != "production"
        or not version
        or version[2] is not None
        or manifest.get("delivery_key") != "release"
        or verification.get("kind") != RUNTIME_KIND
        or not re.fullmatch(r"[a-f0-9]{32}", verification.get("marker", ""))
        or type(verification.get("run_id")) is not int
        or verification["run_id"] < 1
        or type(manifest.get("deployment_id")) is not int
        or manifest["deployment_id"] < 1
        or not SHA.fullmatch(manifest.get("source_sha", ""))
        or not SHA.fullmatch(manifest.get("definition_sha", ""))
        or not DIGEST.fullmatch(manifest.get("chart_digest", ""))
        or not DIGEST.fullmatch(approved_digest)
        or manifest["api"]["digest"] != approved_digest
        or manifest["candidate_manifest"]["api"]["digest"] != approved_digest
        or manifest["api"]["repository"] != manifest["registry"] + "/assistant-rh-api"
    ):
        raise RuntimeError("Invalid production runtime-verification manifest")
    return {
        "tag": manifest["tag"],
        "target": "production",
        "source_sha": manifest["source_sha"],
        "definition_sha": manifest["definition_sha"],
        "deployment_id": manifest["deployment_id"],
        "marker": verification["marker"],
        "run_id": verification["run_id"],
        "manifest_sha256": hashlib.sha256(serialized(manifest)).hexdigest(),
    }


def serving_pods(deployment, endpoint_slices, pods, expected_image):
    spec = deployment["spec"]
    expected_containers = [
        item["name"] for item in spec["template"]["spec"]["containers"] if item["image"] == expected_image
    ]
    desired = spec.get("replicas", 1)
    if len(expected_containers) != 1 or desired < 1:
        raise RuntimeError("The production workload is not pinned to the exact image")
    container_name, = expected_containers
    selector = spec["selector"]["matchLabels"]
    by_uid = {p["metadata"]["uid"]: p for p in pods}
    observed = {}
    for endpoints in endpoint_slices:
        if endpoints["metadata"].get("labels", {}).get("kubernetes.io/service-name") != "assistant-rh-api":
            raise RuntimeError("EndpointSlice does not belong to the production API Service")
        for endpoint in endpoints["endpoints"]:
            conditions = endpoint.get("conditions", {})
            if conditions.get("terminating") is True or conditions.get("ready") is False:
                if conditions.get("serving") is not False:
                    raise RuntimeError("An unready or terminating production endpoint may still serve traffic")
                continue
            ref = endpoint.get("targetRef", {})
            pod = by_uid.get(ref.get("uid"), {})
            metadata = pod.get("metadata", {})
            status = pod.get("status", {})
            containers = [item for item in status.get("containerStatuses", []) if item["name"] == container_name]
            if (
                conditions.get("ready") is not True
                or conditions.get("serving") is not True
                or ref.get("kind") != "Pod"
                or ref.get("namespace") != "assistant-rh-api"
                or ref.get("name") != metadata.get("name")
                or metadata.get("deletionTimestamp")
                or not selector
                or any(metadata.get("labels", {}).get(key) != value for key, value in selector.items())
                or status.get("phase") != "Running"
                or not any(c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", []))
                or len(containers) != 1
                or containers[0].get("ready") is not True
                or containers[0].get("imageID", "").removeprefix("docker-pullable://") != expected_image
            ):
                raise RuntimeError("A serving production endpoint is not a ready pod on the exact image")
            observed[ref["uid"]] = {"name": ref["name"], "image": expected_image}
    if len(observed) != desired:
        raise RuntimeError("Production Service has not converged on all expected replicas")
    return sorted(observed.values(), key=lambda item: item["name"])


def operator_scope(manifest):
    """Unmarked stable tag or redelivery. Never synthesize a Hermes approval marker."""
    tag = TAG.fullmatch(manifest.get("tag", ""))
    key = manifest.get("delivery_key", "")
    candidate = manifest.get("candidate_manifest") or {}
    digest = manifest["api"]["digest"]
    if (
        "runtime_verification" in manifest
        or "prepared_candidate" in manifest
        or manifest.get("operator_runtime", OPERATOR_KIND) != OPERATOR_KIND
        or not tag or tag[2] is not None
        or manifest["target"] != "production"
        or not re.fullmatch(r"release|[1-9][0-9]*", key)
        or type(manifest["deployment_id"]) is not int or manifest["deployment_id"] < 1
        or not SHA.fullmatch(manifest["source_sha"])
        or not SHA.fullmatch(manifest["definition_sha"])
        or not DIGEST.fullmatch(manifest["chart_digest"])
        or not DIGEST.fullmatch(digest)
        or manifest["api"]["repository"] != manifest["registry"] + "/assistant-rh-api"
        or candidate.get("tag") != manifest.get("candidate")
        or candidate.get("source_sha") != manifest["source_sha"]
        or candidate.get("api", {}).get("digest") != digest
        or candidate.get("delivery_key") != "release"
    ):
        raise RuntimeError("Invalid operator production manifest")
    if key == "release":
        rc = TAG.fullmatch(candidate["tag"])
        if not rc or not rc[2] or rc[1] != tag[1] or candidate["target"] != "staging":
            raise RuntimeError("Expected the matching staging RC")
    elif candidate["tag"] != manifest["tag"] or candidate["target"] != "production":
        raise RuntimeError("Expected the original stable delivery")
    return {
        "tag": manifest["tag"],
        "target": "production",
        "source_sha": manifest["source_sha"],
        "definition_sha": manifest["definition_sha"],
        "deployment_id": manifest["deployment_id"],
        "delivery_key": key,
        "manifest_sha256": hashlib.sha256(serialized(manifest)).hexdigest(),
    }


def validate_runtime_proof(proof, manifest):
    return _validate(proof, manifest, runtime_scope(manifest), RUNTIME_KIND)


def validate_operator_proof(proof, manifest):
    return _validate(proof, manifest, operator_scope(manifest), OPERATOR_KIND)


def _validate(proof, manifest, scope, kind):
    expected_image = manifest["api"]["repository"] + "@" + manifest["api"]["digest"]
    if not isinstance(proof, dict):
        raise RuntimeError("Invalid production runtime proof")
    observations = proof.get("observed") or {}
    pods = observations.get("serving_pods")
    if (
        set(proof) != {"schema", "kind", "scope", "observed", "validator", "checked_at"}
        or proof.get("schema") != 1
        or proof.get("kind") != kind
        or proof.get("scope") != scope
        or observations.get("flux_revision") != manifest["chart_version"] + "@" + manifest["chart_digest"]
        or observations.get("helm_app_version") != manifest["source_sha"]
        or observations.get("helm_tests_passed") is not True
        or type(observations.get("ready_replicas")) is not int
        or not isinstance(pods, list)
        or not pods
        or observations["ready_replicas"] != len(pods)
        or any(not isinstance(pod, dict) or not re.fullmatch(r"[a-z0-9.-]+", pod.get("name", ""))
               or pod.get("image") != expected_image for pod in pods)
        or len({pod["name"] for pod in pods}) != len(pods)
    ):
        raise RuntimeError("Production runtime proof does not identify this exact healthy deployment")
    return proof
