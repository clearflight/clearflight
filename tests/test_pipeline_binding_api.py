"""2.9.3 review 🟡8, API level: a binding with both name and path must be a 422.

The service already rejects it, but only after routing: the caller saw
`400 Invalid pipeline definition` and had to read the message to learn which field was wrong.
A request-body problem belongs in the validation layer, where the field name comes back with it.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _harness import SETTINGS  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from clearflight.api.app import create_app  # noqa: E402

TOKEN = "pipeline-ref-operator-token"


class TestPipelineBindingValidation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(SETTINGS)
        cls.client = TestClient(cls.app)
        cls.client.__enter__()
        cls._saved = SETTINGS.auth_token
        SETTINGS.auth_token = TOKEN

    @classmethod
    def tearDownClass(cls):
        SETTINGS.auth_token = cls._saved
        cls.client.__exit__(None, None, None)

    def _put(self, pipelines):
        return self.client.put(
            "/api/v1/components/sample-app/pipelines",
            json={"pipelines": pipelines},
            headers={"Authorization": f"Bearer {TOKEN}"})

    def test_both_keys_is_422(self):
        r = self._put([{"name": "workflow-A", "path": "/tmp/workflow-B.yml"}])
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(r.json()["error"]["code"], "validation_error")

    def test_neither_key_is_422(self):
        r = self._put([{"env": "prod"}])
        self.assertEqual(r.status_code, 422, r.text)

    def test_one_key_still_reaches_the_handler(self):
        """Sanity: the rule must not reject the shapes the UI sends."""
        r = self._put([{"name": "does-not-exist"}])
        # 404 (no such component in this app) or 400 (no such workflow) both mean the body was
        # accepted and the request reached the handler.
        self.assertIn(r.status_code, (400, 404), r.text)


if __name__ == "__main__":
    unittest.main()
