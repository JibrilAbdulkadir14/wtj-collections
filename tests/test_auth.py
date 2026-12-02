import json
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import SafetyStop
from runner import create_client, safe_exception


class FakeClient:
    instances = []
    account = "jibr.il_"

    def __init__(self):
        self.calls = []
        self.two_factor_code_handler = None
        FakeClient.instances.append(self)

    def set_settings(self, settings):
        self.calls.append(("settings", settings))

    def login(self, username, password):
        self.calls.append(("login", username, password))

    def login_by_sessionid(self, sessionid):
        self.calls.append(("sessionid", sessionid))

    def account_info(self):
        return types.SimpleNamespace(username=self.account)


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        FakeClient.instances = []
        FakeClient.account = "jibr.il_"
        package = types.ModuleType("instagrapi")
        package.Client = FakeClient
        extractors = types.ModuleType("instagrapi.extractors")
        extractors.extract_media_v1 = lambda value: value
        self.modules = patch.dict(sys.modules, {
            "instagrapi": package,
            "instagrapi.extractors": extractors,
        })
        self.modules.start()
        self.addCleanup(self.modules.stop)

    def test_session_only_is_reused_without_password_login(self):
        with patch.dict(os.environ, {"IG_USERNAME": "jibr.il_", "IG_SESSION": json.dumps({"key": "value"})}, clear=True):
            create_client()
        self.assertEqual(FakeClient.instances[0].calls, [("settings", {"key": "value", "tls_verify": True})])

    def test_password_login_and_challenge_stop(self):
        with patch.dict(os.environ, {"IG_USERNAME": "jibr.il_", "IG_PASSWORD": "example"}, clear=True):
            create_client()
        client = FakeClient.instances[0]
        self.assertEqual(client.calls, [("login", "jibr.il_", "example")])
        with self.assertRaises(SafetyStop):
            client.challenge_code_handler("jibr.il_", "challenge")
        with self.assertRaises(SafetyStop):
            client.two_factor_code_handler("jibr.il_", "challenge")

    def test_rejects_wrong_account_and_missing_credentials(self):
        with patch.dict(os.environ, {"IG_USERNAME": "other", "IG_PASSWORD": "example"}, clear=True):
            with self.assertRaises(SafetyStop):
                create_client()
        with patch.dict(os.environ, {"IG_USERNAME": "jibr.il_"}, clear=True):
            with self.assertRaises(SafetyStop):
                create_client()
        self.assertEqual(FakeClient.instances, [])

    def test_invalid_json_and_mismatched_logged_in_account_stop(self):
        with patch.dict(os.environ, {"IG_USERNAME": "jibr.il_", "IG_SESSION": "[]"}, clear=True):
            with self.assertRaises(SafetyStop):
                create_client()
        FakeClient.account = "other"
        with patch.dict(os.environ, {"IG_USERNAME": "jibr.il_", "IG_SESSION": "{}"}, clear=True):
            with self.assertRaises(SafetyStop):
                create_client()

    def test_raw_session_id_is_accepted_without_password_login(self):
        raw_session = "123456" + "x" * 40
        with patch.dict(os.environ, {"IG_USERNAME": "jibr.il_", "IG_SESSION": raw_session}, clear=True):
            create_client()
        self.assertEqual(FakeClient.instances[0].calls, [("sessionid", raw_session)])

    def test_failed_session_never_falls_back_to_password_login(self):
        with patch.object(FakeClient, "account_info", side_effect=RuntimeError("private cookie data")):
            with patch.dict(os.environ, {"IG_USERNAME": "jibr.il_", "IG_SESSION": "{}", "IG_PASSWORD": "secret"}, clear=True):
                with self.assertRaises(SafetyStop) as stopped:
                    create_client()
        self.assertNotIn("private cookie data", str(stopped.exception))
        self.assertEqual(FakeClient.instances[0].calls, [("settings", {"tls_verify": True})])

    def test_exception_summary_does_not_echo_partial_secrets(self):
        summary = safe_exception(RuntimeError("cookie=session-secret password=secret"))
        self.assertEqual(summary, "RuntimeError")
        class FakeRateLimit(Exception):
            code = 429
        self.assertEqual(safe_exception(FakeRateLimit("session-secret")), "FakeRateLimit, HTTP 429")


if __name__ == "__main__":
    unittest.main()
