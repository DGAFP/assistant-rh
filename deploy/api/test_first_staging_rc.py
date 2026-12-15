"""Simulations only. No test creates a remote tag, requires credentials or reaches staging."""

import hashlib
import io
import json
import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import UUID

import first_staging_rc as first
import release
import staging_candidate as candidates
import staging_recipe

SHA = "a" * 40
IMAGE = "sha256:" + "b" * 64
CHART = "sha256:" + "c" * 64
TAG = "v1.2.3-rc.1"
INPUTS = {
    "action": "first_rc", "release_tag": TAG, "source_sha": SHA, "image_digest": IMAGE,
    "candidate_run_id": "314", "hermes_request_id": "d" * 32,
}
ENV = {
    "TAGGED_RELEASES_ENABLED": "true", "HERMES_FIRST_RC_ENABLED": "true", "HERMES_FIRST_RC_DISPATCH_ACTOR_ID": "91",
    "GITHUB_ACTOR_ID": "91", "GITHUB_RUN_ATTEMPT": "1", "GITHUB_EVENT_NAME": "workflow_dispatch",
    "GITHUB_WORKFLOW_REF": "DGAFP/assistant-rh/.github/workflows/tagged-release.yml@refs/heads/main",
    "GITHUB_SHA": SHA, "GITHUB_RUN_ID": "100", "CANDIDATE_RUN_ID": "314", "CANDIDATE_DIGEST": IMAGE,
    "RELEASE_TAG": TAG, "SOURCE_SHA": SHA, "RELEASE_CLUSTER_SERVER": "https://staging:6443", "HERMES_FIRST_RC_TAG_TOKEN": "fake",
}
PREPARED = candidates.candidate(SHA, IMAGE, 314, 1)
MANIFEST = {
    "schema": 1, "target": "staging", "tag": TAG, "source_sha": SHA, "definition_sha": SHA, "chart_digest": CHART,
    "api": {"repository": PREPARED["image"], "digest": IMAGE},
    "registry": release.STAGING_REGISTRY, "cluster_server": ENV["RELEASE_CLUSTER_SERVER"],
    "prepared_candidate": PREPARED, "deployment_id": 7, "delivery_key": "release", "chart_version": "0.1.0",
}
OBSERVED = {
    "flux_revision": "0.1.0@" + CHART,
    "observed_images": {"api": [PREPARED["image"] + "@" + IMAGE]},
}


def staging_proof():
    return {
        "schema": 1, "kind": staging_recipe.RECIPE_KIND, "mode": "authenticated-staging", "target": "staging",
        "source_sha": SHA, "tag": TAG, "api_digest": IMAGE, "chart_digest": CHART, "workflow_run_id": 100,
        "manifest_sha256": hashlib.sha256(release.serialized(MANIFEST)).hexdigest(),
        "checks": dict(authentication=True, sse=True, isolation=True, cleanup=True), "observed": OBSERVED,
    }



def response_zip(proof, name="candidate.json"):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(name, json.dumps(proof))
    return stream.getvalue()


class Conversations:
    def __init__(self):
        self.chats = {}
        self.same_identity = False
        self.leak = False
        self.stream = 'data: {"type":"text-delta","delta":"Une réponse."}\n\ndata: [DONE]\n\n'

    def __call__(self, method, path, session=None, payload=None):
        def reply(status, body=None):
            return status, {}, json.dumps(body)

        if not session:
            return reply(401)
        if path == first.USER:
            return reply(200, {"id": str(UUID(int=1 if self.same_identity else session))})
        if path == first.MODELS:
            return reply(200, {"models": [{"hrid": first.MODEL}]})
        if method == "POST" and path == first.CHATS:
            chat = UUID(int=session)
            self.chats[first.CHATS + str(chat) + "/"] = session
            return reply(201, {"id": str(chat)})
        if method == "POST" and self.chats.get(path.removesuffix("conversation/")) == session:
            return 200, {"Content-Type": "text/event-stream; charset=utf-8"}, self.stream
        if self.chats.get(path) == session:
            if method == "DELETE":
                del self.chats[path]
                return reply(204)
            return reply(200)
        return reply(200 if self.leak else 404)


class CandidateTest(unittest.TestCase):
    def records(self, archive):
        return {
            candidates.WORKFLOW_API: {"id": 4, "path": candidates.WORKFLOW},
            "actions/runs/314": {
                "workflow_id": 4, "path": candidates.WORKFLOW, "id": 314, "event": "push", "head_branch": "main",
                "head_sha": SHA, "status": "completed", "conclusion": "success", "run_attempt": 1,
                "head_repository": {"full_name": candidates.REPO},
            },
            "actions/runs/314/artifacts?name=staging-api-candidate-1&per_page=2": {
                "total_count": 1, "artifacts": [{
                    "id": 75, "name": "staging-api-candidate-1", "expired": False,
                    "digest": "sha256:" + hashlib.sha256(archive).hexdigest(),
                }],
            },
        }

    def test_candidate_from_exact_successful_main_run(self):
        archive = response_zip(PREPARED)
        records = self.records(archive)
        fetch = Mock(return_value=archive)
        self.assertEqual(candidates.load_candidate(records.__getitem__, fetch, SHA, 314), PREPARED)
        fetch.assert_called_once_with(75)
        for key, bad in (("head_sha", "c" * 40), ("conclusion", "failure"), ("event", "pull_request"), ("head_branch", "dev")):
            with self.subTest(key=key):
                run = records["actions/runs/314"]
                with patch.dict(run, {key: bad}), self.assertRaises(ValueError):
                    candidates.load_candidate(records.__getitem__, fetch, SHA, 314)

    def test_refuses_substituted_simulated_and_unexpected_archive(self):
        archive = response_zip(PREPARED)
        with self.assertRaises(ValueError):
            candidates.load_candidate(self.records(archive).__getitem__, lambda _: archive + b"x", SHA, 314)
        for forged in (response_zip({**PREPARED, "kind": "simulation-oci-fixture-v1"}), response_zip(PREPARED, "../candidate.json")):
            with self.assertRaises(ValueError):
                candidates.load_candidate(self.records(forged).__getitem__, lambda _: forged, SHA, 314)


