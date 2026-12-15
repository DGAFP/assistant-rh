"""Read candidate provenance from the fixed, successful main-branch CI run."""

import hashlib
import io
import json
import re
import urllib.parse
import urllib.request
import zipfile

REPO = "DGAFP/assistant-rh"
WORKFLOW = ".github/workflows/prepare-staging-candidate.yml"
WORKFLOW_API = "actions/workflows/prepare-staging-candidate.yml"
IMAGE = "rg.fr-par.scw.cloud/assistant-rh-staging/assistant-rh-api"
KIND = "assistant-rh.staging.api-candidate.v1"
SHA = re.compile(r"[a-f0-9]{40}")
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
POSITIVE = re.compile(r"[1-9][0-9]{0,19}")
LIMIT = 16_384


def identifier(value):
    if not POSITIVE.fullmatch(str(value)):
        raise ValueError("Invalid GitHub identifier")
    return int(value)


def candidate(sha, digest, run_id, attempt):
    if not SHA.fullmatch(sha) or not DIGEST.fullmatch(digest):
        raise ValueError("Invalid candidate SHA or image digest")
    return {
        "kind": KIND, "target": "staging", "repository": REPO, "image": IMAGE,
        "source_sha": sha, "digest": digest, "run_id": identifier(run_id), "attempt": identifier(attempt),
    }


class ArtifactRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urllib.parse.urlsplit(newurl)
        if (url.scheme != "https" or not url.hostname or url.username or url.password or url.port
                or not url.hostname.endswith((".blob.core.windows.net", ".actions.githubusercontent.com"))):
            raise ValueError("Unexpected GitHub artifact storage host")
        return urllib.request.Request(newurl)


def artifact_zip(artifact_id, token=None):
    url = f"https://api.github.com/repos/{REPO}/actions/artifacts/{identifier(artifact_id)}/zip"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    if token:
        req.add_unredirected_header("Authorization", "Bearer " + token)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), ArtifactRedirect())
    with opener.open(req, timeout=20) as response:
        return response.read(LIMIT + 1)


def load_candidate(get, fetch_zip, sha, run_id):
    run_id = identifier(run_id)
    workflow = get(WORKFLOW_API)
    run = get(f"actions/runs/{run_id}")
    if (workflow.get("path") != WORKFLOW or run.get("workflow_id") != workflow.get("id")
            or run.get("path") != WORKFLOW or run.get("id") != run_id or run.get("event") != "push"
            or run.get("head_branch") != "main" or run.get("head_sha") != sha or run.get("status") != "completed"
            or run.get("conclusion") != "success" or (run.get("head_repository") or {}).get("full_name") != REPO):
        raise ValueError("Candidate is not from successful staging CI on the exact main commit")
    attempt = identifier(run.get("run_attempt"))
    name = f"staging-api-candidate-{attempt}"
    listing = get(f"actions/runs/{run_id}/artifacts?name={name}&per_page=2")
    records = listing.get("artifacts", [])
    if listing.get("total_count") != 1 or len(records) != 1:
        raise ValueError("Expected one candidate artifact for the validated attempt")
    [artifact] = records
    if artifact.get("expired") is not False or artifact.get("name") != name:
        raise ValueError("Candidate artifact is missing or expired")
    archive = fetch_zip(identifier(artifact["id"]))
    if len(archive) > LIMIT or artifact.get("digest") != "sha256:" + hashlib.sha256(archive).hexdigest():
        raise ValueError("Candidate artifact archive digest differs from GitHub")
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            entries = bundle.infolist()
            if len(entries) != 1 or entries[0].filename != "candidate.json" or entries[0].file_size > LIMIT:
                raise ValueError("Invalid candidate archive")
            with bundle.open(entries[0]) as stream:
                proof = json.loads(stream.read(LIMIT + 1))
    except zipfile.BadZipFile as error:
        raise ValueError("Invalid candidate archive") from error
    expected = candidate(sha, proof.get("digest", ""), run_id, attempt)
    if proof != expected:
        raise ValueError("Candidate artifact diverges from the trusted run")
    return proof
