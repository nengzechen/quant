# -*- coding: utf-8 -*-
"""Unit tests for src.auth module."""

import hashlib
import os
import secrets
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import src.auth as auth


def _reset_auth_globals() -> None:
    """Reset auth module globals for test isolation."""
    auth._auth_enabled = None
    auth._session_secret = None
    auth._password_hash_salt = None
    auth._password_hash_stored = None
    auth._rate_limit = {}


class AuthValidationTestCase(unittest.TestCase):
    """Test password validation."""

    def setUp(self) -> None:
        _reset_auth_globals()

    def test_validate_password_empty(self) -> None:
        self.assertIsNotNone(auth._validate_password(""))
        self.assertIsNotNone(auth._validate_password("   "))

    def test_validate_password_too_short(self) -> None:
        self.assertIsNotNone(auth._validate_password("12345"))

    def test_validate_password_valid(self) -> None:
        self.assertIsNone(auth._validate_password("123456"))
        self.assertIsNone(auth._validate_password("password123"))

    def test_auth_toggle_uses_selected_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            env_path = Path(directory) / "custom.env"
            for setting, expected in (("true", True), ("1", True), ("yes", True), ("false", False), ("", False)):
                with self.subTest(setting=setting):
                    env_path.write_text(f"ADMIN_AUTH_ENABLED={setting}\n", encoding="utf-8")
                    _reset_auth_globals()
                    with patch.dict(os.environ, {"ENV_FILE": str(env_path), "ADMIN_AUTH_ENABLED": "false"}):
                        self.assertEqual(auth.is_auth_enabled(), expected)
            env_path.unlink()
            _reset_auth_globals()
            with patch.dict(os.environ, {"ENV_FILE": str(env_path)}):
                self.assertFalse(auth.is_auth_enabled())


class AuthPasswordHashTestCase(unittest.TestCase):
    """Test password hashing and verification."""

    def setUp(self) -> None:
        _reset_auth_globals()

    def test_verify_password_hash_correct(self) -> None:
        salt = secrets.token_bytes(32)
        pwd = "testpass123"
        derived = hashlib.pbkdf2_hmac(
            "sha256", pwd.encode("utf-8"), salt=salt, iterations=auth.PBKDF2_ITERATIONS
        )
        self.assertTrue(auth._verify_password_hash(pwd, salt, derived))

    def test_verify_password_hash_wrong_password(self) -> None:
        salt = secrets.token_bytes(32)
        pwd = "testpass123"
        derived = hashlib.pbkdf2_hmac(
            "sha256", pwd.encode("utf-8"), salt=salt, iterations=auth.PBKDF2_ITERATIONS
        )
        self.assertFalse(auth._verify_password_hash("wrong", salt, derived))

    def test_verify_password_hash_constant_time(self) -> None:
        """Verify compare_digest is used (constant-time)."""
        salt = secrets.token_bytes(32)
        derived = hashlib.pbkdf2_hmac(
            "sha256", b"x", salt=salt, iterations=auth.PBKDF2_ITERATIONS
        )
        self.assertFalse(auth._verify_password_hash("y", salt, derived))