class FirstStagingTest(unittest.TestCase):
    def test_authorizes_only_exact_staging_dispatch_from_dedicated_actor(self):
        with patch.dict(os.environ, ENV, clear=True):
            self.assertEqual(first.authorized_inputs(INPUTS), (SHA, IMAGE, 314))
            for key, replacement in (("release_tag", "v1.2.3"), ("image_digest", "fake"), ("source_sha", "e" * 40),
                                     ("candidate_run_id", "../3"), ("hermes_request_id", ""), ("delivery_id", "23")):
                with self.subTest(key=key), self.assertRaises((RuntimeError, ValueError)):
                    first.authorized_inputs({**INPUTS, key: replacement})
            for key in ("TAGGED_RELEASES_ENABLED", "HERMES_FIRST_RC_ENABLED", "GITHUB_ACTOR_ID", "GITHUB_RUN_ATTEMPT",
                        "GITHUB_WORKFLOW_REF", "GITHUB_EVENT_NAME"):
                with self.subTest(key=key), patch.dict(os.environ, {key: ""}), self.assertRaises(RuntimeError):
                    first.authorized_inputs(INPUTS)

    def test_real_recipe_checks_in_simulation_and_cleanup(self):
        http = Conversations()
        self.assertEqual(first.verify_conversations(http, [1, 2]),
                         dict(authentication=True, sse=True, isolation=True, cleanup=True))
        self.assertFalse(http.chats)

    def test_refuses_same_account_incomplete_stream_and_cross_access(self):
        for field, value in (
            ("same_identity", True),
            ("stream", 'data: {"type":"text-delta","delta":"partiel"}\n\n'),
            ("stream", 'data: {"type":"reasoning-delta","delta":"partiel"}\n\ndata: [DONE]\n\n'),
            ("leak", True),
        ):
            http = Conversations()
            setattr(http, field, value)
            with self.subTest(field=field), self.assertRaises(RuntimeError):
                first.verify_conversations(http, [1, 2])
            self.assertFalse(http.chats)

    def test_only_exact_authenticated_recipe_can_be_attested(self):
        for key, bad in (
            ("mode", "simulation"), ("kind", "simulation"), ("api_digest", CHART),
            ("workflow_run_id", True), ("manifest_sha256", "0" * 64), ("checks", {"sse": True}),
            ("target", "production"), ("observed", {"flux_revision": "other"}),
        ):
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                staging_recipe.check_staging_recipe(MANIFEST, {**staging_proof(), key: bad})
        staging_recipe.check_staging_recipe(MANIFEST, staging_proof())

    def test_existing_rc_cannot_be_retagged(self):
        with patch.object(release, "api", return_value={"object": {"sha": SHA}}) as get:
            with self.assertRaises(RuntimeError):
                first.create_tag(TAG, SHA, "fixture")
            self.assertEqual(get.call_count, 1)
            self.assertNotIn("token", get.call_args.kwargs)

    def test_simulated_chain_records_one_machine_proof_after_recipe(self):
        fixture = Conversations()
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp, "event.json")
            event.write_text(json.dumps({"inputs": INPUTS}))
            with patch.dict(os.environ, {**ENV, "GITHUB_EVENT_PATH": str(event), "RUNNER_TEMP": tmp}, clear=True):
                with (
                    patch.object(first, "load_candidate", return_value=PREPARED),
                    patch.object(first, "session_credentials", return_value=[1, 2]),
                    patch.object(first, "request", side_effect=fixture),
                    patch.object(first, "wait_for_rollout", return_value=OBSERVED),
                    patch.object(first, "create_tag") as create,
                    patch.object(release, "command", return_value=SHA),
                    patch.object(release, "active_deployment", return_value=None),
                    patch.object(release, "api", return_value={"object": {"sha": SHA}}),
                    patch.object(release, "release_kubectl"),
                    patch.object(release, "publish", return_value=MANIFEST) as publish,
                    patch.object(release, "observe_manifest", return_value=OBSERVED) as observe,
                    patch.object(release, "resolve_tag", return_value=SHA),
                    patch.object(release, "upload") as upload,
                    patch.object(release, "complete") as complete,
                ):
                    first.main()
                    create.assert_called_once_with(TAG, SHA, "fake")
                    publish.assert_called_once_with(prepared=PREPARED)
                    recipe = Path(tmp, release.RECIPE_ASSET)
                    self.assertEqual(json.loads(recipe.read_bytes())["api_digest"], IMAGE)
                    recipe.unlink()
                    observe.return_value = {"flux_revision": "diverged"}
                    with self.assertRaisesRegex(RuntimeError, "changed"):
                        first.main()
                    self.assertFalse(recipe.exists())
                    upload.assert_not_called()
                    complete.assert_not_called()


if __name__ == "__main__":
    unittest.main()
