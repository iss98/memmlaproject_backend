"""Read-only checks of local Firestore, Admin Auth and password login settings."""

import uuid

import httpx

from firebase_admin import auth

from app.main import db, firebase_api_key


def main():
    try:
        store = db()
        next(store.collection("users").limit(1).stream(), None)
        print(f"Firestore 연결 성공: {store.project}")
        auth.list_users(max_results=1)
        print("Firebase Authentication 관리자 연결 성공")
        key = firebase_api_key()
        response = httpx.post(
            "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
            params={"key": key},
            json={"email": f"connection-check-{uuid.uuid4().hex}@example.com",
                  "password": uuid.uuid4().hex, "returnSecureToken": True},
            timeout=10.0,
        )
        code = response.json().get("error", {}).get("message", "")
        if code in {"PASSWORD_LOGIN_DISABLED", "OPERATION_NOT_ALLOWED"}:
            print("이메일/비밀번호 로그인 비활성화: Firebase 콘솔 > Authentication > Sign-in method에서 Email/Password를 켜세요.")
            raise SystemExit(1)
        if response.status_code != 400 or code not in {"INVALID_LOGIN_CREDENTIALS", "EMAIL_NOT_FOUND", "INVALID_PASSWORD"}:
            print(f"이메일/비밀번호 로그인 설정 확인 실패: HTTP {response.status_code}, {code.split(':')[0]}")
            raise SystemExit(1)
        print("Firebase 이메일/비밀번호 로그인 API key 확인 성공")
    except httpx.RequestError:
        print("Firebase 로그인 API 연결 실패")
        raise SystemExit(1) from None
    except Exception as exc:
        print(f"연결 확인 실패: {type(exc).__name__}")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
