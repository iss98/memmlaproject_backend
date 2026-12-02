# 실험 통합 플랫폼 백엔드

Python/FastAPI 백엔드입니다. Firebase Authentication 토큰을 검증하고 Firestore에서 계정, GROUP, 소그룹, 실험 세트, 대화 및 진행 상황을 관리합니다. 문제 사진은 Google Cloud Storage에 저장합니다. 프런트엔드는 별도 저장소로 관리합니다.

## 로컬 실행

1. Firebase 프로젝트에서 이메일/비밀번호 인증과 Firestore를 준비합니다. Cloud Storage 버킷도 만듭니다.
2. Google Application Default Credentials를 설정합니다. 로컬에서는 `GOOGLE_APPLICATION_CREDENTIALS`를 서비스 계정 JSON 경로로 지정할 수 있습니다. 인증 파일은 저장소에 넣지 않습니다.
3. `pip install -r requirements.txt`를 실행합니다.
4. `FRONTEND_ORIGINS=http://localhost:5173`, `IMAGE_BUCKET=<버킷 이름>`을 설정합니다.
5. `uvicorn app.main:app --reload --port 8000`을 실행합니다.
6. 최초 관리자 계정은 `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `ADMIN_NAME`을 설정한 뒤 `python bootstrap_admin.py`로 한 번 생성합니다.

아이디는 내부적으로 Firebase Authentication 이메일 `아이디@experiment.example.com`으로 변환됩니다.

## 확인

`python -m unittest discover -s tests -v`

서버 실행 후 `GET /health`가 `{"ok": true}`를 반환합니다.

## Google Cloud 배포

저장소 루트의 `Dockerfile`로 Cloud Run에 배포합니다. `FRONTEND_ORIGINS`에는 Netlify 사이트 주소, `IMAGE_BUCKET`에는 사진 버킷 이름을 설정합니다. Cloud Run 실행 계정에 Firestore와 Storage 접근 권한을 부여합니다.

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
