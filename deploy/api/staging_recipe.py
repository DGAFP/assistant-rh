"""Verification of the authenticated first-RC recipe shared with the Hermes relay."""

import hashlib
import json
import re
import tempfile
from pathlib import Path

REPOSITORY = "DGAFP/assistant-rh"
STAGING_REGISTRY = "rg.fr-par.scw.cloud/assistant-rh-staging"
TAG = re.compile(r"v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))(?:-rc\.([1-9][0-9]*))?")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
SHA = re.compile(r"[a-f0-9]{40}")
RECIPE_ASSET = "automated-staging-recipe.json"
RECIPE_BUNDLE = "automated-staging-recipe.sigstore.json"
RECIPE_KIND = "assistant-rh.staging.recipe.authenticated.v1"
DELIVERY_WORKFLOW = REPOSITORY + "/.github/workflows/tagged-release.yml"


def serialized(value):
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def check_staging_recipe(manifest, proof):
    prepared = manifest.get("prepared_candidate")
    tag = TAG.fullmatch(manifest["tag"])
    run_id = proof.get("workflow_run_id")
    checked = proof.get("checks", {})
    observed = proof.get("observed", {})
    if (
        manifest["target"] != "staging"
        or not tag
        or not tag[2]
        or manifest["delivery_key"] != "release"
        or manifest["registry"] != STAGING_REGISTRY
        or not prepared
        or manifest["definition_sha"] != manifest["source_sha"]
        or prepared["source_sha"] != manifest["source_sha"]
        or manifest["api"] != {"repository": prepared["image"], "digest": prepared["digest"]}
        or prepared["image"] != STAGING_REGISTRY + "/assistant-rh-api"
        or not SHA.fullmatch(manifest["source_sha"])
        or not DIGEST.fullmatch(prepared["digest"])
        or not DIGEST.fullmatch(manifest["chart_digest"])
        or proof.get("schema") != 1
        or proof.get("kind") != RECIPE_KIND
        or proof.get("mode") != "authenticated-staging"
        or type(run_id) is not int
        or run_id < 1
        or any(proof.get(key) != manifest[key] for key in ("tag", "target", "source_sha", "chart_digest"))
        or proof.get("api_digest") != prepared["digest"]
        or proof.get("manifest_sha256") != hashlib.sha256(serialized(manifest)).hexdigest()
        or not all(checked.get(key) is True for key in ("authentication", "sse", "isolation", "cleanup"))
        or observed.get("flux_revision") != manifest["chart_version"] + "@" + manifest["chart_digest"]
        or prepared["image"] + "@" + prepared["digest"] not in observed.get("observed_images", {}).get("api", [])
    ):
        raise RuntimeError("The workflow recipe does not validate this exact staging delivery")


def verify_staging_bundle(manifest, raw, bundle, command):
    proof = json.loads(raw)
    check_staging_recipe(manifest, proof)
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary, RECIPE_ASSET)
        path.write_bytes(raw)
        sigstore = Path(temporary, RECIPE_BUNDLE)
        sigstore.write_bytes(bundle)
        command(
            "gh", "attestation", "verify", str(path), "--bundle", str(sigstore), "--repo", REPOSITORY,
            "--signer-workflow", DELIVERY_WORKFLOW, "--source-ref", "refs/heads/main",
            "--source-digest", manifest["definition_sha"], "--deny-self-hosted-runners",
        )
    return proof
