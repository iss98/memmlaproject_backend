# 로컬 로그인 시각 오차 수정

2026-12-18 로컬 로그인에서 `인증 결과를 확인할 수 없습니다.`와 HTTP 502가 반복되었다. 서버 로그의 원인은 `token_not_yet_valid (InvalidIdTokenError)`였다. Firebase의 비밀번호 로그인 응답을 받은 뒤 토큰 검증 단계에서 실패한 것이다.

`app/main.py`의 `AUTH_CLOCK_SKEW_SECONDS=30`을 로그인·갱신과 인증된 API 요청의 `verify_id_token`에 동일하게 적용한다. Firebase SDK 기본값 0초에서 작은 서버 시각 차이도 실패하던 것을 SDK가 제공하는 제한된 시간 오차 옵션으로 처리한다. 서명·대상 프로젝트·발급자 검증은 그대로 수행한다. 이 옵션은 SDK 규칙에 따라 발급 시각과 만료 시각 모두에 30초 오차를 허용한다.

공식 문서: [Firebase Python Admin SDK verify_id_token](https://firebase.google.com/docs/reference/admin/python/firebase_admin.auth#verify_id_token). 허용 가능한 옵션 범위는 0~60초이다.

검증은 외부 계정 생성이나 실제 로그인 자격 증명 없이 로컬 임시 RSA 키로 서명한 토큰과 실제 Firebase Admin SDK를 사용한다. 1·5·30초 미래의 발급 시각은 로그인 검증과 일반 API 인증에서 모두 통과한다. 31초 미래 발급, 31초 이상 만료, 잘못된 서명·대상 프로젝트·발급자는 거부한다. 토큰이나 예외 원문을 로그에 남기지 않는 기존 검사도 유지한다.

`python -m unittest discover -s tests`에서 전체 98개 테스트가 통과했다. 로컬 백엔드를 재시작하고 `/health`와 프런트엔드 HTTP 200을 확인했다. 운영 배포는 수행하지 않았다.
