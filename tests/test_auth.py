import os
import json
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import firebase_admin
from firebase_admin import auth
from google.auth import jwt
from google.auth.credentials import AnonymousCredentials
from google.auth.crypt import RSASigner
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import main
from app.main import LoginIn, RefreshIn, login, refresh_session
from test_peer_chat import MemoryFirestore, transactional


class AuthTests(unittest.TestCase):
    def test_verification_diagnostics_never_log_token_or_exception_values(self):
        with patch.object(main.auth, "verify_id_token", side_effect=ValueError("Token used too early private-value")), self.assertLogs(main.logger, level="WARNING") as logs:
            with self.assertRaises(HTTPException) as caught:
                main.verify_login_token("private-token")
        self.assertEqual(caught.exception.status_code, 502)
        self.assertIn("token_not_yet_valid", logs.output[0])
        self.assertNotIn("private-value", logs.output[0])
        self.assertNotIn("private-token", logs.output[0])

    @patch.dict(os.environ, {"FIREBASE_WEB_API_KEY": "test-key"})
    @patch("app.main.auth_profile")
    @patch("app.main.auth.verify_id_token")
    @patch("app.main.db")
    @patch("app.main.httpx.post")
    def test_login_checks_firebase_and_registered_profile(self, request, _db, verify, profile):
        request.return_value = Mock(status_code=200)
        request.return_value.json.return_value = {
            "idToken": "id-token", "refreshToken": "refresh-token", "expiresIn": "3600", "localId": "uid-1"
        }
        verify.return_value = {"uid": "uid-1"}
        result = login(LoginIn(username="Student1", password="secret"))
        self.assertEqual(result["id_token"], "id-token")
        self.assertEqual(result["expires_in"], 3600)
        profile.assert_called_once_with("uid-1")
        self.assertEqual(request.call_args.kwargs["json"]["email"], "student1@experiment.example.com")
        self.assertIn("accounts:signInWithPassword", request.call_args.args[0])

    @patch.dict(os.environ, {"FIREBASE_WEB_API_KEY": "test-key"})
    @patch("app.main.httpx.post")
    def test_wrong_password_is_not_accepted(self, request):
        request.return_value = Mock(status_code=400)
        with self.assertRaises(HTTPException) as caught:
            login(LoginIn(username="student1", password="wrong"))
        self.assertEqual(caught.exception.status_code, 401)

    @patch.dict(os.environ, {"FIREBASE_WEB_API_KEY": "test-key"})
    @patch("app.main.auth_profile")
    @patch("app.main.auth.verify_id_token")
    @patch("app.main.db")
    @patch("app.main.httpx.post")
    def test_refresh_checks_same_user_and_profile(self, request, _db, verify, profile):
        request.return_value = Mock(status_code=200)
        request.return_value.json.return_value = {
            "id_token": "new-id", "refresh_token": "new-refresh", "expires_in": "3600", "user_id": "uid-1"
        }
        verify.return_value = {"uid": "uid-1"}
        result = refresh_session(RefreshIn(refresh_token="old-refresh"))
        self.assertEqual(result["refresh_token"], "new-refresh")
        profile.assert_called_once_with("uid-1")
        self.assertEqual(request.call_args.kwargs["data"]["grant_type"], "refresh_token")


