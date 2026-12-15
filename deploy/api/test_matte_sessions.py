"""Verify the boundary of the staging-only ProConnect client without external requests."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.request import Request

import matte_sessions as recipe


class MatteSessionTests(unittest.TestCase):
    def test_refuses_redirect_to_another_service_and_refuses_cross_origin_replay(self):
        handler = recipe.StagingRedirect()
        original = Request(recipe.TEST_IDP + "/login", data=b"synthetic=fixture")
        for destination, status in (("https://example.test/unexpected", 302), (recipe.FEDERATION + "/callback", 307)):
            with self.subTest(destination=destination, status=status), self.assertRaises(recipe.RecipeError):
                handler.redirect_request(original, None, status, "", {}, destination)
        redirect = handler.redirect_request(original, None, 303, "", {}, recipe.STAGING + "/api/v1.0/callback/")
        self.assertEqual(redirect.get_method(), "GET")
        self.assertIsNone(redirect.data)

    def test_refuses_if_identity_file_is_group_readable(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(recipe, "CONFIG", Path(temporary, "identities.json")):
            recipe.CONFIG.write_text("[]")
            os.chmod(recipe.CONFIG, 0o640)
            with self.assertRaises(recipe.RecipeError):
                recipe.load_identities()


if __name__ == "__main__":
    unittest.main()
