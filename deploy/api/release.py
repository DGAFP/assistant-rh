#!/usr/bin/env python3
"""Trusted tag delivery coordinator and deployment proof validation."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from production_runtime import (
    OPERATOR_KIND,
    RUNTIME_ASSET,
    RUNTIME_KIND,
    operator_scope,
    runtime_scope,
    serving_pods,
    validate_operator_proof,
    validate_runtime_proof,
)
from staging_recipe import (
    DELIVERY_WORKFLOW,
    DIGEST,
    RECIPE_ASSET,
    RECIPE_BUNDLE,
    REPOSITORY,
    SHA,
    STAGING_REGISTRY,
    TAG,
    serialized,
    verify_staging_bundle,
)

PLAN_ASSET = "reservation.json"
MANIFEST_ASSET = "delivery.json"
RECEIPT_ASSET = "receipt.json"


class SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urllib.parse.urlsplit(newurl).scheme != "https":
            raise RuntimeError("Refusing an insecure GitHub redirect")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if urllib.parse.urlsplit(req.full_url).netloc != urllib.parse.urlsplit(newurl).netloc:
            redirected.remove_header("Authorization")
        return redirected


def api(path, data=None, method=None, binary=None, *, token=None):
    host = "https://uploads.github.com" if binary is not None else "https://api.github.com"
    url = host + (path if path.startswith("/user") else f"/repos/{REPOSITORY}/" + path)
    headers = {
        "Authorization": "Bearer " + (token if token is not None else os.environ["GH_TOKEN"]),
        "Accept": "application/vnd.github+json",
    }
    body = json.dumps(data).encode() if data is not None else binary
    if body is not None:
        headers["Content-Type"] = "application/octet-stream" if binary is not None else "application/json"
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.build_opener(SafeRedirect()).open(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise RuntimeError(f"GitHub request failed: HTTP {error.code} ({path})") from error


def command(*args, cwd=None, env=None):
    result = subprocess.run(args, cwd=cwd, env=env, text=True, capture_output=True, check=False)
    if result.returncode:
        raise RuntimeError(f"{args[0]} failed; publication was not confirmed")
    return result.stdout.strip()


def classify(tag):
    match = TAG.fullmatch(tag)
    if not match:
        raise RuntimeError("Expected vX.Y.Z-rc.N or vX.Y.Z")
    return match.group(1), "staging" if match.group(2) else "production"


def output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as stream:
        for key, value in values.items():
            stream.write(f"{key}={value}\n")


def delivery_assets(key="release"):
    if key != "release" and not re.fullmatch(r"[1-9][0-9]*", key):
        raise RuntimeError("Invalid redelivery identifier")
    prefix = "" if key == "release" else "redelivery-" + key + "-"
    return tuple(prefix + name for name in (PLAN_ASSET, MANIFEST_ASSET, RECEIPT_ASSET))


def resolve_tag(tag):
    ref = api("git/ref/tags/" + urllib.parse.quote(tag, safe=""))
    if not ref:
        raise RuntimeError("Deployment tag does not exist")
    obj = ref["object"]
    for _ in range(5):
        if obj["type"] == "commit" and SHA.fullmatch(obj["sha"]):
            return obj["sha"]
        if obj["type"] != "tag":
            break
        obj = api("git/tags/" + obj["sha"])["object"]
    raise RuntimeError("Tag does not resolve to a commit")


HERMES_FIRST_RC_TAG = "Assistant RH Hermes staging first RC v1"
HERMES_PRODUCTION_TAG = "Assistant RH Hermes production promotion v1"


def managed_staging_tag(tag):
    if classify(tag)[1] != "staging":
        return False
    ref = api("git/ref/tags/" + urllib.parse.quote(tag, safe=""))
    if not ref or ref["object"]["type"] != "tag":
        return False
    annotation = api("git/tags/" + ref["object"]["sha"])
    return annotation["message"].splitlines()[:1] == [HERMES_FIRST_RC_TAG]


def plan():
    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY or os.environ.get("GITHUB_REF") != "refs/heads/main":
        raise RuntimeError("Privileged delivery must run from the protected default branch")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    action = "publish"
    key = "release"
    if "workflow_run" in event:
        run = event["workflow_run"]
        if run["event"] != "push" or run["conclusion"] != "success" or run["head_repository"]["full_name"] != REPOSITORY:
            output(delivery="false")
            return
        tag = run["head_branch"] or ""
        if not TAG.fullmatch(tag):
            output(delivery="false")
            return
        if managed_staging_tag(tag):
            output(delivery="false")
            return
        expected_sha = run["head_sha"]
    else:
        inputs = event["inputs"]
        tag, action = inputs["release_tag"], inputs["action"]
        if action == "first_rc":
            from first_staging_rc import authorized_inputs
            source, digest, candidate_run = authorized_inputs(inputs)
            command("git", "merge-base", "--is-ancestor", source, "origin/main")
            output(delivery="true", tag=tag, source_sha=source, target="staging", action=action,
                   environment="kapsule-staging", delivery_key="release",
                   candidate_digest=digest, candidate_run_id=candidate_run)
            return
        if action not in {"resume", "redeploy"}:
            raise RuntimeError("Unsupported delivery operation")
        expected_sha = resolve_tag(tag)
        key = os.environ["GITHUB_RUN_ID"] if action == "redeploy" else inputs.get("delivery_id") or "release"
        delivery_assets(key)
    _, target = classify(tag)
    sha = resolve_tag(tag)
    if sha != expected_sha:
        raise RuntimeError("Tag changed since the triggering validation")
    command("git", "merge-base", "--is-ancestor", sha, "origin/main")
    if target == "production" and os.environ.get("PRODUCTION_ENABLED") != "true":
        raise RuntimeError("Production target is not enabled; no publication was attempted")
    output(
        delivery="true",
        tag=tag,
        source_sha=sha,
        target=target,
        action=action,
        environment="kapsule-" + target,
        delivery_key=key,
    )


def release_for(tag, create=False):
    result = api("releases/tags/" + urllib.parse.quote(tag, safe=""))
    if result is None and create:
        _, target = classify(tag)
        result = api(
            "releases",
            {
                "tag_name": tag,
                "name": tag,
                "prerelease": target == "staging",
                "generate_release_notes": False,
            },
        )
    if result is None:
        raise RuntimeError("No release record exists for this tag")
    return result


def asset(release, name):
    for page in range(1, 101):
        assets = api(f"releases/{release['id']}/assets?per_page=100&page={page}")
        found = next((a for a in assets if a["name"] == name), None)
        if found or len(assets) < 100:
            return found
    raise RuntimeError("Too many release assets to inspect")


def download(release, name):
    found = asset(release, name)
    if found is None:
        return None
    # Published release files contain no secrets and can be downloaded without credentials.
    with urllib.request.urlopen(found["browser_download_url"], timeout=60) as response:
        return response.read()


def upload(release, name, content):
    existing = download(release, name)
    if existing is not None:
        if existing != content:
            raise RuntimeError("Refusing to replace an existing release artifact: " + name)
        return
    api(f"releases/{release['id']}/assets?name=" + urllib.parse.quote(name, safe=""), binary=content)


def read_manifest(release, name=MANIFEST_ASSET):
    raw = download(release, name)
    if raw is None:
        raise RuntimeError("Release manifest is missing")
    result = json.loads(raw)
    if result.get("schema") != 1 or not SHA.fullmatch(result.get("source_sha", "")):
        raise RuntimeError("Invalid release manifest")
    if result["tag"] != release["tag_name"]:
        raise RuntimeError("Manifest belongs to another GitHub release")
    _, target = classify(result["tag"])
    if target != result["target"]:
        raise RuntimeError("Manifest environment differs from its tag")
    for name in ("api",):
        if not DIGEST.fullmatch(result[name]["digest"]):
            raise RuntimeError("Invalid image digest")
    return result


def receipt(release, manifest, name=RECEIPT_ASSET):
    if asset(release, name.replace("receipt.json", "revocation.json")):
        return None
    found = asset(release, name)
    validators = os.environ.get("RELEASE_VALIDATORS", "").split(",")
    if not found or found["uploader"]["login"] not in validators or found["uploader"]["type"] != "User":
        return None
    proof = json.loads(download(release, name))
    expected = hashlib.sha256(serialized(manifest)).hexdigest()
    if (
        proof.get("manifest_sha256") != expected
        or proof.get("validated") is not True
        or proof.get("source_sha") != manifest["source_sha"]
        or proof.get("target") != manifest["target"]
    ):
        raise RuntimeError("Recipe proof does not identify this exact delivery")
    return proof


def runtime_receipt(record, manifest):
    runtime_scope(manifest)
    return read_runtime_asset(record, manifest, RECEIPT_ASSET, validate_runtime_proof)


def read_runtime_asset(record, manifest, proof_name, validate):
    if asset(record, proof_name.replace(RECEIPT_ASSET, "revocation.json")):
        return None
    name = proof_name.replace(RECEIPT_ASSET, RUNTIME_ASSET)
    found = asset(record, name)
    validators = os.environ.get("RELEASE_VALIDATORS", "").split(",")
    if not found or found["uploader"]["login"] not in validators or found["uploader"]["type"] != "User":
        return None
    proof = json.loads(download(record, name))
    if proof.get("validator") != found["uploader"]["login"]:
        raise RuntimeError("The runtime proof validator is not its GitHub uploader")
    return validate(proof, manifest)


def delivery_validation(record, manifest, proof_name=RECEIPT_ASSET):
    if "runtime_verification" in manifest:
        return runtime_receipt(record, manifest) if proof_name == RECEIPT_ASSET else None
    if manifest.get("target") == "production":
        if proof_name != delivery_assets(manifest["delivery_key"])[2]:
            return None
        # Older, already validated releases remain eligible for rollback.
        technical = read_runtime_asset(record, manifest, proof_name, validate_operator_proof)
        if technical:
            # Both resume and the waiting workflow must check the origin at consumption.
            verify_origin(manifest)
            if asset(record, proof_name.replace(RECEIPT_ASSET, "revocation.json")):
                raise RuntimeError("The production proof was revoked during validation")
            # The operator alone authorizes and commits success. The workflow
            # cannot authorize a pending upload using its environment snapshot.
            return technical if operator_committed(manifest, technical["validator"]) else None
        if "operator_runtime" in manifest:
            return None
        return receipt(record, manifest, proof_name)
    if not manifest.get("prepared_candidate"):
        return receipt(record, manifest, proof_name)
    if proof_name != RECEIPT_ASSET or asset(record, "revocation.json"):
        return None
    raw = download(record, RECIPE_ASSET)
    bundle = download(record, RECIPE_BUNDLE)
    if raw is None or bundle is None:
        return None
    return verify_staging_bundle(manifest, raw, bundle, command)


def record_staging_recipe(args):
    record = release_for(args.tag)
    manifest = read_manifest(record)
    if (
        os.environ.get("GITHUB_WORKFLOW_REF") != DELIVERY_WORKFLOW + "@refs/heads/main"
        or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
        or os.environ.get("GITHUB_SHA") != manifest["definition_sha"]
        or resolve_tag(args.tag) != manifest["source_sha"]
        or asset(record, "revocation.json")
    ):
        raise RuntimeError("This workflow run cannot record the staging recipe")
    raw = Path(args.proof).read_bytes()
    candidate_bundle = Path(args.bundle).read_bytes()
    existing_bundle = download(record, RECIPE_BUNDLE)
    bundle = existing_bundle if existing_bundle is not None else candidate_bundle
    proof = verify_staging_bundle(manifest, raw, bundle, command)
    if proof["workflow_run_id"] != int(os.environ["GITHUB_RUN_ID"]):
        raise RuntimeError("The recipe was generated by another workflow run")
    upload(record, RECIPE_ASSET, raw)
    upload(record, RECIPE_BUNDLE, bundle)
    complete(manifest)
    sys.stdout.write("Signed authenticated staging recipe recorded.\n")


def find_candidate(tag, sha):
    version, _ = classify(tag)
    for page in range(1, 11):
        releases = api(f"releases?per_page=100&page={page}")
        for release in releases:
            match = TAG.fullmatch(release["tag_name"])
            if not match or match.group(1) != version or not match.group(2):
                continue
            raw = download(release, MANIFEST_ASSET)
            if raw is None:
                continue
            manifest = read_manifest(release)
            if manifest["source_sha"] == sha and delivery_validation(release, manifest):
                return manifest
        if len(releases) < 100:
            break
    raise RuntimeError("No validated RC of this version exists on the stable tag's exact commit")


def pinned_production_candidate(tag, sha):
    ref = api("git/ref/tags/" + urllib.parse.quote(tag, safe=""))
    obj = ref["object"]
    if obj["type"] != "tag":
        return None
    annotated = api("git/tags/" + obj["sha"])
    header, _, raw = annotated["message"].partition("\n")
    if header != HERMES_PRODUCTION_TAG:
        return None
    pin = json.loads(raw)
    version, _ = classify(tag)
    fields = {
        "api_digest",
        "candidate",
        "candidate_manifest_sha256",
        "definition_sha",
        "intent_digest",
        "marker",
        "source_sha",
        "tag",
        "workflow_blob",
    }
    if (
        set(pin) != fields
        or pin["tag"] != tag
        or pin["source_sha"] != sha
        or annotated["tag"] != tag
        or annotated["object"]["type"] != "commit"
        or annotated["object"]["sha"] != sha
        or not DIGEST.fullmatch(pin["api_digest"])
        or not DIGEST.fullmatch(pin["intent_digest"])
        or not re.fullmatch(r"[a-f0-9]{64}", pin["candidate_manifest_sha256"])
        or not re.fullmatch(r"[a-f0-9]{32}", pin["marker"])
        or classify(pin["candidate"]) != (version, "staging")
        or pin["definition_sha"] != os.environ["GITHUB_SHA"]
        or not SHA.fullmatch(pin["workflow_blob"])
    ):
        raise RuntimeError("Protected production tag does not match the authorized promotion")
    workflow = api(f"contents/.github/workflows/tagged-release.yml?ref={pin['definition_sha']}")
    if not workflow or workflow["sha"] != pin["workflow_blob"]:
        raise RuntimeError("The authorized production workflow definition changed")
    record = release_for(pin["candidate"])
    manifest = read_manifest(record)
    if (
        manifest["source_sha"] != sha
        or manifest["api"]["digest"] != pin["api_digest"]
        or hashlib.sha256(serialized(manifest)).hexdigest() != pin["candidate_manifest_sha256"]
        or not manifest.get("prepared_candidate")
        or not delivery_validation(record, manifest)
    ):
        raise RuntimeError("The pinned staging candidate or its signed recipe no longer matches")
    return manifest, pin


def next_chart_version(tags):
    versions = [tuple(map(int, t.split("."))) for t in tags if re.fullmatch(r"0\.[0-9]+\.[0-9]+", t)]
    return f"0.{max((v[1] for v in versions), default=0) + 1}.0"


def registry_missing(message):
    # ORAS 1.3 reports a missing manifest as "<reference>: not found", without 404.
    return bool(re.search(r": not found\s*$|\b(?:MANIFEST_UNKNOWN|NAME_UNKNOWN)\b|\b404(?:\s+|:\s*)Not Found\b", message, re.IGNORECASE))


def registry_tags(registry):
    result = subprocess.run(
        [
            "oras",
            "repo",
            "tags",
            "--registry-config",
            os.environ["TARGET_REGISTRY_CONFIG"],
            registry + "/assistant-rh-api",
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode and not registry_missing(result.stderr):
        raise RuntimeError("Could not enumerate existing chart versions")
    return result.stdout.splitlines()


def existing_digest(reference):
    result = subprocess.run(
        ["oras", "resolve", "--registry-config", os.environ["TARGET_REGISTRY_CONFIG"], reference],
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        if registry_missing(result.stderr):
            return None
        raise RuntimeError("Registry lookup failed; artifact existence is unknown")
    if not DIGEST.fullmatch(result.stdout.strip()):
        raise RuntimeError("Registry returned an invalid digest")
    return result.stdout.strip()


def active_deployment(target, tag, key="release", recovery=False):
    deployments = api("deployments?per_page=100&environment=kapsule-" + target)
    for deployment in deployments:
        payload = deployment.get("payload") or {}
        if payload.get("coordinator") != "tagged-release-v1":
            continue
        statuses = api(f"deployments/{deployment['id']}/statuses?per_page=1")
        if not statuses or statuses[0]["state"] in {"queued", "pending", "in_progress"}:
            if (payload.get("tag") != tag or payload.get("delivery_key", "release") != key) and not recovery:
                raise RuntimeError("Another delivery is still active; reconcile it before publishing")
            first_run = payload.get("staging_recipe_run_id")
            if first_run and str(first_run) != os.environ.get("GITHUB_RUN_ID"):
                run = api(f"actions/runs/{first_run}")
                if not run or run["status"] != "completed":
                    raise RuntimeError("The first staging RC is still running or could not be reconciled")
            return deployment
    return None


def publish(prepared=None):
    tag, sha = os.environ["RELEASE_TAG"], os.environ["SOURCE_SHA"]
    _, target = classify(tag)
    if resolve_tag(tag) != sha:
        raise RuntimeError("Deployment tag moved")
    registry = os.environ["RELEASE_REGISTRY"]
    if not re.fullmatch(r"rg\.fr-par\.scw\.cloud/[a-z0-9-]+", registry):
        raise RuntimeError("Invalid registry destination")
    if target == "production" and registry == STAGING_REGISTRY:
        raise RuntimeError("Production cannot publish into the staging registry")
    if target == "staging" and registry != STAGING_REGISTRY:
        raise RuntimeError("Unexpected staging registry")
    server = os.environ["RELEASE_CLUSTER_SERVER"]
    if not re.fullmatch(r"https://[a-z0-9.-]+:6443", server):
        raise RuntimeError("Invalid cluster API server")
    if command("git", "rev-parse", "HEAD", cwd="source") != sha:
        raise RuntimeError("Application checkout differs from the resolved tag")
    if prepared and (target != "staging" or prepared["source_sha"] != sha):
        raise RuntimeError("The prepared image is scoped to the exact staging source")
    if not prepared and not os.environ.get("RELEASE_VALIDATORS"):
        raise RuntimeError("Recipe validators must be configured before publishing")
    key = os.environ.get("DELIVERY_KEY", "release")
    plan_name, manifest_name, proof_name = delivery_assets(key)
    recovery = key != "release"
    if prepared and recovery:
        raise RuntimeError("The prepared image is scoped to the first RC")
    values = Path("source/deploy/api/" + target + ".yaml")
    if not values.is_file():
        raise RuntimeError("Reviewed environment values are missing: " + str(values))
    promotion = pinned_production_candidate(tag, sha) if target == "production" and not recovery else None
    pinned, pin = promotion if promotion else (None, None)
    record = release_for(tag, create=not recovery)
    reserved = download(record, plan_name)
    reservation = json.loads(reserved) if reserved is not None else None
    reserved_candidate = reservation.get("prepared_candidate") if reservation else None
    if prepared and reservation and reserved_candidate != prepared:
        raise RuntimeError("Delivery reservation belongs to a different route or candidate")
    if pinned and reservation and reservation.get("candidate_manifest") != pinned:
        raise RuntimeError("Production reservation differs from the authorized candidate")
    saved = download(record, manifest_name)
    if reserved_candidate and not prepared:
        if recovery or saved is None:
            raise RuntimeError("First staging RC has no published manifest to resume")
        manifest = read_manifest(record, manifest_name)
        if (
            manifest.get("prepared_candidate") != reserved_candidate
            or manifest["source_sha"] != sha
            or manifest["registry"] != registry
            or manifest["cluster_server"] != server
            or not delivery_validation(record, manifest, proof_name)
        ):
            raise RuntimeError("First staging RC has no valid signed recipe to resume")
        complete(manifest)
        sys.stdout.write("The signed staging recipe already validates this delivery.\n")
        return
    if prepared:
        candidate = {"tag": None, "api": {"repository": prepared["image"], "digest": prepared["digest"]}}
    elif pinned:
        candidate = pinned
    elif reservation and reservation.get("candidate_manifest"):
        original = reservation["candidate_manifest"]
        candidate_record = release_for(original["tag"])
        candidate = read_manifest(candidate_record)
        if candidate != original or not delivery_validation(candidate_record, candidate):
            raise RuntimeError("The reserved candidate changed or its validation was revoked")
    elif recovery:
        candidate = read_manifest(record)
        if not delivery_validation(record, candidate):
            raise RuntimeError("Only a previously validated delivery can be redeployed")
    else:
        candidate = find_candidate(tag, sha) if target == "production" else None
    if saved is not None:
        manifest = read_manifest(record, manifest_name)
        if manifest["source_sha"] != sha or manifest["registry"] != registry or manifest["cluster_server"] != server:
            raise RuntimeError("Existing release points at another source commit")
        if pinned and manifest.get("candidate_manifest") != pinned:
            raise RuntimeError("Existing release differs from the authorized candidate")
        if prepared:
            raise RuntimeError("The first staging RC already has a published manifest")
        if delivery_validation(record, manifest, proof_name):
            finish_verified_delivery(manifest)
            sys.stdout.write("This delivery has already been validated.\n")
            return
        wait_for_receipt(record, manifest, proof_name)
        return
    active = active_deployment(target, tag, key, recovery=recovery)
    if reservation is None:
        reservation = {
            "schema": 1,
            "tag": tag,
            "source_sha": sha,
            "target": target,
            "registry": registry,
            "cluster_server": server,
            "chart_version": next_chart_version(registry_tags(registry)),
            "candidate_manifest": candidate,
        }
        if prepared:
            reservation["prepared_candidate"] = prepared
        upload(record, plan_name, serialized(reservation))
    else:
        if any(
            reservation[k] != v
            for k, v in {
                "tag": tag,
                "source_sha": sha,
                "target": target,
                "registry": registry,
                "cluster_server": server,
            }.items()
        ):
            raise RuntimeError("Delivery reservation changed")
    own_deployment = active and active["payload"].get("tag") == tag and active["payload"].get("delivery_key", "release") == key
    if own_deployment and pin and active["payload"].get("production_promotion_marker") != pin["marker"]:
        raise RuntimeError("Existing production deployment belongs to another promotion")
    previous = (active["payload"].get("recovery_of") if own_deployment else active["id"]) if active and recovery else None
    if not own_deployment:
        deployment = api(
            "deployments",
            {
                "ref": tag,
                "auto_merge": False,
                "required_contexts": [],
                "environment": "kapsule-" + target,
                "production_environment": target == "production",
                "payload": {
                    "coordinator": "tagged-release-v1",
                    "tag": tag,
                    "delivery_key": key,
                    "recovery_of": previous,
                    **({"staging_recipe_run_id": int(os.environ["GITHUB_RUN_ID"])} if prepared else {}),
                    **(
                        {"production_promotion_marker": pin["marker"], "production_promotion_run_id": int(os.environ["GITHUB_RUN_ID"])} if pin else {}
                    ),
                },
            },
        )
        active = deployment
        api(f"deployments/{active['id']}/statuses", {"state": "in_progress", "auto_inactive": False})
    manifest = dict(
        reservation,
        deployment_id=active["id"],
        definition_sha=os.environ["GITHUB_SHA"],
        supersedes_deployment_id=previous,
        delivery_key=key,
    )
    if pin:
        manifest["runtime_verification"] = {
            "kind": RUNTIME_KIND,
            "marker": pin["marker"],
            "run_id": int(os.environ["GITHUB_RUN_ID"]),
            "api_digest": pin["api_digest"],
        }
    elif target == "production":
        manifest["operator_runtime"] = OPERATOR_KIND
    manifest["chart_source_tree"] = command("git", "rev-parse", "HEAD:deploy/api", cwd="source")
    manifest["values_sha256"] = hashlib.sha256(values.read_bytes()).hexdigest()
    for name in ("api",):
        image = registry + "/assistant-rh-api"
        image_tag = "release-" + tag
        if candidate:
            source = candidate[name]
            expected_registry = registry if recovery else STAGING_REGISTRY
            if source["repository"] != expected_registry + "/assistant-rh-api":
                raise RuntimeError("Unexpected candidate image repository")
            source_config = os.environ["TARGET_REGISTRY_CONFIG" if recovery or prepared else "SOURCE_REGISTRY_CONFIG"]
            command(
                "oras",
                "cp",
                "--from-registry-config",
                source_config,
                "--to-registry-config",
                os.environ["TARGET_REGISTRY_CONFIG"],
                source["repository"] + "@" + source["digest"],
                image + ":" + image_tag,
            )
            digest = command(
                "oras",
                "resolve",
                "--registry-config",
                os.environ["TARGET_REGISTRY_CONFIG"],
                image + ":" + image_tag,
            )
            if digest != source["digest"]:
                raise RuntimeError("Image promotion changed its digest")
        else:
            existing = subprocess.run(
                [
                    "oras",
                    "resolve",
                    "--registry-config",
                    os.environ["TARGET_REGISTRY_CONFIG"],
                    image + ":" + image_tag,
                ],
                text=True,
                capture_output=True,
                check=False,
            )
            if existing.returncode and not registry_missing(existing.stderr):
                raise RuntimeError("Cannot establish whether a release image already exists")
            if existing.returncode:
                dockerfile = "docker/api/Dockerfile"
                command(
                    "docker",
                    "buildx",
                    "build",
                    "--platform",
                    "linux/amd64",
                    "--label",
                    "org.opencontainers.image.revision=" + sha,
                    "-f",
                    dockerfile,
                    "--load",
                    "-t",
                    image + ":" + image_tag,
                    ".",
                    cwd="source",
                )
            else:
                command("docker", "pull", image + "@" + existing.stdout.strip())
            reference = image + ":" + image_tag if existing.returncode else image + "@" + existing.stdout.strip()
            label = command(
                "docker",
                "image",
                "inspect",
                reference,
                "--format",
                '{{ index .Config.Labels "org.opencontainers.image.revision" }}',
            )
            if label != sha:
                raise RuntimeError("Existing release image was built from another source commit")
            command(
                "trivy",
                "image",
                "--scanners",
                "vuln,secret",
                "--severity",
                "HIGH,CRITICAL",
                "--exit-code",
                "1",
                reference,
            )
            if existing.returncode:
                command("docker", "push", reference)
            digest = command(
                "oras",
                "resolve",
                "--registry-config",
                os.environ["TARGET_REGISTRY_CONFIG"],
                image + ":" + image_tag,
            )
        if not DIGEST.fullmatch(digest):
            raise RuntimeError("Invalid published image digest")
        if candidate:
            image_source = ("--image-src", "remote") if prepared else ()
            command(
                "trivy",
                "image",
                *image_source,
                "--scanners",
                "vuln,secret",
                "--severity",
                "HIGH,CRITICAL",
                "--exit-code",
                "1",
                image + "@" + digest,
            )
        manifest[name] = {"repository": image, "digest": digest}
    manifest["candidate"] = candidate["tag"] if candidate else None
    with tempfile.TemporaryDirectory() as temporary:
        package = "assistant-rh-api-" + manifest["chart_version"] + ".tgz"
        archive = download(record, package)
        if archive is None:
            env = os.environ.copy()
            env.update(
                SOURCE_ROOT="source",
                RELEASE_ENVIRONMENT=target,
                CHART_VERSION=manifest["chart_version"],
                BUNDLE_OUTPUT_DIR=temporary,
                IMAGE_DIGEST=manifest["api"]["digest"],
            )
            subprocess.run([sys.executable, "deploy/api/package-staging.py"], env=env, check=True)
            archive = (Path(temporary) / package).read_bytes()
            upload(record, package, archive)
        path = Path(temporary) / package
        path.write_bytes(archive)
        reference = registry + "/assistant-rh-api:" + manifest["chart_version"]
        previous_digest = existing_digest(reference)
        if previous_digest:
            stored = json.loads(
                command(
                    "oras",
                    "manifest",
                    "fetch",
                    "--registry-config",
                    os.environ["TARGET_REGISTRY_CONFIG"],
                    reference,
                )
            )
            expected_layer = "sha256:" + hashlib.sha256(archive).hexdigest()
            if not any(layer["digest"] == expected_layer for layer in stored["layers"]):
                raise RuntimeError("Refusing to replace an existing chart with different content")
        else:
            command(
                "helm",
                "push",
                "--registry-config",
                os.environ["TARGET_REGISTRY_CONFIG"],
                str(path),
                "oci://" + registry,
            )
    manifest["chart_digest"] = command(
        "oras",
        "resolve",
        "--registry-config",
        os.environ["TARGET_REGISTRY_CONFIG"],
        registry + "/assistant-rh-api:" + manifest["chart_version"],
    )
    if not DIGEST.fullmatch(manifest["chart_digest"]):
        raise RuntimeError("Invalid chart digest")
    upload(record, manifest_name, serialized(manifest))
    wait_for = "Flux, Helm and serving image evidence" if manifest["target"] == "production" else "Flux state and recipe proof"
    sys.stdout.write(f"Published {tag}; deployment {active['id']} awaits {wait_for}.\n")
    if prepared:
        return manifest
    wait_for_receipt(record, manifest, proof_name)


def wait_for_receipt(record, manifest, proof_name=RECEIPT_ASSET):
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        if delivery_validation(record, manifest, proof_name):
            finish_verified_delivery(manifest)
            message = (
                "Production Flux, Helm and serving image verified."
                if manifest["target"] == "production" else "Observed deployment and authenticated recipe validated."
            )
            sys.stdout.write(message + "\n")
            return
        time.sleep(20)
    if manifest["target"] == "production":
        raise RuntimeError("Production runtime proof missing; delivery remains active until reconciliation")
    raise RuntimeError("Recipe proof missing; delivery remains active until operator reconciliation")


def finish_verified_delivery(manifest):
    # Both the waiting workflow and resume are observers for operator production.
    if manifest.get("target") == "production" and "runtime_verification" not in manifest:
        return
    complete(manifest)


def complete(manifest):
    api(
        f"deployments/{manifest['deployment_id']}/statuses",
        {"state": "success", "auto_inactive": False},
    )
    retire_predecessors(manifest)


def retire_predecessors(manifest):
    previous = manifest.get("supersedes_deployment_id")
    seen = {manifest["deployment_id"]}
    while previous:
        if previous in seen:
            raise RuntimeError("Cyclic deployment recovery chain")
        seen.add(previous)
        deployment = api(f"deployments/{previous}")
        payload = deployment.get("payload") or {}
        if payload.get("coordinator") != "tagged-release-v1":
            raise RuntimeError("Unexpected predecessor in deployment recovery chain")
        if manifest.get("target") and deployment["environment"] != "kapsule-" + manifest["target"]:
            raise RuntimeError("Deployment recovery chain crosses environments")
        statuses = api(f"deployments/{previous}/statuses?per_page=1")
        if not statuses or statuses[0]["state"] != "inactive":
            api(
                f"deployments/{previous}/statuses",
                {"state": "inactive", "auto_inactive": False},
            )
            if manifest.get("target") == "production":
                current = api(f"deployments/{previous}/statuses?per_page=1")
                if not current or current[0]["state"] != "inactive":
                    raise RuntimeError("Could not verify retirement of the previous deployment")
        previous = payload.get("recovery_of")


def ready(resource):
    return (
        resource["status"].get("observedGeneration") == resource["metadata"]["generation"]
        and any(c["type"] == "Ready" and c["status"] == "True" for c in resource["status"]["conditions"])
        and not any(c["type"] == "Reconciling" and c["status"] == "True" for c in resource["status"]["conditions"])
    )


def release_kubectl(expected_server, kubeconfig, kubectl_bin, *, require_tls=False):
    kubectl = [kubectl_bin, "--kubeconfig", kubeconfig, "--request-timeout=20s"]
    view = [*kubectl, "config", "view", "--minify"]
    server = command(*view, "-o", "jsonpath={.clusters[0].cluster.server}")
    if not expected_server or server != expected_server:
        raise RuntimeError("Kubeconfig does not target this delivery's cluster")
    if require_tls and command(*view, "-o", "jsonpath={.clusters[0].cluster.insecure-skip-tls-verify}") not in {"", "false"}:
        raise RuntimeError("The staging recipe requires verified TLS")
    return kubectl


def observe_manifest(manifest, kubeconfig, kubectl_bin="kubectl", *, runtime_only=False):
    prepared = manifest.get("prepared_candidate")
    strict = bool(prepared or runtime_only)
    if runtime_only:
        if manifest["target"] != "production":
            raise RuntimeError("Production observation requires a production manifest")
        # kubectl does not need the GitHub credential used to publish the proof.
        kube_env = {key: value for key, value in os.environ.items() if key in {"PATH", "HOME", "LANG"}}

        def execute(*args):
            return command(*args, env=kube_env)

        kubectl = [kubectl_bin, "--kubeconfig", kubeconfig, "--request-timeout=12s"]
        view = json.loads(execute(*kubectl, "config", "view", "--minify", "-o", "json"))
        cluster = view["clusters"][0]["cluster"]
        if (
            cluster.get("server") != manifest["cluster_server"]
            or cluster.get("insecure-skip-tls-verify", False)
            or cluster.get("proxy-url")
            or cluster.get("tls-server-name")
            or set(view["users"][0]["user"]) != {"token"}
        ):
            raise RuntimeError("Production observation requires a scoped token and verified TLS to the delivery cluster")
    else:
        kubectl = release_kubectl(manifest["cluster_server"], kubeconfig, kubectl_bin, require_tls=strict)
        execute = command

    def read(kind, name, namespace="assistant-rh-api"):
        return json.loads(execute(*kubectl, "-n", namespace, "get", kind, name, "-o", "json"))

    source = read("ocirepository", "assistant-rh-api-delivery")
    helm = read("helmrelease", "assistant-rh-api")
    expected_revision = manifest["chart_version"] + "@" + manifest["chart_digest"]
    if (
        not ready(source)
        or not ready(helm)
        or source["spec"]["url"] != "oci://" + manifest["registry"] + "/assistant-rh-api"
        or source["status"]["artifact"]["revision"] != expected_revision
        or helm["status"].get("lastAttemptedRevisionDigest") != manifest["chart_digest"]
        or helm["spec"].get("test", {}).get("enable") is not True
        or helm["spec"].get("test", {}).get("ignoreFailures", False)
    ):
        raise RuntimeError("Flux has not reconciled and tested the expected chart")
    history = helm["status"].get("history", [{}])[0]
    hooks = history.get("testHooks", {})
    if (
        history.get("appVersion") != manifest["source_sha"]
        or not history.get("chartVersion", "").startswith(manifest["chart_version"] + "+")
        or not hooks
        or not all(hook.get("phase") == "Succeeded" for hook in hooks.values())
    ):
        raise RuntimeError("The expected Helm revision has no successful test proof")
    observed = {}
    for name in ("api",):
        deployment = read("deployment", "assistant-rh-" + name)
        spec, status = deployment["spec"], deployment["status"]
        desired = spec.get("replicas", 1)
        if (
            (strict and desired < 1)
            or status.get("observedGeneration") != deployment["metadata"]["generation"]
            or status.get("updatedReplicas", 0) != desired
            or status.get("readyReplicas", 0) != desired
            or status.get("replicas", 0) != desired
        ):
            raise RuntimeError("Workload rollout is incomplete")
        images = [c["image"] for c in spec["template"]["spec"]["containers"]]
        if not any(image.split("@")[-1] == manifest[name]["digest"] for image in images):
            raise RuntimeError("Observed image differs from the recipe candidate")
        if strict and manifest[name]["repository"] + "@" + manifest[name]["digest"] not in images:
            raise RuntimeError("The workload image is not pinned to the reviewed candidate")
        observed[name] = images
    if runtime_only:
        slices = read("endpointslices", "-l=kubernetes.io/service-name=assistant-rh-api")["items"]
        pods = read("pods", "-l=app=assistant-rh-api")["items"]
        return {
            "flux_revision": expected_revision,
            "helm_app_version": history["appVersion"],
            "helm_tests_passed": True,
            "ready_replicas": desired,
            "serving_pods": serving_pods(deployment, slices, pods, manifest["api"]["repository"] + "@" + manifest["api"]["digest"]),
        }
    conversations = {}
    for name in ("backend", "frontend"):
        dependency = read("deployment", "conversations-" + name, "conversations")
        containers = dependency["spec"]["template"]["spec"]["containers"]
        conversations[name] = [c["image"] for c in containers]
        if prepared:
            spec, status = dependency["spec"], dependency["status"]
            desired = spec.get("replicas", 1)
            if (desired < 1 or status.get("observedGeneration") != dependency["metadata"]["generation"]
                    or any(status.get(key) != desired for key in ("replicas", "updatedReplicas", "readyReplicas"))):
                raise RuntimeError("The Conversations deployment has not finished rolling out")
            if name == "backend":
                endpoints = [entry.get("value") for c in containers for entry in c.get("env", [])
                             if entry["name"] == "ASSISTANT_RH_API_URL"]
                if endpoints != ["http://assistant-rh-api.assistant-rh-api.svc.cluster.local:8000/v1"]:
                    raise RuntimeError("Conversations must target the Assistant RH API in the staging cluster")
    return {
        "observed_images": observed,
        "flux_revision": expected_revision,
        "helm_values_sha256": hashlib.sha256(serialized(helm["spec"].get("values", {}))).hexdigest(),
        "conversations_images": conversations,
    }


def confirm(args):
    record = release_for(args.tag)
    _, manifest_name, proof_name = delivery_assets(args.delivery_id)
    manifest = read_manifest(record, manifest_name)
    if manifest["target"] == "production":
        raise RuntimeError("Production requires technical verification, not a staging recipe")
    if manifest.get("prepared_candidate"):
        raise RuntimeError("This first staging RC requires the protected workflow recipe")
    recipe_bytes = Path(args.recipe).read_bytes()
    recipe = json.loads(recipe_bytes)
    if (
        recipe.get("mode") == "simulation"
        or any(recipe.get(k) != manifest[k] for k in ("tag", "source_sha", "target"))
        or not all(recipe.get("checks", {}).get(k) is True for k in ("authentication", "sse", "isolation"))
        or not str(recipe.get("report_url", "")).startswith("https://")
    ):
        raise RuntimeError("An authenticated recipe report bound to this delivery is required")
    validator = api("/user")["login"]
    if validator not in os.environ.get("RELEASE_VALIDATORS", "").split(","):
        raise RuntimeError("This operator is not a configured recipe validator")
    observed = observe_manifest(manifest, args.kubeconfig, args.kubectl)
    proof = {
        "schema": 1,
        "validated": True,
        "tag": manifest["tag"],
        "target": manifest["target"],
        "source_sha": manifest["source_sha"],
        "manifest_sha256": hashlib.sha256(serialized(manifest)).hexdigest(),
        **observed,
        "validator": validator,
        "recipe_sha256": hashlib.sha256(recipe_bytes).hexdigest(),
        "report_url": recipe["report_url"],
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    upload(record, proof_name, serialized(proof))
    complete(manifest)
    sys.stdout.write("Flux, rollout and authenticated recipe proof recorded.\n")


def verify_origin(manifest):
    candidate = manifest["candidate_manifest"]
    original = release_for(candidate["tag"])
    if (
        resolve_tag(candidate["tag"]) != manifest["source_sha"]
        or read_manifest(original) != candidate
        or not delivery_validation(original, candidate)
    ):
        raise RuntimeError("Original delivery evidence is missing, changed or revoked")
    if candidate["target"] == "production" and "runtime_verification" in candidate:
        # A Hermes stable proof also depends on the RC it promoted.
        if candidate["candidate_manifest"]["target"] != "staging":
            raise RuntimeError("Expected the original staging candidate")
        verify_origin(candidate)
    # Recheck after attestation verification, which may take several seconds.
    if asset(original, "revocation.json"):
        raise RuntimeError("Original delivery evidence was revoked")


def operator_validator():
    # The caller cannot supply the allow-list used by the operator CLI. The
    # workflow reads the same repository variable from its protected context.
    policy = api("actions/variables/RELEASE_VALIDATORS")
    if not policy or policy.get("name") != "RELEASE_VALIDATORS" or not policy.get("value"):
        raise RuntimeError("Missing GitHub validator policy")
    validator = api("/user")["login"]
    if validator not in policy["value"].split(","):
        raise RuntimeError("This identity is not a configured production validator")
    os.environ["RELEASE_VALIDATORS"] = policy["value"]
    return validator


def check_operator_delivery(record, manifest, args):
    _, manifest_name, proof_name = delivery_assets(args.delivery_id)
    if (
        manifest["delivery_key"] != args.delivery_id
        or manifest["deployment_id"] != args.deployment_id
        or resolve_tag(args.tag) != manifest["source_sha"]
        or read_manifest(record, manifest_name) != manifest
        or asset(record, proof_name.replace(RECEIPT_ASSET, "revocation.json"))
        or asset(record, proof_name)
    ):
        raise RuntimeError("Production delivery changed, revoked or already receipted")
    statuses = api(f"deployments/{args.deployment_id}/statuses?per_page=1")
    if not statuses or statuses[0]["state"] not in {"in_progress", "success"}:
        raise RuntimeError("Unexpected deployment status")
    closed = statuses[0]["state"] == "success"
    # A previous attempt may have posted success before retiring the chain.
    # An unfinished predecessor could then be returned by active_deployment.
    deployment = (api(f"deployments/{args.deployment_id}") if closed
                  else active_deployment("production", args.tag, args.delivery_id))
    payload = (deployment or {}).get("payload") or {}
    if (
        not deployment or deployment["id"] != args.deployment_id
        or deployment["ref"] != args.tag or deployment["sha"] != manifest["source_sha"]
        or deployment["environment"] != "kapsule-production"
        or deployment["creator"]["login"] != "github-actions[bot]"
        or payload.get("tag") != args.tag or payload.get("coordinator") != "tagged-release-v1"
        or payload.get("delivery_key") != args.delivery_id
        or payload.get("recovery_of") != manifest.get("supersedes_deployment_id")
        or "production_promotion_marker" in payload or "production_promotion_run_id" in payload
        or (args.delivery_id == "release" and pinned_production_candidate(args.tag, manifest["source_sha"]))
    ):
        raise RuntimeError("Expected the active operator deployment, outside the Hermes promotion path")
    verify_origin(manifest)
    if asset(record, proof_name.replace(RECEIPT_ASSET, "revocation.json")):
        raise RuntimeError("The production proof was revoked during validation")
    return closed


OPERATOR_STATUS = "Production runtime verified from status "


def operator_committed(manifest, validator):
    path = f"deployments/{manifest['deployment_id']}/statuses"
    recent = api(path + "?per_page=10")
    if not recent or recent[0]["state"] != "success":
        return False
    # Concurrent identical confirmations can append two entries with the
    # same predecessor. No other status may intervene.
    for index, item in enumerate(recent):
        if item["state"] != "success":
            break
        if item["creator"]["login"] != validator or item["creator"]["type"] != "User":
            raise RuntimeError("Unverified production status author")
    else:
        raise RuntimeError("Missing origin of production success")
    expected = OPERATOR_STATUS + str(item["id"])
    if item["state"] != "in_progress" or any(row.get("description") != expected for row in recent[:index]):
        raise RuntimeError("Conflicting production success")
    return True


def commit_operator_success(manifest, validator, expected):
    # GitHub status creation has no compare-and-swap. Bind the new entry to
    # its predecessor, then check both IDs in the append-only status history.
    path = f"deployments/{manifest['deployment_id']}/statuses"
    if operator_validator() != validator:
        raise RuntimeError("Validator changed during closure")
    latest = api(path + "?per_page=1")[0]
    if latest["state"] == "success" and operator_committed(manifest, validator):
        return
    if latest["state"] != "in_progress" or latest["id"] != expected:
        raise RuntimeError("Deployment status changed before closure")
    written = api(path, {"state": "success", "auto_inactive": False, "description": OPERATOR_STATUS + str(expected)})
    if not written:
        raise RuntimeError("Missing deployment status acknowledgement")
    recent = api(path + "?per_page=2")
    if len(recent) != 2 or recent[0]["id"] != written["id"] or recent[1]["state"] == "success":
        if operator_committed(manifest, validator):
            return
        raise RuntimeError("Concurrent status after closure, reconciliation required")
    if recent[1]["id"] != expected:
        # Never leave our late success covering an intervening failure or
        # retirement. Do not write over any newer decision.
        previous = recent[1]["state"]
        if previous in {"inactive", "failure", "error"} and api(path + "?per_page=1")[0]["id"] == written["id"]:
            api(path, {"state": previous, "auto_inactive": False})
        raise RuntimeError("Concurrent deployment status, reconciliation required")
    if not operator_committed(manifest, validator):
        raise RuntimeError("Production success could not be verified")


def confirm_production(args):
    record = release_for(args.tag)
    _, manifest_name, proof_name = delivery_assets(args.delivery_id)
    manifest = read_manifest(record, manifest_name)
    scope = operator_scope(manifest)
    validator = operator_validator()
    initial = api(f"deployments/{scope['deployment_id']}/statuses?per_page=1")[0]
    closed = check_operator_delivery(record, manifest, args)
    if closed:
        existing = read_runtime_asset(record, manifest, proof_name, validate_operator_proof)
        if not existing or existing["validator"] != validator or not operator_committed(manifest, validator):
            raise RuntimeError("Already closed without a verified operator proof")
        if args.publish:
            retire_predecessors(manifest)
        print("Existing production success and runtime proof verified.")
        return
    proof = {
        "schema": 1,
        "kind": OPERATOR_KIND,
        "scope": scope,
        "observed": observe_manifest(manifest, args.kubeconfig, args.kubectl, runtime_only=True),
        "validator": validator,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    validate_operator_proof(proof, manifest)
    if not args.publish:
        print("Production observation passed. No proof uploaded or deployment status changed.")
        return
    if operator_validator() != validator:
        raise RuntimeError("Validator changed during observation")
    if not check_operator_delivery(record, manifest, args):
        if not read_runtime_asset(record, manifest, proof_name, validate_operator_proof):
            upload(record, proof_name.replace(RECEIPT_ASSET, RUNTIME_ASSET), serialized(proof))
    # Never infer success from the upload or skip revalidation if the workflow won.
    if operator_validator() != validator:
        raise RuntimeError("Validator changed after upload")
    published = read_runtime_asset(record, manifest, proof_name, validate_operator_proof)
    if not published or published["validator"] != validator:
        raise RuntimeError("Cannot verify the published production observation")
    if check_operator_delivery(record, manifest, args):
        if not operator_committed(manifest, validator):
            raise RuntimeError("Unverified concurrent success")
    else:
        commit_operator_success(manifest, validator, initial["id"])
    retire_predecessors(manifest)
    statuses = api(f"deployments/{args.deployment_id}/statuses?per_page=1")
    if not statuses or statuses[0]["state"] != "success":
        raise RuntimeError("The deployment status could not be confirmed")
    print("Production runtime proof verified and deployment closed.")


def record_production_runtime(args):
    record = release_for(args.tag)
    manifest = read_manifest(record)
    scope = runtime_scope(manifest)
    if (
        scope["marker"] != args.marker
        or scope["run_id"] != args.run_id
        or scope["deployment_id"] != args.deployment_id
        or resolve_tag(args.tag) != scope["source_sha"]
        or asset(record, "revocation.json")
    ):
        raise RuntimeError("Production runtime observation does not match the confirmed delivery")
    validator = api("/user")["login"]
    if validator not in os.environ.get("RELEASE_VALIDATORS", "").split(","):
        raise RuntimeError("This identity is not a configured production validator")
    if runtime_receipt(record, manifest):
        return
    deployment = api(f"deployments/{args.deployment_id}")
    payload = deployment["payload"]
    if (
        deployment["environment"] != "kapsule-production"
        or deployment["sha"] != scope["source_sha"]
        or deployment["ref"] != scope["tag"]
        or payload.get("coordinator") != "tagged-release-v1"
        or payload.get("delivery_key") != "release"
        or payload.get("production_promotion_marker") != scope["marker"]
        or payload.get("production_promotion_run_id") != scope["run_id"]
    ):
        raise RuntimeError("Production deployment does not match the confirmed runtime observation")
    run = api(f"actions/runs/{args.run_id}")
    if (
        run["status"] != "in_progress"
        or run["event"] != "workflow_run"
        or run["head_branch"] != "main"
        or run["head_sha"] != scope["definition_sha"]
        or run["path"] != ".github/workflows/tagged-release.yml"
        or run["repository"]["full_name"] != REPOSITORY
        or run["head_repository"]["full_name"] != REPOSITORY
    ):
        raise RuntimeError("Production runtime proof requires the active trusted delivery workflow")
    proof = {
        "schema": 1,
        "kind": RUNTIME_KIND,
        "scope": scope,
        "observed": observe_manifest(manifest, args.kubeconfig, args.kubectl, runtime_only=True),
        "validator": validator,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    validate_runtime_proof(proof, manifest)
    upload(record, RUNTIME_ASSET, serialized(proof))
    sys.stdout.write("Production Flux, Helm and serving image proof recorded.\n")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("plan")
    commands.add_parser("publish")
    confirm_parser = commands.add_parser("confirm")
    for name in ("tag", "recipe", "kubeconfig"):
        confirm_parser.add_argument("--" + name, required=True)
    confirm_parser.add_argument("--kubectl", default="kubectl")
    confirm_parser.add_argument("--delivery-id", default="release")
    operator = commands.add_parser("confirm-production")
    operator.add_argument("--tag", required=True)
    operator.add_argument("--deployment-id", type=int, required=True)
    operator.add_argument("--delivery-id", default="release")
    operator.add_argument("--kubeconfig", required=True)
    operator.add_argument("--kubectl", default="kubectl")
    operator.add_argument("--publish", action="store_true")
    attest = commands.add_parser("attest-staging-recipe")
    for name in ("tag", "proof", "bundle"):
        attest.add_argument("--" + name, required=True)
    runtime = commands.add_parser("record-production-runtime")
    for name in ("tag", "marker", "kubeconfig"):
        runtime.add_argument("--" + name, required=True)
    runtime.add_argument("--run-id", type=int, required=True)
    runtime.add_argument("--deployment-id", type=int, required=True)
    runtime.add_argument("--kubectl", default="kubectl")
    args = parser.parse_args()
    {
        "plan": plan, "publish": publish, "confirm": lambda: confirm(args),
        "attest-staging-recipe": lambda: record_staging_recipe(args),
        "confirm-production": lambda: confirm_production(args),
        "record-production-runtime": lambda: record_production_runtime(args),
    }[args.command]()


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, KeyError, ValueError) as error:
        sys.stderr.write(str(error) + "\n")
        sys.exit(1)