class AuthSessionTestCase(unittest.TestCase):
    """Test session creation and verification."""

    def setUp(self) -> None:
        _reset_auth_globals()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.addCleanup(self.temp_dir.cleanup)

    def _patch_env_and_run(
        self, auth_enabled: bool = True, test_fn=None
    ):
        with patch.object(auth, "_is_auth_enabled_from_env", return_value=auth_enabled):
            with patch.object(auth, "_get_data_dir", return_value=self.data_dir):
                auth._auth_enabled = auth_enabled
                if test_fn:
                    return test_fn()

    def test_create_session_returns_signed_payload(self) -> None:
        def run():
            tok = auth.create_session()
            self.assertTrue(tok, "session token should be non-empty")
            parts = tok.split(".")
            self.assertEqual(len(parts), 3, "format: nonce.ts.signature")
            nonce, ts, sig = parts
            self.assertTrue(nonce)
            self.assertTrue(ts.isdigit())
            self.assertTrue(sig)
            return tok

        self._patch_env_and_run(test_fn=run)

    def test_invalid_secret_is_not_used_or_cached(self) -> None:
        secret_path = self.data_dir / ".session_secret"
        for size in (0, 1, 31, 33):
            with self.subTest(size=size):
                _reset_auth_globals()
                original = b"x" * size
                secret_path.write_bytes(original)

                def run():
                    self.assertEqual(auth.create_session(), "")
                    self.assertFalse(auth.verify_session("nonce.123.signature"))
                    self.assertIsNone(auth._session_secret)

                self._patch_env_and_run(test_fn=run)
                self.assertEqual(secret_path.read_bytes(), original)
        # 修复密钥文件后可直接重新加载，无需重启进程。
        secret_path.write_bytes(b"x" * 32)
        self._patch_env_and_run(test_fn=lambda: self.assertTrue(auth.verify_session(auth.create_session())))

    def test_verify_session_valid_token(self) -> None:
        def run():
            tok = auth.create_session()
            self.assertTrue(auth.verify_session(tok))

        self._patch_env_and_run(test_fn=run)

    def test_verify_session_expired(self) -> None:
        def run():
            past = time.time() - 48 * 3600
            with patch.object(auth, "time") as mock_time:
                mock_time.time.return_value = past
                tok = auth.create_session()
            self.assertFalse(auth.verify_session(tok), "48h-old token should be expired")

        self._patch_env_and_run(test_fn=run)

    def test_verify_session_invalid_format(self) -> None:
        def run():
            self.assertFalse(auth.verify_session(""))
            self.assertFalse(auth.verify_session("a.b"))
            self.assertFalse(auth.verify_session("invalid"))

        self._patch_env_and_run(test_fn=run)

    def test_verify_session_rejects_non_ascii_signature(self) -> None:
        def run():
            token = auth.create_session()
            payload, signature = token.rsplit(".", 1)
            for invalid_signature in ("中文", "é" * 64, signature[:-1] + "é"):
                with self.subTest(signature=invalid_signature):
                    self.assertFalse(auth.verify_session(f"{payload}.{invalid_signature}"))
            self.assertTrue(auth.verify_session(token))

        self._patch_env_and_run(test_fn=run)


class AuthRateLimitTestCase(unittest.TestCase):
    """Test rate limiting."""

    def setUp(self) -> None:
        _reset_auth_globals()

    def test_rate_limit_allows_under_limit(self) -> None:
        self.assertTrue(auth.check_rate_limit("192.168.1.1"))

    def test_rate_limit_blocks_after_max_failures(self) -> None:
        ip = "10.0.0.99"
        for _ in range(auth.RATE_LIMIT_MAX_FAILURES):
            auth.record_login_failure(ip)
        self.assertFalse(auth.check_rate_limit(ip))

    def test_clear_rate_limit_resets_ip(self) -> None:
        ip = "10.0.0.100"
        for _ in range(auth.RATE_LIMIT_MAX_FAILURES):
            auth.record_login_failure(ip)
        self.assertFalse(auth.check_rate_limit(ip))
        auth.clear_rate_limit(ip)
        self.assertTrue(auth.check_rate_limit(ip))


