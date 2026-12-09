import re
from collections import defaultdict

from ..config import get_settings
from ..content import FACTOR_ORDER
from ..models import (
    Factor,
    FactorRating,
    InterviewQuestion,
    ItemRating,
    StudentEvent,
    StudentSchema,
    StudySession,
)


def with_particle(word: str, consonant_form: str, vowel_form: str) -> str:
    last = word[-1]
    if "가" <= last <= "힣":
        has_final_consonant = (ord(last) - ord("가")) % 28 != 0
        return f"{word}{consonant_form if has_final_consonant else vowel_form}"
    return f"{word}{vowel_form}"


def build_student_schema(session: StudySession) -> StudentSchema:
    full_text = " ".join(segment.text for segment in session.transcript_segments)
    concept_keywords = {
        concept["name"]: [concept["name"], *[word for word in re.findall(r"[가-힣A-Za-z0-9]{2,}", concept.get("description", "")) if len(word) >= 3]]
        for concept in session.problem_schema.get("concepts", []) if concept.get("name")
    }
    concepts = [
        name
        for name, keywords in concept_keywords.items()
        if any(keyword.lower() in full_text.lower() for keyword in keywords)
    ]
    events: list[StudentEvent] = []
    for index, segment in enumerate(session.transcript_segments, start=1):
        text = segment.text
        regulation_tags: list[Factor] = []
        if any(word in text for word in ["먼저", "계획", "순서", "해보자"]):
            regulation_tags.append(Factor.PLANNING)
        if any(word in text for word in ["확인", "맞나", "다시 계산", "조건"]):
            regulation_tags.append(Factor.MONITORING)
        if any(word in text for word in ["아니다", "바꿔", "다시 읽", "다른 방법"]):
            regulation_tags.append(Factor.DEBUGGING)
        if any(word in text for word in ["결론", "검산", "답은", "정리하면"]):
            regulation_tags.append(Factor.EVALUATION)
        math_tags = [
            name
            for name, keywords in concept_keywords.items()
            if any(keyword.lower() in text.lower() for keyword in keywords)
        ]
        events.append(
            StudentEvent(
                id=f"event_{index:02d}",
                situation="학생이 풀이를 이어감",
                utterance_ids=[segment.id],
                action=text,
                math_tags=math_tags,
                regulation_tags=regulation_tags,
                uncertain=False,
            )
        )
    answer_match = re.findall(r"(?:답은|결과는|정리하면)\s*([^.!?]+)", full_text)
    return StudentSchema(
        final_answer=answer_match[-1].strip() if answer_match else None,
        mentioned_concepts=concepts,
        events=events,
        hint_events=session.hint_events,
    )


def build_question_plan(schema: StudentSchema) -> list[InterviewQuestion]:
    concept = schema.mentioned_concepts[0] if schema.mentioned_concepts else "이 문제의 핵심 개념"
    first_hint = schema.hint_events[0] if schema.hint_events else None
    monitoring_question = (
        f"풀이 시작 후 약 {round(first_hint.seconds_from_start / 60, 1)}분에 힌트 {first_hint.number}을 열었는데, 그때 확인하려던 점은 무엇이었나요?"
        if first_hint else "풀이 중 접근이 맞는지 확인했던 기준을 설명해 줄 수 있나요?"
    )
    specs = [
        (Factor.PLANNING, "direct", "문제를 처음 읽고 풀이를 시작하기 전에 세운 계획을 설명해 줄 수 있나요?", "목표 설정과 사전 계획"),
        (Factor.MONITORING, "direct", monitoring_question, "진행 점검의 시점과 기준"),
        (Factor.DEBUGGING, "direct", "풀이가 막히거나 혼란스러웠을 때 문제를 해결하기 위해 취한 대처를 설명해 줄 수 있나요?", "혼란 탐지와 대처"),
        (Factor.EVALUATION, "direct", "답을 낸 뒤 그 답이 문제의 모든 조건에 맞는지 확인한 방법을 설명해 줄 수 있나요?", "최종 결과 검토"),
        (Factor.DECLARATIVE, "direct", f"이번 풀이에서 {with_particle(concept, '과', '와')} 관련해 자신이 잘 이해했다고 판단한 근거를 설명해 줄 수 있나요?", "자신의 강점과 이해 수준에 대한 인식"),
        (Factor.PROCEDURAL, "direct", "이번 문제에서 사용한 핵심 전략을 실행한 순서를 설명해 줄 수 있나요?", "전략 실행 절차"),
        (Factor.CONDITIONAL, "direct", "이번 방법을 선택하게 만든 문제의 조건이나 판단 근거를 설명해 줄 수 있나요?", "전략 선택 조건"),
    ]
    return [
        InterviewQuestion(
            id=f"{factor.value}_q{sum(1 for prior in specs[: index - 1] if prior[0] == factor) + 1}",
            order=index,
            factor=factor,
            direction=direction,
            text=text,
            intent=intent,
            source_item_ids=[],
        )
        for index, (factor, direction, text, intent) in enumerate(specs, start=1)
    ]


def make_followup(question: InterviewQuestion) -> str:
    return "그때 그렇게 판단하거나 행동한 근거를 한 가지 구체적인 장면으로 설명해 줄 수 있나요?"


CONTINUITY_KEYWORDS: dict[Factor, tuple[str, ...]] = {
    Factor.PLANNING: ("계획", "먼저", "순서", "시작", "목표"),
    Factor.MONITORING: ("확인", "맞", "점검", "중간", "조건"),
    Factor.DEBUGGING: ("막히", "오류", "잘못", "바꾸", "다시", "혼란"),
    Factor.EVALUATION: ("답", "결과", "검산", "마지막", "결론"),
    Factor.DECLARATIVE: ("알", "이해", "모르", "개념", "강점", "약점"),
    Factor.PROCEDURAL: ("방법", "절차", "어떻게", "사용", "계산"),
    Factor.CONDITIONAL: ("이유", "선택", "상황", "조건", "왜"),
}


