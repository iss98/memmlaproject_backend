# 수학 학습 플랫폼 백엔드

Python/FastAPI 백엔드입니다. Firebase Authentication 토큰을 검증하고 Firestore에서 계정, 그룹, 모델링 문제·세트·소그룹, 대화 및 진행 상황을 관리합니다. 모델링 데이터는 `modeling_problems`, `modeling_sets`, `modeling_subgroups` 컬렉션에 분리해 저장합니다. 기하 문제 데이터는 추후 별도 컬렉션을 사용합니다. 문제 사진은 Google Cloud Storage에 저장합니다. 프런트엔드는 별도 저장소로 관리합니다.

## 로컬 실행

1. Firebase 프로젝트에서 Firestore 데이터베이스를 **Production mode**로 만들고, Authentication의 이메일/비밀번호 로그인 방식을 켭니다. 사진 업로드를 사용할 때 Cloud Storage 버킷도 만듭니다.
2. Firebase 콘솔의 **프로젝트 설정 → 서비스 계정**에서 관리자 서비스 계정 JSON을 내려받아 저장소 밖에 보관합니다.
3. `pip install -r requirements.txt`를 실행합니다.
4. `.env.example`을 `.env`로 복사합니다. `FIREBASE_WEB_API_KEY`에는 같은 Firebase 프로젝트의 Web API key를, `GOOGLE_APPLICATION_CREDENTIALS`에는 JSON 파일의 절대 경로를 적습니다. `FRONTEND_ORIGINS`에는 로컬 웹 주소(`localhost` 또는 `127.0.0.1`)를 유지합니다. 사진을 올릴 때만 `IMAGE_BUCKET` 값을 채웁니다. 서버와 최초 관리자 스크립트가 이 파일을 읽습니다.
5. `python check_connection.py`로 Firestore와 Firebase Authentication의 읽기 연결을 확인합니다.
6. `uvicorn app.main:app --reload --port 8000`을 실행합니다.
7. 최초 관리자 계정은 `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `ADMIN_NAME`을 현재 셸의 환경 변수로 설정한 뒤 `python bootstrap_admin.py`로 한 번 생성합니다.

Windows PowerShell에서 이 저장소 폴더를 연 뒤 실행하는 명령 예시:

```powershell
Copy-Item .env.example .env
# .env에 FIREBASE_WEB_API_KEY와 GOOGLE_APPLICATION_CREDENTIALS 경로를 입력
python -m pip install -r requirements.txt
python check_connection.py
python -m uvicorn app.main:app --reload --port 8000
```

이 작업 공간에는 `backend/.venv`가 준비되어 있으므로 `python` 명령이 연결되지 않으면 `.\.venv\Scripts\python.exe`로 바꿔 실행할 수 있습니다. `.env`와 서비스 계정 JSON은 Git에 올리지 않습니다.

아이디는 내부적으로 Firebase Authentication 이메일 `아이디@experiment.example.com`으로 변환됩니다.

프런트엔드는 Firebase에 직접 연결하지 않습니다. `POST /auth/login`에서 백엔드가 Firebase Authentication에 아이디·비밀번호를 확인하고, `POST /auth/refresh`에서 로그인 토큰을 갱신합니다. 나머지 API는 Firebase 토큰과 Firestore 사용자 프로필을 백엔드에서 검증합니다.

## 확인

`python -m unittest discover -s tests -v`

실제 Firebase 연결 확인: `python check_connection.py`

`PASSWORD_LOGIN_DISABLED`가 나오면 Firebase 콘솔의 **Authentication → Sign-in method → Email/Password**를 활성화한 뒤 다시 실행하세요. Web API key와 서비스 계정 JSON은 같은 Firebase 프로젝트의 값이어야 합니다.

서버 실행 후 `GET /health`가 `{"ok": true}`를 반환합니다.

## Google Cloud 배포

저장소 루트의 `Dockerfile`로 Cloud Run에 배포합니다. `FIREBASE_WEB_API_KEY`, `FRONTEND_ORIGINS`(Netlify 사이트 주소), `IMAGE_BUCKET`을 설정합니다. Cloud Run 실행 계정에 Firestore와 Storage 접근 권한을 부여합니다.

Firestore 규칙은 Firebase 콘솔의 **Firestore Database → Rules**에서 직접 설정합니다. 이 프로젝트는 Firestore를 브라우저에서 직접 읽지 않고 FastAPI를 통해서만 접근하므로, 클라이언트 접근 차단 규칙을 적용할 수 있습니다:

```text
rules_version = '2';
service cloud.firestore {
  match /databases/{database}/documents {
    match /{document=**} {
      allow read, write: if false;
    }
  }
}
```

백엔드의 Admin SDK는 이 규칙과 별도로 Google Cloud 서비스 계정 권한으로 Firestore에 접근합니다.

현재 AI 참여자 답변은 간단한 규칙 기반입니다. 실제 LangChain/LangGraph 동작은 이후 실험 규칙에 맞춰 구현합니다.