class SignedTokenClockTests(unittest.TestCase):
    """Exercise actual Firebase signature and claim checks with local test keys."""

    @classmethod
    def setUpClass(cls):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        public = key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.signer = RSASigner.from_string(private, key_id="local-test-key")
        cls.certificates = json.dumps({"local-test-key": public.decode()}).encode()
        cls.test_app = firebase_admin.initialize_app(AnonymousCredentials(), {"projectId": "clock-test"}, name="clock-test")
        cls.client = auth._get_client(cls.test_app)

    @classmethod
    def tearDownClass(cls):
        firebase_admin.delete_app(cls.test_app)

    def setUp(self):
        self.now = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp())
        self.enterContext(patch("google.auth._helpers.utcnow", return_value=datetime(2026, 1, 1)))
        self.enterContext(patch.object(self.client._token_verifier, "request",
            return_value=SimpleNamespace(status=200, data=self.certificates)))
        actual_verify = auth.verify_id_token
        self.enterContext(patch.object(main.auth, "verify_id_token",
            side_effect=lambda token, **kwargs: actual_verify(token, app=self.test_app, **kwargs)))
        self.enterContext(patch.object(main, "db", return_value=MemoryFirestore({("users", "student"): {"role": "student"}})))

    def token(self, **claims):
        payload = {"sub": "student", "aud": "clock-test", "iss": "https://securetoken.google.com/clock-test",
                   "iat": self.now, "exp": self.now + 3600, **claims}
        return jwt.encode(self.signer, payload).decode()

    def test_small_future_issue_time_works_at_login_and_authenticated_requests(self):
        for offset in (1, 5, 30):
            token = self.token(iat=self.now + offset)
            with self.subTest(offset=offset):
                self.assertEqual(main.verify_login_token(token)["uid"], "student")
                self.assertEqual(main.principal(f"Bearer {token}")["id"], "student")

    def test_large_skew_expired_wrong_project_and_invalid_signature_stay_rejected(self):
        token = self.token()
        header, payload, signature = token.split(".")
        bad_signature = f"{header}.{payload}.{'A' if signature[0] != 'A' else 'B'}{signature[1:]}"
        for invalid in (self.token(iat=self.now + 31), self.token(iat=self.now - 3600, exp=self.now - 31),
                        self.token(aud="wrong-project"), self.token(iss="https://wrong-issuer.example"), bad_signature):
            with self.subTest(), self.assertLogs(main.logger, level="WARNING"):
                with self.assertRaises(HTTPException) as caught:
                    main.verify_login_token(invalid)
                self.assertEqual(caught.exception.status_code, 502)
                with self.assertRaises(HTTPException) as caught:
                    main.principal(f"Bearer {invalid}")
                self.assertEqual(caught.exception.status_code, 401)


class DemographicsTests(unittest.TestCase):
    path = "/me/demographics"
    headers = {"Authorization": "Bearer test-token"}

    def setUp(self):
        self.client = TestClient(main.app)
        self.student = {"role": "student", "grade": 7, "group_id": "group", "display_name": "Student"}
        self.teacher = {"role": "teacher", "gender": "female", "group_ids": ["group"]}
        self.student_ref = ("users", "student")
        self.teacher_ref = ("users", "teacher")
        self.store = MemoryFirestore({self.student_ref: dict(self.student), self.teacher_ref: dict(self.teacher),
                                      ("groups", "group"): {"name": "Class"}})
        self.enterContext(patch.object(main, "db", return_value=self.store))
        self.enterContext(patch.object(main.cloud_firestore, "transactional", transactional))
        self.verify = self.enterContext(patch.object(main.auth, "verify_id_token", return_value={"uid": "student"}))

    def test_only_fills_missing_field_and_keeps_user_scope_on_retry(self):
        result = self.client.post(self.path, headers=self.headers,
                                  json={"grade": 9, "gender": "male", "id": "teacher"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"id": "student", **self.student, "gender": "male"})
        retry = self.client.post(self.path, headers=self.headers, json={"grade": 10, "gender": "other"})
        self.assertEqual(retry.json(), result.json())
        self.assertEqual(self.store.documents[self.student_ref], {**self.student, "gender": "male"})
        self.assertEqual(self.store.documents[self.teacher_ref], self.teacher)

    def test_validates_missing_fields_and_staff_grade_option(self):
        self.assertEqual(self.client.post(self.path, json={"grade": 8, "gender": "other"}).status_code, 401)
        for grade, gender in ((0, "male"), (True, "male"), (13, "male"), (8, "invalid")):
            with self.subTest(grade=grade, gender=gender):
                response = self.client.post(self.path, headers=self.headers, json={"grade": grade, "gender": gender})
                self.assertEqual(response.status_code, 422)
        self.verify.return_value = {"uid": "teacher"}
        result = self.client.post(self.path, headers=self.headers, json={"grade": 0, "gender": "prefer_not_to_say"})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json(), {"id": "teacher", **self.teacher, "grade": 0})

    def test_teacher_group_responses_exclude_demographics(self):
        self.store.documents[self.student_ref] = {**self.student, "gender": "other"}
        self.verify.return_value = {"uid": "teacher"}
        for path in ("/groups/group/results", "/geometry/groups/group/results", "/affective/editor"):
            with self.subTest(path=path):
                result = self.client.get(path, headers=self.headers)
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()["students"], [{"id": "student", "role": "student",
                                                               "display_name": "Student", "group_id": "group"}])


if __name__ == "__main__":
    unittest.main()