def recommend_next_question(
    session: StudySession,
    candidates: list[InterviewQuestion],
) -> tuple[InterviewQuestion, str]:
    """Choose a deterministic semantic bridge for demo and test environments."""
    if not candidates:
        raise ValueError("At least one pending interview question is required")

    student_turns = [turn.text for turn in session.interview_turns if turn.role == "student"]
    recent_answers = student_turns[-3:]
    scores: dict[Factor, int] = {question.factor: 0 for question in candidates}
    matched: dict[Factor, list[str]] = {question.factor: [] for question in candidates}
    for answer_index, answer in enumerate(recent_answers, start=1):
        weight = answer_index
        for question in candidates:
            for keyword in CONTINUITY_KEYWORDS[question.factor]:
                if keyword in answer:
                    scores[question.factor] += weight
                    matched[question.factor].append(keyword)

    factor_position = {factor: index for index, factor in enumerate(FACTOR_ORDER)}
    selected = min(
        candidates,
        key=lambda question: (-scores[question.factor], factor_position[question.factor]),
    )
    keywords = list(dict.fromkeys(matched[selected.factor]))[:3]
    if keywords:
        reason = f"최근 답변의 표현({', '.join(keywords)})과 의미상 가장 가깝습니다."
    else:
        reason = "직전 답변에 뚜렷한 연결 신호가 없어 기본 factor 순서에서 가장 앞선 문항을 선택했습니다."
    return selected, reason


def is_answer_sufficient(text: str) -> bool:
    stripped = text.strip()
    detail_markers = ["왜", "그래서", "때문", "확인", "다시", "먼저", "다음", "결과"]
    return len(stripped) >= 45 or (len(stripped) >= 25 and any(marker in stripped for marker in detail_markers))


def _related_transcript_ids(session: StudySession, answer: str) -> list[str]:
    tokens = {token for token in re.findall(r"[가-힣A-Za-z0-9]+", answer) if len(token) >= 2}
    scored: list[tuple[int, str]] = []
    for segment in session.transcript_segments:
        overlap = sum(1 for token in tokens if token in segment.text)
        if overlap:
            scored.append((overlap, segment.id))
    return [segment_id for _, segment_id in sorted(scored, reverse=True)[:3]]


def rate_items(session: StudySession) -> list[ItemRating]:
    settings = get_settings()
    turns_by_question: dict[str, list] = defaultdict(list)
    for turn in session.interview_turns:
        turns_by_question[turn.question_id].append(turn)

    ratings: list[ItemRating] = []
    for question in session.questions:
        turns = turns_by_question.get(question.id, [])
        student_turns = [turn for turn in turns if turn.role == "student"]
        answer = " ".join(turn.text for turn in student_turns).strip()
        transcript_ids = _related_transcript_ids(session, answer)
        if not answer:
            ratings.append(
                ItemRating(
                    question_id=question.id,
                    factor=question.factor,
                    question_direction=question.direction,
                    status="unable_to_rate",
                    interview_turn_ids=[turn.id for turn in turns],
                    transcript_segment_ids=[],
                    evidence_alignment="insufficient",
                    reason="질문에 대한 학생 응답이 없어 평가할 수 없습니다.",
                    uncertainty="데모 채점: 실제 연구에서는 사람 평가자와 모델 검증이 필요합니다.",
                    rubric_version=settings.rubric_version,
                )
            )
            continue

        score = 2
        if len(answer) >= 25:
            score = 3
        if len(answer) >= 80 and any(word in answer for word in ["왜", "때문", "확인", "결과", "다시"]):
            score = 4
        if len(answer) >= 160 and sum(word in answer for word in ["왜", "때문", "확인", "결과", "다시", "다음", "한계"]) >= 3:
            score = 5
        ratings.append(
            ItemRating(
                question_id=question.id,
                factor=question.factor,
                question_direction=question.direction,
                score=score,
                status="rated",
                interview_turn_ids=[turn.id for turn in turns],
                transcript_segment_ids=transcript_ids,
                evidence_alignment="corroborated" if transcript_ids else "interview_only",
                response_consistency="not_comparable",
                reason=(
                    "학생이 구체적 장면과 행동을 설명한 정도를 데모 규칙으로 평정했습니다. "
                    "실제 연구 점수로 사용하기 전에 모델 기반 루브릭과 사람 평가자 일치도를 검증해야 합니다."
                ),
                uncertainty="현재 결과는 UI·데이터 흐름 검증용 데모 채점입니다.",
                rubric_version=settings.rubric_version,
            )
        )
    return ratings


def aggregate_factors(item_ratings: list[ItemRating]) -> list[FactorRating]:
    settings = get_settings()
    results: list[FactorRating] = []
    for factor in FACTOR_ORDER:
        items = [item for item in item_ratings if item.factor == factor]
        valid = [item for item in items if item.score is not None]
        required = 1
        if len(valid) < required:
            factor_score = None
            coverage = "insufficient"
        else:
            factor_score = round(sum(item.score for item in valid if item.score is not None) / len(valid), 2)
            coverage = "complete" if len(valid) == len(items) else "partial"
        results.append(
            FactorRating(
                factor=factor,
                item_scores=[{"question_id": item.question_id, "score": item.score} for item in items],
                factor_score=factor_score,
                rated_item_count=len(valid),
                total_item_count=len(items),
                coverage=coverage,
                rubric_version=settings.rubric_version,
            )
        )
    return results
