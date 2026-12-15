"""Publish a reviewed first staging RC and generate the recipe inside the protected job."""

import hashlib
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4

import matte_sessions
import release
from staging_candidate import artifact_zip, identifier, load_candidate

CONVERSATIONS = matte_sessions.STAGING
USER = matte_sessions.USER
MODELS = matte_sessions.MODELS
CHATS = "/api/v1.0/chats/"
MODEL = matte_sessions.MODEL
MARKER = re.compile(r"[a-f0-9]{32}")
KUBECONFIG = "/run/assistant-rh-staging-recipe/kubeconfig"
MAX_BODY = 256_000
PROOF_NAME = "automated-staging-recipe.json"
PROOF_KIND = "assistant-rh.staging.recipe.authenticated.v1"


def authorized_inputs(inputs):
    actor = os.environ.get("HERMES_FIRST_RC_DISPATCH_ACTOR_ID", "")
    if (os.environ.get("TAGGED_RELEASES_ENABLED") != "true" or os.environ.get("HERMES_FIRST_RC_ENABLED") != "true"
            or os.environ.get("GITHUB_ACTOR_ID") != actor
            or not re.fullmatch(r"[1-9][0-9]*", actor) or os.environ.get("GITHUB_RUN_ATTEMPT") != "1"
            or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
            or os.environ.get("GITHUB_WORKFLOW_REF") != release.REPOSITORY + "/.github/workflows/tagged-release.yml@refs/heads/main"):
        raise RuntimeError("The protected first staging RC path is disabled or the dispatch identity is unauthorized")
    sha, digest = inputs.get("source_sha", ""), inputs.get("image_digest", "")
    if (inputs.get("action") != "first_rc" or release.classify(inputs["release_tag"])[1] != "staging"
            or inputs.get("delivery_id") or not MARKER.fullmatch(inputs.get("hermes_request_id", ""))
            or not release.SHA.fullmatch(sha) or sha != os.environ.get("GITHUB_SHA")
            or not release.DIGEST.fullmatch(digest)):
        raise RuntimeError("The dispatch does not identify a first RC on the exact staging workflow commit")
    return sha, digest, identifier(inputs.get("candidate_run_id"))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(method, path, session=None, payload=None):
    if not path.startswith("/api/v1.0/"):
        raise RuntimeError("Unexpected recipe endpoint")
    headers = {"Accept": "application/json, text/event-stream", "User-Agent": "assistant-rh-staging-recipe/1"}
    if session:
        headers.update({
            "Cookie": f"sessionid={session['sessionid']}; csrftoken={session['csrftoken']}",
            "X-CSRFToken": session["csrftoken"], "Origin": CONVERSATIONS, "Referer": CONVERSATIONS + "/",
        })
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode()
    req = urllib.request.Request(CONVERSATIONS + path, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=100) as response:
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise RuntimeError("Recipe response exceeded the size limit")
            return response.status, response.headers, raw.decode("utf-8")
    except urllib.error.HTTPError as error:
        return error.code, {}, ""


def session_credentials():
    return matte_sessions.authenticated_sessions(matte_sessions.load_identities())


def verify_sse(headers, body):
    if not headers.get("Content-Type", "").lower().startswith("text/event-stream"):
        raise RuntimeError("Expected a text/event-stream response")
    frames = body.replace("\r\n", "\n").strip().split("\n\n")
    events = ["\n".join(line[5:].lstrip() for line in frame.splitlines() if line.startswith("data:")) for frame in frames]
    events = [value for value in events if value]
    if not events or events[-1] != "[DONE]" or "[DONE]" in events[:-1]:
        raise RuntimeError("Recipe SSE did not finish")
    parts = []
    for value in events[:-1]:
        event = json.loads(value)
        if event.get("type") == "error" or event.get("error"):
            raise RuntimeError("Recipe SSE reported an error")
        if isinstance(event.get("delta"), str):
            parts.append(event["delta"])
    if not "".join(parts).strip():
        raise RuntimeError("Recipe SSE returned an empty answer")


def authenticate(http, sessions):
    if len(sessions) != 2 or http("GET", USER)[0] not in {401, 403}:
        raise RuntimeError("Anonymous Conversations access was not denied or two sessions were not supplied")
    users = set()
    for session in sessions:
        status, _, info = http("GET", USER, session)
        if status != 200:
            raise RuntimeError("Conversations recipe session is unauthenticated")
        users.add(UUID(json.loads(info)["id"]))
    if len(users) != 2:
        raise RuntimeError("Recipe identities were reused")


def verify_conversations(http, sessions):
    authenticate(http, sessions)
    chats = []
    try:
        for session in sessions:
            status, _, catalogue = http("GET", MODELS, session)
            if status != 200 or not any(model.get("hrid") == MODEL for model in json.loads(catalogue)["models"]):
                raise RuntimeError("The MATTE model could not be reached from a recipe session")
            status, _, chat = http("POST", CHATS, session, {"title": "Recette de livraison", "model_hrid": MODEL})
            if status != 201:
                raise RuntimeError("Could not create a staging recipe conversation")
            path = CHATS + str(UUID(json.loads(chat)["id"])) + "/"
            chats.append((path, session))
            status, headers, body = http("POST", path + "conversation/", session, {
                "messages": [{"id": str(uuid4()), "role": "user", "parts": [{
                    "type": "text", "text": "Comment fixer la rémunération d’un agent contractuel de l’État ?",
                }]}],
            })
            if status != 200:
                raise RuntimeError("Authenticated generation failed")
            verify_sse(headers, body)
        if len({path for path, _ in chats}) != 2:
            raise RuntimeError("Recipe identities or conversations were reused")
        for (own, session), (other, _) in zip(chats, reversed(chats)):
            if http("GET", own, session)[0] != 200 or http("GET", other, session)[0] != 404:
                raise RuntimeError("Cross-account conversation isolation failed")
    finally:
        cleaned = True
        for path, session in chats:
            try:
                cleaned &= http("DELETE", path, session)[0] in {204, 404}
            except (OSError, ValueError, RuntimeError):
                cleaned = False
        if not cleaned:
            raise RuntimeError("Staging recipe conversation cleanup failed")
    return {"authentication": True, "sse": True, "isolation": True, "cleanup": True}