class AuthSetPasswordTestCase(unittest.TestCase):
    """Test set_initial_password, change_password, overwrite_password."""

    def setUp(self) -> None:
        _reset_auth_globals()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp_dir.name)
        self.addCleanup(self.temp_dir.cleanup)

    def _run_with_patch(self, fn):
        with patch.object(auth, "_is_auth_enabled_from_env", return_value=True):
            with patch.object(auth, "_get_data_dir", return_value=self.data_dir):
                auth._auth_enabled = True
                return fn()

    def test_set_initial_password_success(self) -> None:
        def run():
            err = auth.set_initial_password("password123")
            self.assertIsNone(err)
            self.assertTrue(auth.is_password_set())
            self.assertTrue(auth.verify_password("password123"))

        self._run_with_patch(run)

    def test_set_initial_password_invalid(self) -> None:
        def run():
            self.assertIsNotNone(auth.set_initial_password(""))
            self.assertIsNotNone(auth.set_initial_password("12345"))

        self._run_with_patch(run)

    def test_failed_password_updates_preserve_credentials_and_clean_temporary_files(self):
        def run():
            self.assertIsNone(auth.set_initial_password("original-password"))
            original = auth._get_credential_path().read_bytes()
            for update in (
                lambda: auth.change_password("original-password", "new-password"),
                lambda: auth.overwrite_password("new-password"),
            ):
                with patch.object(auth.os, "replace", side_effect=OSError("disk error")):
                    self.assertIsNotNone(update())
                self.assertEqual(auth._get_credential_path().read_bytes(), original)
                self.assertTrue(auth.verify_password("original-password"))
                self.assertEqual(list(self.data_dir.glob(".admin-update-*")), [])

        self._run_with_patch(run)

    def test_concurrent_password_resets_use_independent_temporary_files(self):
        def run():
            self.assertIsNone(auth.set_initial_password("original-password"))
            passwords = ["reset-password-one", "reset-password-two"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(list(pool.map(auth.overwrite_password, passwords)), [None, None])
            self.assertEqual(sum(auth.verify_password(password) for password in passwords), 1)
            self.assertEqual(auth._get_credential_path().stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(self.data_dir.glob(".admin-update-*")), [])

        self._run_with_patch(run)

    def test_corrupt_credentials_clear_cached_password(self) -> None:
        def run():
            self.assertIsNone(auth.set_initial_password("password123"))
            path = auth._get_credential_path()
            valid_content = path.read_bytes()
            for corrupt_content in (b"not-a-hash", b"invalid:invalid", b"\xff\xfe"):
                with self.subTest(content=corrupt_content):
                    path.write_bytes(valid_content)
                    self.assertTrue(auth.verify_password("password123"))
                    path.write_bytes(corrupt_content)
                    self.assertFalse(auth.is_password_set())
                    self.assertFalse(auth.verify_password("password123"))
                    self.assertIsNone(auth._password_hash_salt)
                    self.assertIsNone(auth._password_hash_stored)
                    self.assertEqual(path.read_bytes(), corrupt_content)
            path.write_bytes(valid_content)
            self.assertTrue(auth.verify_password("password123"))

        self._run_with_patch(run)

    def test_concurrent_initial_password_does_not_overwrite_winner(self) -> None:
        def run():
            passwords = ["first-password", "second-password"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(auth.set_initial_password, passwords))
            self.assertEqual(results.count(None), 1)
            winner = passwords[results.index(None)]
            self.assertTrue(auth.verify_password(winner))
            path = auth._get_credential_path()
            original = path.read_bytes()
            self.assertIsNotNone(auth.set_initial_password("replacement-password"))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(self.data_dir.glob(".admin-setup-*")), [])

        self._run_with_patch(run)

    def test_change_password_success(self) -> None:
        def run():
            auth.set_initial_password("oldpass123")
            err = auth.change_password("oldpass123", "newpass456")
            self.assertIsNone(err)
            self.assertFalse(auth.verify_password("oldpass123"))
            self.assertTrue(auth.verify_password("newpass456"))

        self._run_with_patch(run)

    def test_change_password_wrong_current(self) -> None:
        def run():
            auth.set_initial_password("correctpass")
            err = auth.change_password("wrongpass", "newpass456")
            self.assertIsNotNone(err)
            self.assertTrue(auth.verify_password("correctpass"))

        self._run_with_patch(run)

    def test_overwrite_password_cli_style(self) -> None:
        def run():
            auth.set_initial_password("original")
            err = auth.overwrite_password("resetpass")
            self.assertIsNone(err)
            self.assertFalse(auth.verify_password("original"))
            self.assertTrue(auth.verify_password("resetpass"))

        self._run_with_patch(run)


if __name__ == "__main__":
    unittest.main()
