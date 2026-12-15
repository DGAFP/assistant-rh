"""Authenticated staging evidence and the existing delivery entry points."""

import argparse
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import release
from test_first_staging_rc import ENV, IMAGE, MANIFEST, SHA, TAG, staging_proof

RECORD = {"id": 1, "tag_name": TAG}
RAW = release.serialized(staging_proof())
BUNDLE = b"fixture bundle"
ASSETS = {
    release.MANIFEST_ASSET: release.serialized(MANIFEST),
    release.PLAN_ASSET: release.serialized({"prepared_candidate": MANIFEST["prepared_candidate"]}),
    release.RECIPE_ASSET: RAW,
    release.RECIPE_BUNDLE: BUNDLE,
}


class StagingRecipeTest(unittest.TestCase):
    def setUp(self):
        self.assets = ASSETS.copy()
        for name, kwargs in (
            ("asset", {"side_effect": lambda record, name: bool(self.assets.get(name))}),
            ("download", {"side_effect": lambda record, name: self.assets.get(name)}),
            ("release_for", {"return_value": RECORD}),
        ):
            mock = patch.object(release, name, **kwargs)
            setattr(self, name, mock.start())
            self.addCleanup(mock.stop)

    def test_verifier_uses_exact_workflow_ref_and_commit(self):
        def github_cli(args, **kwargs):
            self.assertEqual(args[:3], ("gh", "attestation", "verify"))
            self.assertEqual(Path(args[3]).read_bytes(), RAW)
            self.assertEqual(Path(args[5]).read_bytes(), BUNDLE)
            self.assertEqual(args[6:], (
                "--repo", release.REPOSITORY, "--signer-workflow", release.DELIVERY_WORKFLOW,
                "--source-ref", "refs/heads/main", "--source-digest", SHA, "--deny-self-hosted-runners",
            ))
            return subprocess.CompletedProcess(args, 0, "", "")

        with patch.object(release.subprocess, "run", side_effect=github_cli) as cli:
            self.assertEqual(release.delivery_validation(RECORD, MANIFEST), staging_proof())
        cli.assert_called_once()

    @patch.object(release, "command", side_effect=RuntimeError("signature rejected"))
    def test_signature_failure_fails_closed(self, verify):
        with self.assertRaisesRegex(RuntimeError, "signature rejected"):
            release.delivery_validation(RECORD, MANIFEST)
        verify.assert_called_once()

    @patch.object(release, "command")
    def test_missing_revoked_or_divergent_proof_is_never_accepted(self, verify):
        self.assets["revocation.json"] = b"revoked"
        self.assertIsNone(release.delivery_validation(RECORD, MANIFEST))
        del self.assets["revocation.json"]
        del self.assets[release.RECIPE_BUNDLE]
        self.assertIsNone(release.delivery_validation(RECORD, MANIFEST))
        self.assets[release.RECIPE_BUNDLE] = BUNDLE
        self.assets[release.RECIPE_ASSET] = release.serialized({**staging_proof(), "mode": "simulation"})
        with self.assertRaises(RuntimeError):
            release.delivery_validation(RECORD, MANIFEST)
        verify.assert_not_called()

    @patch.object(release, "api", return_value=[RECORD])
    @patch.object(release, "command")
    def test_promotion_selects_only_validated_first_rc_of_exact_sha_and_version(self, verify, api):
        self.assertEqual(release.find_candidate("v1.2.3", SHA)["api"]["digest"], IMAGE)
        for stable, sha in (("v1.2.4", SHA), ("v1.2.3", "f" * 40)):
            with self.subTest(stable=stable, sha=sha), self.assertRaisesRegex(RuntimeError, "No validated RC"):
                release.find_candidate(stable, sha)
        verify.assert_called_once()

    @patch.object(release, "complete")
    @patch.object(release, "resolve_tag", return_value=SHA)
    @patch.object(release, "command", return_value=SHA)
    def test_resume_only_finalizes_signed_first_rc_without_republishing(self, verify, resolve_tag, complete):
        env = {**ENV, "RELEASE_REGISTRY": release.STAGING_REGISTRY, "RELEASE_VALIDATORS": "operator"}
        with patch.dict(os.environ, env, clear=True), patch.object(Path, "is_file", return_value=True):
            release.publish()
            complete.assert_called_once_with(MANIFEST)
            self.assertEqual(verify.call_count, 2)  # git HEAD and attestation, no registry operations
            del self.assets[release.RECIPE_BUNDLE]
            with self.assertRaisesRegex(RuntimeError, "no valid signed recipe"):
                release.publish()
            del self.assets[release.MANIFEST_ASSET]
            with self.assertRaisesRegex(RuntimeError, "no published manifest"):
                release.publish()
        complete.assert_called_once()

    @patch.object(release, "complete")
    @patch.object(release, "resolve_tag", return_value=SHA)
    @patch.object(release, "command")
    def test_only_originating_workflow_run_can_record_the_result(self, verify, resolve_tag, complete):
        with tempfile.TemporaryDirectory() as temporary, patch.object(release, "upload") as upload:
            raw, bundle = Path(temporary, "proof"), Path(temporary, "bundle")
            raw.write_bytes(RAW)
            bundle.write_bytes(BUNDLE)
            args = argparse.Namespace(tag=TAG, proof=raw, bundle=bundle)
            del self.assets[release.RECIPE_BUNDLE]
            with patch.dict(os.environ, {**ENV, "GITHUB_RUN_ID": "101"}, clear=True):
                with self.assertRaisesRegex(RuntimeError, "another workflow run"):
                    release.record_staging_recipe(args)
            upload.assert_not_called()
            complete.assert_not_called()
            with patch.dict(os.environ, ENV, clear=True):
                release.record_staging_recipe(args)
            self.assertEqual([call.args[1] for call in upload.call_args_list], [release.RECIPE_ASSET, release.RECIPE_BUNDLE])
            complete.assert_called_once_with(MANIFEST)

    @patch.object(release, "resolve_tag", return_value=SHA)
    @patch.object(release, "command", return_value=SHA)
    def test_redeploy_checks_signed_original_before_reserving_new_publication(self, verify, resolve_tag):
        env = {**ENV, "DELIVERY_KEY": "900", "RELEASE_REGISTRY": release.STAGING_REGISTRY, "RELEASE_VALIDATORS": "operator"}
        with (
            patch.dict(os.environ, env, clear=True), patch.object(Path, "is_file", return_value=True),
            patch.object(release, "active_deployment", side_effect=RuntimeError("active deployment checked")) as active,
        ):
            with self.assertRaisesRegex(RuntimeError, "active deployment checked"):
                release.publish()
            active.assert_called_once_with("staging", TAG, "900", recovery=True)
            self.assertEqual(verify.call_count, 2)
            del self.assets[release.RECIPE_BUNDLE]
            with self.assertRaisesRegex(RuntimeError, "previously validated"):
                release.publish()
            active.assert_called_once()

    def test_redeploy_cannot_supersede_a_first_rc_still_being_attested(self):
        deployment = {"id": 7, "payload": {
            "coordinator": "tagged-release-v1", "tag": TAG, "staging_recipe_run_id": 100,
        }}
        for status in ("in_progress", "completed"):
            with (
                self.subTest(status=status), patch.dict(os.environ, {"GITHUB_RUN_ID": "101"}),
                patch.object(release, "api", side_effect=[
                    [deployment], [{"state": "in_progress"}], {"status": status},
                ]),
            ):
                if status == "completed":
                    self.assertEqual(release.active_deployment("staging", TAG, "101", recovery=True), deployment)
                else:
                    with self.assertRaisesRegex(RuntimeError, "still running"):
                        release.active_deployment("staging", TAG, "101", recovery=True)
