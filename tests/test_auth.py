import os
import unittest
from unittest.mock import Mock, patch

from fastapi import HTTPException

from app.main import LoginIn, RefreshIn, login, refresh_session


class AuthTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