def create_tag(tag, sha, token):
    if release.classify(tag)[1] != "staging" or not token:
        raise RuntimeError("The staging tag creation identity is unavailable")
    path = "git/ref/tags/" + urllib.parse.quote(tag, safe="")
    if release.api(path) is not None:
        raise RuntimeError("The RC tag already exists; refusing to move or reuse it")
    payload = {"tag": tag, "message": release.HERMES_FIRST_RC_TAG, "object": sha, "type": "commit"}
    obj = release.api("git/tags", payload, token=token)
    if not release.SHA.fullmatch(obj["sha"]):
        raise RuntimeError("Unexpected response from annotated tag creation")
    release.api("git/refs", {"ref": "refs/tags/" + tag, "sha": obj["sha"]}, token=token)
    if release.resolve_tag(tag) != sha or not release.managed_staging_tag(tag):
        raise RuntimeError("GitHub does not report the expected protected staging tag")


def wait_for_rollout(manifest):
    deadline = time.monotonic() + 1800
    while True:
        try:
            return release.observe_manifest(manifest, KUBECONFIG)
        except (RuntimeError, ValueError, KeyError) as error:
            if time.monotonic() >= deadline:
                raise RuntimeError("The expected release did not reconcile before the deadline") from error
            time.sleep(20)


def complete_recipe(record, manifest, proof):
    if (manifest["target"] != "staging" or not manifest.get("prepared_candidate")
            or proof.get("kind") != PROOF_KIND or proof.get("mode") != "authenticated-staging"
            or any(proof.get(key) != manifest[key] for key in ("target", "tag", "source_sha", "chart_digest"))
            or proof.get("api_digest") != manifest["api"]["digest"]
            or proof.get("manifest_sha256") != hashlib.sha256(release.serialized(manifest)).hexdigest()
            or not all(proof.get("checks", {}).get(key) is True for key in ("authentication", "sse", "isolation", "cleanup"))):
        raise RuntimeError("Only a real authenticated recipe can validate this staging delivery")
    release.upload(record, PROOF_NAME, release.serialized(proof))
    release.complete(manifest)


def main():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    inputs = event["inputs"]
    sha, digest, run_id = authorized_inputs(inputs)
    tag = inputs["release_tag"]
    tag_token = os.environ.pop("HERMES_FIRST_RC_TAG_TOKEN", "")
    if (os.environ["RELEASE_TAG"], os.environ["SOURCE_SHA"], os.environ["CANDIDATE_DIGEST"],
            identifier(os.environ["CANDIDATE_RUN_ID"])) != (tag, sha, digest, run_id):
        raise RuntimeError("The delivery plan differs from the authorized request")
    candidate = load_candidate(release.api, lambda artifact_id: artifact_zip(artifact_id, os.environ["GH_TOKEN"]), sha, run_id)
    if candidate["digest"] != digest or release.command("git", "rev-parse", "HEAD", cwd="source") != sha:
        raise RuntimeError("The prepared image or source differs from the candidate reviewed by QA")
    if release.active_deployment("staging", tag):
        raise RuntimeError("Another staging deployment needs reconciliation")
    print("Checking the staging cluster and synthetic sessions before creating the tag.", flush=True)
    release.release_kubectl(os.environ["RELEASE_CLUSTER_SERVER"], KUBECONFIG, "kubectl", require_tls=True)
    sessions = session_credentials()
    authenticate(request, sessions)
    if release.api("git/ref/heads/main")["object"]["sha"] != sha:
        raise RuntimeError("The protected main commit advanced; request another QA review")
    print("Creating the confirmed staging RC and publishing its reviewed digest.", flush=True)
    create_tag(tag, sha, tag_token)
    manifest = release.publish(prepared=candidate)
    print("Waiting for the expected Flux and Helm revision before running the live recipe.", flush=True)
    before = wait_for_rollout(manifest)
    print("Checking real Conversations authentication, SSE, isolation and cleanup.", flush=True)
    checks = verify_conversations(request, sessions)
    after = release.observe_manifest(manifest, KUBECONFIG)
    if before != after or release.resolve_tag(tag) != sha:
        raise RuntimeError("Staging changed during the authenticated recipe")
    proof = {
        "schema": 1, "kind": PROOF_KIND, "mode": "authenticated-staging",
        "target": "staging", "tag": tag, "source_sha": sha, "api_digest": digest,
        "chart_digest": manifest["chart_digest"], "manifest_sha256": hashlib.sha256(release.serialized(manifest)).hexdigest(),
        "workflow_run_id": identifier(os.environ["GITHUB_RUN_ID"]), "checks": checks, "observed": after,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }
    complete_recipe(release.release_for(tag), manifest, proof)
    print("Authenticated staging recipe passed and was recorded against the exact release.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        # Session values, live payloads and tool output must never reach workflow logs.
        sys.exit("First RC did not validate. Inspect the specific failed stage without logging credentials or recipe responses.")
