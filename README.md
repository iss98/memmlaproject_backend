# 수학 학습 플랫폼 백엔드

Python/FastAPI 백엔드입니다. Firebase Authentication 토큰을 검증하고 Firestore에서 계정, 그룹, 모델링 문제·세트·소그룹, 대화 및 진행 상황을 관리합니다. 모델링 데이터는 `modeling_problems`, `modeling_sets`, `modeling_subgroups` 컬렉션에 분리해 저장합니다. 단계별 선호도, 입력 상태, 개인 대화의 대기 종료 시각도 저장합니다. 문제 사진은 Google Cloud Storage에 저장합니다. 프런트엔드는 별도 저장소로 관리합니다.

기하 문제는 `geometry_problems`, `geometry_sets`, `geometry_attempts`에 저장합니다. 획별 도구·색·굵기와 지우기 이벤트, 제공된 도움은 각 학생 풀이 문서의 `events`, `helps` 하위 컬렉션에 기록합니다. 형광펜 획은 기록과 재생에는 포함하지만 손글씨 AI 전사 청크에서는 제외합니다. 문제 등록, Excel `.xlsx` 일괄 등록(한 번에 최대 200개), 그룹별 세트 배정, 학생 풀이와 교사 조회 API는 `/geometry` 아래에 있습니다. 학생에게는 교사용 풀이·정답 원문이 노출되지 않습니다.

문제 수정 API와 인지요소·오개념 목록의 등록·수정 API도 `/geometry` 아래에 있습니다. 목록은 `geometry_cognitive_attributes`, `geometry_misconceptions` 컬렉션에 저장하고 문제에는 목록 ID를 연결합니다. 난이도는 `easy`, `medium`, `difficult`만 허용합니다. Excel 등록에서는 미리 등록한 인지요소·오개념 이름을 `;`로 구분해 입력합니다.

형성평가의 AI 도움은 살아 있는 획을 시간·박스 거리로 청크화하고 청크별 PNG를 이미지 입력 모델로 전사한 뒤, 전사 텍스트와 문제 자료로 힌트·오류를 판단합니다. 모델의 오류 청크 ID를 서버가 저장한 좌표에 연결해 빨간 박스를 표시합니다. 기본 전사 모델은 `gpt-6.2-sol`, 판단 모델은 `gpt-6.2-astra`입니다. `OPENAI_API_KEY`를 설정하고 필요하면 `GEOMETRY_VISION_MODEL`, `GEOMETRY_REASONING_MODEL`로 변경하세요. AI 결과는 자동 채점의 확정 근거가 아니며 실험용으로 검증해야 합니다.

새 기하 세트는 형성·총괄 모두 문제 수가 4의 배수여야 합니다. 형성평가 세트는 등록된 학생에게 네 도움 유형을 학생별 4문제 주기로 배정합니다. 학생은 배정된 도움을 한 번 받은 뒤 문제를 제출하고 1~4점 도움 정도를 응답합니다. 도움 배정·수령, 제출과 응답은 그룹 결과 API에서 확인할 수 있습니다. 총괄평가는 도움 없이 문제마다 제출합니다.

도움을 받은 뒤에도 제출 전에는 손글씨 획과 지우기를 계속할 수 있습니다. 분석 중과 제출 후에는 수정할 수 없습니다. 정답은 계속 입력하고 제출할 수 있습니다. 기존 도움 요청을 다시 보내도 새 도움 기록을 만들지 않습니다.

배정된 세트는 `PUT /geometry/sets/{set_id}`로 수정합니다. 학생 풀이 기록이 없는 동안에는 이름·유형·문제 순서·참여 그룹을 바꿀 수 있고, 기록이 생긴 뒤에는 이름만 바꿀 수 있습니다. 문제 순서는 모든 학생에게 같고, 학생별 도움 유형의 시작 위치만 순환합니다.

교사용 풀이 상세 API는 최종 손글씨의 청크 박스, 각 청크의 획 ID·시간·분리 당시 쉬는 시간과 박스 거리, 적용된 기준값을 반환합니다. 대시보드는 평가와 학생을 기준으로 문제별 진행을 표시합니다.

새 손글씨 풀이의 `worksheet_layout`으로 학생·교사 화면과 OCR 이미지의 원래 비율을 보존합니다. 저장·이전 기록 호환 규칙은 [레이아웃 문서](docs/HANDWRITING_LAYOUT.md)를 따릅니다.

