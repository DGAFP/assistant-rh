"""Production operator observation, also for a timed-out release with no Hermes marker."""

import json
import os
import unittest
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import release


class OperatorRuntimeTest(unittest.TestCase):
    def setUp(self):
        sha = "a" * 40
        tag = "v0.15.6"
        self.args = SimpleNamespace(tag=tag, deployment_id=42, delivery_id="release", publish=True,
                                    kubeconfig="read-only", kubectl="kubectl")
        digest = "sha256:" + "d" * 64
        registry = "rg.fr-par.scw.cloud/production"
        self.rc = dict(tag=tag + "-rc.2", source_sha=sha, target="staging", delivery_key="release",
                       api=dict(digest=digest, repository=release.STAGING_REGISTRY + "/assistant-rh-api"))
        self.manifest = dict(tag=tag, target="production", source_sha=sha, definition_sha="b" * 40,
                             deployment_id=42, delivery_key="release", registry=registry,
                             candidate=self.rc["tag"], candidate_manifest=deepcopy(self.rc),
                             chart_version="0.6.0", chart_digest="sha256:" + "c" * 64,
                             api=dict(digest=digest, repository=registry + "/assistant-rh-api"))
        self.active = dict(id=42, ref=tag, sha=sha, environment="kapsule-production", creator=dict(login="github-actions[bot]"),
                           payload=dict(tag=tag, coordinator="tagged-release-v1", delivery_key="release"))
        self.observed = dict(flux_revision="0.6.0@" + self.manifest["chart_digest"], helm_app_version=sha,
                             helm_tests_passed=True, ready_replicas=1,
                             serving_pods=[dict(name="api-a", image=registry + "/assistant-rh-api@" + digest)])
        self.assets = {}
        self.author = "operator"
        self.start(patch.dict(os.environ, RELEASE_VALIDATORS="operator"))
        self.policy = {"name": "RELEASE_VALIDATORS", "value": "operator"}
        self.status = {42: "in_progress", 41: "in_progress", 40: "in_progress"}
        self.retired = []
        self.history = [{"state": "in_progress", "id": 5}]
        self.stub("api", side_effect=self.github)
        self.stub("release_for", side_effect=lambda name: name)
        self.stub("read_manifest", side_effect=lambda name, *args: self.manifest if name == tag else self.rc)
        self.stub("resolve_tag", return_value=sha)
        self.stub("pinned_production_candidate", return_value=None)
        self.stub("active_deployment", return_value=self.active)
        self.stub("receipt", side_effect=lambda record, *_: {"validated": True} if record == self.rc["tag"] else None)
        self.stub("observe_manifest", return_value=self.observed)
        self.stub("asset", side_effect=lambda _, name: {"uploader": {"login": self.author, "type": "User"}} if name in self.assets else None)
        self.stub("download", side_effect=lambda _, name: self.assets.get(name))
        self.stub("upload", side_effect=lambda _, name, data: self.assets.setdefault(name, data))
        self.stub("complete", wraps=release.complete)
        self.stub("commit_operator_success", wraps=release.commit_operator_success)

    def github(self, path, data=None):
        if path == "/user":
            return {"login": "operator"}
        if path == "actions/variables/RELEASE_VALIDATORS":
            return self.policy
        if path == "deployments/42":
            return self.active
        if path in ("deployments/41", "deployments/40"):
            return dict(environment="kapsule-production",
                        payload=dict(coordinator="tagged-release-v1", recovery_of=40 if path.endswith("41") else None))
        _, number, operation = path.split("/")
        key = int(number)
        if operation.startswith("statuses?"):
            if key == 42:
                return self.history[:int(operation.split("=")[1])]
            return [{"state": self.status[key]}]
        self.assertEqual(operation, "statuses")
        if key == 42:
            self.history.insert(0, dict(data, id=self.history[0]["id"] + 1, creator=dict(login="operator", type="User")))
            return self.history[0]
        self.status[key] = data["state"]
        if data["state"] == "inactive":
            self.retired.append(key)

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def stub(self, name, **kwargs):
        self.start(patch.object(release, name, **kwargs))

    def test_existing_unmarked_release_without_proconnect(self):
        release.confirm_production(self.args)
        release.observe_manifest.assert_called_once_with(self.manifest, "read-only", "kubectl", runtime_only=True)
        self.assertEqual(list(self.assets), [release.RUNTIME_ASSET])
        proof = release.delivery_validation(self.args.tag, self.manifest)
        self.assertEqual(proof["kind"], release.OPERATOR_KIND)
        self.assertNotIn("marker", proof["scope"])
        release.commit_operator_success.assert_called_once_with(self.manifest, "operator", 5)
        self.assets["revocation.json"] = b"{}"
        self.assertIsNone(release.delivery_validation(self.args.tag, self.manifest))

    def test_dry_run_never_writes(self):
        self.args.publish = False
        release.confirm_production(self.args)
        release.observe_manifest.assert_called_once()
        release.upload.assert_not_called()
        release.complete.assert_not_called()

    def test_lost_response_reuses_verified_asset(self):
        release.commit_operator_success.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            release.confirm_production(self.args)
        release.commit_operator_success.side_effect = None
        release.confirm_production(self.args)
        release.upload.assert_called_once()

    def test_redelivery_uses_separate_asset(self):
        base = deepcopy(self.manifest)
        self.manifest.update(delivery_key="101", candidate=base["tag"], candidate_manifest=base, operator_runtime=release.OPERATOR_KIND)
        self.active["payload"]["delivery_key"] = self.args.delivery_id = "101"
        base.update(deployment_id=30)
        release.read_manifest.side_effect = lambda name, key=release.MANIFEST_ASSET: base if key == release.MANIFEST_ASSET else self.manifest
        release.receipt.side_effect = lambda _, manifest, name: manifest == base
        release.confirm_production(self.args)
        self.assertEqual(list(self.assets), ["redelivery-101-production-runtime.json"])
        self.assertIsNone(release.delivery_validation(self.args.tag, self.manifest))

    def test_no_operator_fallback_for_hermes_or_staging(self):
        for delta in (dict(runtime_verification={}), dict(target="staging"), dict(prepared_candidate={}),
                      dict(tag="v0.15.6-rc.2"), dict(operator_runtime="unknown")):
            with self.subTest(delta=delta), self.assertRaises(RuntimeError):
                release.operator_scope(dict(self.manifest, **delta))
        self.active["payload"]["production_promotion_marker"] = "e" * 32
        with self.assertRaises(RuntimeError):
            release.confirm_production(self.args)
        release.upload.assert_not_called()

    def test_rejects_drift_or_missing_validation(self):
        for obj, change in (
            (self.rc, {"source_sha": "f" * 40}),
            (self.active, {"id": 99}),
            (self.active, {"environment": "kapsule-staging"}),
            (self.assets, {"revocation.json": b"{}"}),
            (self.manifest["api"], {"digest": "sha256:" + "e" * 64}),
            (self.observed, {"helm_tests_passed": False}),
            (self.observed, {"serving_pods": []}),
            (self.observed, {"flux_revision": "stale"}),
        ):
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(RuntimeError):
                release.confirm_production(self.args)
        release.receipt.side_effect = None
        release.receipt.return_value = None
        with self.assertRaises(RuntimeError):
            release.confirm_production(self.args)
        release.upload.assert_not_called()
        release.complete.assert_not_called()

    def test_loss_of_authorization_after_observation(self):
        release.observe_manifest.side_effect = lambda *a, **kw: self.assets.update({"revocation.json": b"{}"}) or self.observed
        with self.assertRaises(RuntimeError):
            release.confirm_production(self.args)
        release.upload.assert_not_called()

    def test_never_close_if_asset_is_invalid(self):
        self.author = "unauthorized"
        with self.assertRaises(RuntimeError):
            release.confirm_production(self.args)
        self.author = "operator"
        proof = json.loads(self.assets[release.RUNTIME_ASSET])
        proof["mode"] = "simulation"
        self.assets[release.RUNTIME_ASSET] = json.dumps(proof)
        with self.assertRaises(RuntimeError):
            release.confirm_production(self.args)
        release.complete.assert_not_called()

    def test_other_operator_can_close_while_asset_is_being_verified(self):
        def concurrent_success(_, name, data):
            self.assets[name] = data
            self.github("deployments/42/statuses", {"state": "success", "description": release.OPERATOR_STATUS + "5"})

        release.upload.side_effect = concurrent_success
        release.confirm_production(self.args)
        release.upload.assert_called_once()
        release.complete.assert_not_called()

    def test_concurrent_failure_is_not_reported_as_success(self):
        def concurrent_failure(_, name, data):
            self.assets[name] = data
            self.github("deployments/42/statuses", {"state": "failure"})

        release.upload.side_effect = concurrent_failure
        with self.assertRaises(RuntimeError):
            release.confirm_production(self.args)
        release.complete.assert_not_called()

    def test_local_validator_list_cannot_authorize(self):
        for value in ("", "another-user"):
            self.policy["value"] = value
            with self.assertRaises(RuntimeError):
                release.confirm_production(self.args)
        release.observe_manifest.assert_not_called()
        release.complete.assert_not_called()

    def test_workflow_and_operator_reject_origin_revoked_after_upload(self):
        def revoke(_, name, data):
            self.assets[name] = data
            release.receipt.side_effect = None
            release.receipt.return_value = None

        release.upload.side_effect = revoke
        with self.assertRaisesRegex(RuntimeError, "Original delivery"):
            release.confirm_production(self.args)
        with self.assertRaisesRegex(RuntimeError, "Original delivery"):
            release.wait_for_receipt(self.args.tag, self.manifest)
        self.github("deployments/42/statuses", {"state": "success", "description": release.OPERATOR_STATUS + "5"})
        with self.assertRaisesRegex(RuntimeError, "Original delivery"):
            release.confirm_production(self.args)
        release.complete.assert_not_called()

    def test_retry_after_success_retires_only_remaining_predecessor(self):
        self.manifest["supersedes_deployment_id"] = self.active["payload"]["recovery_of"] = 41

        def interrupted(path, data=None):
            if path == "deployments/40/statuses":
                raise TimeoutError
            return self.github(path, data)

        release.api.side_effect = interrupted
        with self.assertRaises(TimeoutError):
            release.confirm_production(self.args)
        self.assertEqual(self.history[0]["state"], "success")
        self.assertEqual(self.retired, [41])
        release.api.side_effect = self.github
        release.confirm_production(self.args)
        release.confirm_production(self.args)
        self.assertEqual(self.retired, [41, 40])
        release.commit_operator_success.assert_called_once()
        release.upload.assert_called_once()
        release.observe_manifest.assert_called_once()

    def test_terminating_or_unready_endpoint_still_serving_is_not_ignored(self):
        image = self.observed["serving_pods"][0]["image"]
        workload = {"spec": {"template": {"spec": {"containers": [{"name": "api", "image": image}]}},
                             "selector": {"matchLabels": {"app": "api"}}}}
        for conditions in ({"terminating": True}, {"terminating": True, "serving": True}, {"ready": False, "serving": True}):
            endpoints = [{"metadata": {"labels": {"kubernetes.io/service-name": "assistant-rh-api"}},
                          "endpoints": [{"conditions": conditions}]}]
            with self.assertRaisesRegex(RuntimeError, "still serve"):
                release.serving_pods(workload, endpoints, [], image)

    def test_no_workflow_success_for_pending_upload_after_policy_revocation(self):
        def revoke(_, name, data):
            self.assets[name] = data
            self.policy["value"] = "other"

        release.upload.side_effect = revoke
        with self.assertRaisesRegex(RuntimeError, "validator"):
            release.confirm_production(self.args)
        self.assertIsNone(release.delivery_validation(self.args.tag, self.manifest))
        self.assertEqual(len(self.history), 1)
        release.commit_operator_success.assert_not_called()

    def test_only_operator_commits_even_if_workflow_consumes_proof(self):
        release.confirm_production(self.args)
        release.wait_for_receipt(self.args.tag, self.manifest)
        release.complete.assert_not_called()
        self.assertEqual(len(self.history), 2)

    def test_conflicting_decision_during_post_is_restored(self):
        for state in ("failure", "inactive", "error"):
            self.history = self.history[-1:]
            self.assets.clear()

            def race(path, data=None):
                if data and data["state"] == "success":
                    self.github(path, {"state": state})
                return self.github(path, data)

            release.api.side_effect = race
            with self.subTest(state=state), self.assertRaisesRegex(RuntimeError, "Concurrent"):
                release.confirm_production(self.args)
            self.assertEqual(self.history[0]["state"], state)

    def test_identical_concurrent_success_remains_valid(self):
        def race(path, data=None):
            if data and data["state"] == "success":
                self.github(path, data)
            return self.github(path, data)

        release.api.side_effect = race
        release.confirm_production(self.args)
        self.assertTrue(release.delivery_validation(self.args.tag, self.manifest))

    def test_policy_api_failures_never_trust_the_environment(self):
        for response in (None, RuntimeError("HTTP 403")):
            release.api.side_effect = [response]
            with self.assertRaises(RuntimeError):
                release.confirm_production(self.args)
        release.upload.assert_not_called()
        release.observe_manifest.assert_not_called()

    def test_redelivery_cannot_hide_a_revoked_rc_behind_hermes_success(self):
        stable = dict(self.manifest, runtime_verification={"kind": release.RUNTIME_KIND})
        recovery = dict(self.manifest, candidate_manifest=stable)
        release.read_manifest.side_effect = lambda name: stable if name == stable["tag"] else self.rc
        release.receipt.side_effect = None
        release.receipt.return_value = None
        with patch.object(release, "runtime_receipt", return_value={"verified": True}):
            with self.assertRaisesRegex(RuntimeError, "Original delivery"):
                release.verify_origin(recovery)

    def test_new_operator_delivery_never_uses_legacy_receipt(self):
        self.manifest["operator_runtime"] = release.OPERATOR_KIND
        self.assertIsNone(release.delivery_validation(self.args.tag, self.manifest))
        release.receipt.assert_not_called()
        with self.assertRaises(RuntimeError):
            release.confirm(self.args)
