# 기하 스캐폴딩 업로드의 인지요소·오개념

`/geometry/problems/import-scaffolds`의 JSON/ZIP 업로드는 각 문제의 목표 인지요소·오개념을 관리 분류에 연결한다. 기존 `schema_version: 2` 파일을 그대로 사용할 수 있다.

- `teacher.target_cognitive_element_ids`, `teacher.target_misconception_ids`만 있으면 기존 분류의 문서 ID·원본 ID·이름을 비교한다. 없으면 코드를 이름으로 등록하고 설명은 빈 값으로 둔다.
- 선택적으로 아래 객체 배열을 `teacher` 안에 넣으면 명칭·설명도 등록한다. 객체의 ID는 목표 ID 배열에 자동 포함한다.
- 같은 ID 또는 명칭의 기존 분류는 재사용한다. 원본 ID는 분류의 `source_ids`에 보존한다. 직접 수정한 명칭·설명은 덮어쓰지 않으며 코드 상태의 이름과 빈 설명만 보완한다.
- 문제에는 원본 `target_*_ids`와 실제 연결된 `cognitive_attribute_ids`, `misconception_ids`를 함께 저장한다.
- ID·이름은 150자, 설명은 2000자 이하이며, 같은 ID에 서로 다른 정의가 있거나 여러 기존 분류에 모호하게 일치하면 전체 업로드를 거부한다.
- 모든 문제·이미지·분류를 먼저 검증하고 이미지 저장 후 문제와 분류를 한 Firestore batch로 저장한다. 문제와 변경 분류 합계가 500개를 넘으면 파일을 나누어야 한다. 문제는 기존처럼 최대 200개다.
- 이미 저장된 문제를 자동 변경하거나, 같은 원본 문제의 재업로드를 업데이트로 바꾸지는 않는다. 이 동작은 새 업로드에 적용된다. Excel의 기존 분류명 지정 방식은 유지한다.

```json
{
  "target_cognitive_element_ids": ["COG_M2_01"],
  "target_cognitive_elements": [
    {"id": "COG_M2_01", "name": "도형의 넓이", "description": "문제에서 요구하는 인지요소 설명"}
  ],
  "target_misconception_ids": ["MC_M2_01"],
  "target_misconceptions": [
    {"id": "MC_M2_01", "name": "밑변과 높이의 대응 혼동", "description": "오개념 설명"}
  ]
}
```

위 명칭·설명은 입력 형식 예시이며 기존 파일의 코드 의미를 해석한 정의가 아니다.

검증: 스캐폴딩 관련 20개, 기하 기존 동작 17개, 인증 7개 테스트 통과. 새 등록·기존 분류 재사용·재업로드 분류 중복 방지·명칭 보완·빈 목표·잘못된 뒤쪽 문제·정의 충돌·이미지 저장 실패의 저장 여부를 확인했다. 운영 DB에 테스트 문제나 분류를 등록하지 않았다.