정의적 영역 설문은 `affective_factors`, `affective_surveys`, `affective_responses` 컬렉션을 사용합니다. 교사·관리자가 factor와 설문을 만들고 그룹을 배정합니다. 해당 그룹에 새로 들어온 학생도 자동으로 설문에 참여할 수 있습니다. 학생에게는 페이지별 문항 순서를 섞어서 보여 주며 마지막 페이지 저장 시 제출합니다. 구성과 현재 규칙은 주 작업 공간의 `AFFECTIVE_SURVEY.md`를 참조하세요.

MCCBA는 `/mccba` API와 `mccba_problems_v2`, `mccba_sessions_v2`, `mccba_hint_events_v2` 컬렉션을 사용합니다. 교사·관리자가 예시 JSON을 내려받고 같은 스키마의 문제를 여러 건 등록합니다. MCCBA가 배정된 그룹의 학생은 문제마다 15분 음성 풀이, 힌트 1~4, 전사, 회고 질문과 평정을 진행합니다. 문제 원본의 힌트·정답·참조 경로는 학생 목록 API에서 반환하지 않습니다. 음성은 `MCCBA_AUDIO_BUCKET` 또는 `IMAGE_BUCKET`에 `mccba-v2/` 경로로 저장합니다. `OPENAI_API_KEY`가 없으면 학생이 종료 후 전사문을 직접 입력할 수 있습니다. `MCCBA_LLM_PROVIDER=mock`은 데모 질문·평정이며 운영 모델을 사용하려면 `openai`/`google`과 모델 설정이 필요합니다. 자세한 범위는 `../MCCBA_MIGRATION.md`를 참조하세요.

본 문제 전 `/mccba/problems/{problem_id}/audio-check`에서 짧은 녹음을 전사해 목소리 입력을 확인합니다. 이 단계에는 15분 제한이 적용되지 않습니다. 문제별 이미지는 JSON 등록 후 별도로 첨부하며 `IMAGE_BUCKET`에 저장합니다. 학생 본인과 담당 교사·관리자는 인증된 `/mccba/sessions/{session_id}/audio`에서 풀이 녹음을 다시 들을 수 있습니다. 힌트 클릭 시각과 풀이 시작 후 경과 초는 별도 이벤트에 보관하고 회고 질문 생성에도 전달합니다.

관리자는 MCCBA 화면의 **MCCBA 참여 그룹**에서 기존 그룹을 배정하거나 해제할 수 있습니다. 다른 실험의 배정은 유지됩니다.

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

## 수학적 모델링 AI 동료

연구 자료의 LangGraph 흐름을 2·3번 문제의 개인 대화에 적용합니다. 학생이 메시지를 보내면 최근 발화에 맞춰 현실 관점 동료나 수학 관점 동료 한 명을 선택하고, 해당 동료가 한 번 답합니다. 1·4번 문제는 학생 세 명의 공동 대화입니다.

- 관리자·교사 화면의 **수학적 모델링 관리 → 문제 → 연결할 연구 과제**에서 8개 연구 과제를 선택할 수 있습니다. 새 문제는 **과제 이름과 문제 글 불러오기**로 5단계 공개 지문을 채운 뒤 저장합니다. 기존 문제에 과제를 연결할 때는 글과 사진을 그대로 편집할 수 있습니다. 저장한 문제 네 개로 세트를 만들고 관리자가 학생들을 소그룹에 배정하면 개인 대화를 사용할 수 있습니다.
- 백엔드 `.env`에 `OPENAI_API_KEY`를 설정하고 서버를 재시작하세요. 기본 모델은 `gpt-6-luna`이며 `AI_PEER_MODEL`로 변경할 수 있습니다. 키를 설정하기 전에는 개인 대화가 설정 대기 오류를 표시합니다.
- OpenAI 요청에는 같은 학생이 동일 문제에서 지금까지 나눈 개인 대화 일부, 현재까지 공개된 문제 글, 선택된 동료의 관련 참고자료가 들어갑니다. 계정 식별자, 표시 이름, 문제 사진은 요청에서 제외합니다. 모의 학생의 유형이나 발화는 실제 학생 대화에 추가하지 않습니다.
- AI 응답을 받은 뒤 학생 메시지와 동료 응답을 함께 저장합니다. 생성에 실패하면 학생 화면에 작성한 글을 남겨 다시 보낼 수 있습니다.

## 확인

`python -m unittest discover -s tests -v`

실제 Firebase 연결 확인: `python check_connection.py`

`PASSWORD_LOGIN_DISABLED`가 나오면 Firebase 콘솔의 **Authentication → Sign-in method → Email/Password**를 활성화한 뒤 다시 실행하세요. Web API key와 서비스 계정 JSON은 같은 Firebase 프로젝트의 값이어야 합니다.

서버 실행 후 `GET /health`가 `{"ok": true}`를 반환합니다.

로그인·갱신·API 토큰 검증에는 Firebase SDK의 시간 오차 옵션을 동일하게 30초 적용합니다. 로컬 로그인에서 `token_not_yet_valid`가 발생했던 원인과 검증 결과는 [시각 오차 수정 기록](docs/AUTH_CLOCK_SKEW.md)에 있습니다.

## Google Cloud 배포

저장소 루트의 `Dockerfile`로 Cloud Run에 배포합니다. `FIREBASE_WEB_API_KEY`, `FRONTEND_ORIGINS`(Netlify 사이트 주소), `IMAGE_BUCKET`을 설정합니다. Cloud Run 실행 계정에 Firestore와 Storage 접근 권한을 부여합니다. 개인 대화에는 `OPENAI_API_KEY`를 Cloud Run 비밀 환경 변수로 설정합니다.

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


새 형성평가 세트는 `feedback`, `box`, `question`, `image`를 순환 배정합니다(`scaffold_scheme_version=2`). 기존 세트는 과거 배정을 유지합니다. 모든 새 유형은 청크 OCR과 풀이 분석을 거치며, 질문과 이미지는 등록된 `steps`와 `hints`에서 선택합니다. 완성된 정답 청크를 확인하면 자동 제출하고 도움 정도 응답을 받습니다.

교사용 `/geometry/problems/import-scaffolds`는 multipart `file`(JSON/ZIP), `difficulty`(easy/medium/difficult)를 받습니다. ZIP에는 `pilot_scaffolds_4_v2.json`과 참조 이미지 폴더를 포함합니다. 파일의 옛 `.../scaffolds/<run>/hint_H1.png` 경로는 제공된 `scaffolding/<run>/hint_H1.png` 구조도 지원합니다. JSON 단독은 기존 업로드 이미지 ID를 사용합니다. JSON의 외부 목표 ID와 검증 메타데이터도 보존합니다. 모든 항목을 검증한 뒤 문제를 일괄 저장합니다.

이 업로드의 목표 인지요소·오개념은 기존 관리 분류와 연결하고 없으면 자동 등록합니다. 코드만 있으면 코드를 이름으로 사용하며, 선택적인 명칭·설명 입력 형식과 기존 분류 재사용 규칙은 [분류 자동 등록 문서](docs/GEOMETRY_IMPORT_CATALOGS.md)를 따릅니다.


MCCBA 마지막 후속 질문은 사용자 승인 프롬프트([전문](docs/MCCBA_FINAL_FOLLOWUP_PROMPT.md))를 사용합니다. 기본 질문과 첫 후속 질문 뒤에도 답변이 부족하면 원본 풀이 전사를 인용해 이유를 묻습니다. 실제 segment ID와 인용문을 검증하고, 근거가 없으면 인터뷰 답변 확인 질문으로 구분합니다. 첫 후속 질문의 기존 방식은 유지합니다. 공급자·모델·처리 시간·근거는 세션 metadata에 기록하며 교사 그룹 결과 API의 `interview_generation_history`로 확인합니다. 학생에게 내부 실행 기록을 보내지 않습니다.

`OPENAI_API_KEY`만 설정해도 MCCBA는 기본 `mock`입니다. 실제 모델은 `MCCBA_LLM_PROVIDER=openai`와 `MCCBA_OPENAI_MODEL`, 또는 `google`과 `MCCBA_GEMINI_MODEL`을 명시하고 서버를 재시작해야 합니다. 잘못된 공급자와 모델 호출 실패는 오류로 처리하며 조용히 데모로 전환하지 않습니다. 마지막 발문과 실행 경로 검증 결과는 [수정 기록](docs/MCCBA_INTERVIEW_UPDATE.md)을 참조하세요.
