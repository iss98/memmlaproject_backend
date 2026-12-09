from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel, Field

from ..config import RESOURCE_DIR, get_settings
from ..content import FACTOR_ORDER
from ..models import (
    Factor,
    InterviewQuestion,
    ItemRating,
    StudentSchema,
    StudySession,
)
from .llm import get_chat_model


class QuestionPlan(BaseModel):
    questions: list[InterviewQuestion]


class SufficiencyDecision(BaseModel):
    sufficient: bool
    missing_information: str = ""
    followup: str | None = None


class NextQuestionDecision(BaseModel):
    question_id: str
    reason: str = ""


FACTOR_NAMES = {
    Factor.PLANNING: "계획",
    Factor.MONITORING: "점검",
    Factor.DEBUGGING: "수정 전략",
    Factor.EVALUATION: "평가",
    Factor.DECLARATIVE: "선언적 지식",
    Factor.PROCEDURAL: "절차적 지식",
    Factor.CONDITIONAL: "조건적 지식",
}


def _as_single_question(text: str) -> str:
    """Normalize generated copy to one sentence with exactly one question mark."""
    fragments = [fragment.strip(" .!?。！？") for fragment in re.split(r"[?？]+", text) if fragment.strip()]
    combined = " ".join(fragments) if fragments else text.strip()
    combined = re.sub(r"[.!。！]+\s*", " ", combined)
    combined = re.sub(r"\s+", " ", combined).strip(" ,;:?!。！？")
    return f"{combined}?"


def _rag_items() -> list[dict]:
    items: list[dict] = []
    for name in ["인지조절.json", "인지지식.json"]:
        with (RESOURCE_DIR / "RAG" / name).open("r", encoding="utf-8") as stream:
            items.extend(json.load(stream))
    return items


def _retrieve_rag() -> list[dict]:
    allowed = {name for name in FACTOR_NAMES.values()}
    selected: list[dict] = []
    counts = {name: 0 for name in allowed}
    for item in _rag_items():
        for factor in item.get("factors", []):
            if factor in allowed and counts[factor] < 4:
                selected.append(item)
                counts[factor] += 1
                break
    return selected


def build_student_schema_with_model(session: StudySession) -> StudentSchema:
    model = get_chat_model()
    if model is None:
        raise RuntimeError("LLM provider is not configured")
    transcript = [segment.model_dump(mode="json") for segment in session.transcript_segments]
    structured = model.with_structured_output(StudentSchema)
    result = structured.invoke(
        [
            (
                "system",
                "당신은 수학 풀이 전사문을 관찰된 사실만으로 구조화하는 에이전트다. "
                "정답 스키마를 보고 학생이 말하지 않은 단계를 보완하지 마라. 모든 사건은 실제 segment id를 인용하라. "
                "수학적 정오와 관계없이 학생이 언급하거나 사용한 개념, 계획, 점검, 수정, 평가 신호를 시간순으로 기록하라. "
                "힌트 열람 시점은 별도 관찰 기록이다. 이를 학생의 발화나 이해·전략 사용의 증거로 단정하지 마라.",
            ),
            (
                "human",
                "문제 참조 스키마:\n"
                + json.dumps(session.problem_schema, ensure_ascii=False)
                + "\n\n학생 전사문:\n"
                + json.dumps(transcript, ensure_ascii=False)
                + "\n\n힌트 열람 기록(풀이 시작 후 경과 초 포함):\n"
                + json.dumps([event.model_dump(mode="json") for event in session.hint_events], ensure_ascii=False),
            ),
        ]
    )
    result.generated_by = f"{get_settings().llm_provider}-structured-output"
    result.hint_events = session.hint_events
    valid_ids = {segment.id for segment in session.transcript_segments}
    if any(segment_id not in valid_ids for event in result.events for segment_id in event.utterance_ids):
        raise ValueError("Student schema contains a transcript id that does not exist")
    return result


def build_question_plan_with_model(schema: StudentSchema) -> list[InterviewQuestion]:
    model = get_chat_model()
    if model is None:
        raise RuntimeError("LLM provider is not configured")
    structured = model.with_structured_output(QuestionPlan)
    result = structured.invoke(
        [
            (
                "system",
                "당신은 학생의 실제 수학 문제 풀이를 되짚는 회고 인터뷰의 기본 질문을 설계한다. "
                "모든 질문은 제공된 학생 풀이 스키마의 구체적인 개념, 행동, 발화 또는 사건을 근거로 개인화해야 한다. "
                "어느 학생에게나 그대로 사용할 수 있는 일반적인 질문을 만들지 마라. 학생이 하지 않은 행동을 정방향 질문의 사실처럼 제시하지 말고, "
                "학생이 실제로 보인 행동을 정확하게 짚은 뒤 그때의 생각·이유·판단 기준·결과를 회고하게 하라. "
                "질문은 점수를 암시하거나 정답 풀이를 알려주지 않는다. 인지조절 질문은 전사만으로 확인하기 어려운 계획·점검·수정·평가의 실제 생각을 추가 확인한다. "
                "인지지식 질문은 자신의 강점과 약점, 사용한 전략의 실행 방법, 그 전략을 선택한 조건에 대한 학생의 자기이해를 확인한다. "
                "학생의 실제 풀이와 반대되는 전제를 제시하는 함정 질문이나 reverse 문항은 만들지 않는다. "
                "힌트 열람 기록이 있으면 실제 클릭 시점과 번호를 참고해 그때 무엇을 확인하려 했는지 중립적으로 물을 수 있다. "
                "클릭했다는 사실만으로 힌트를 이해했거나 전략을 바꿨다고 가정하지 마라. "
                "정확히 7문항을 만들며 계획·점검·수정전략·평가·선언적 지식·절차적 지식·조건적 지식마다 direct 문항을 정확히 하나씩 만든다. "
                "각 문항은 한 번에 하나의 의문문만 제시하고 문장 중간에 물음표를 넣거나 두 문장으로 나누지 않으며 물음표 하나로 끝낸다. "
                "order는 1부터 7까지이며 모든 status는 pending이다.",
            ),
            (
                "human",
                "학생 풀이 스키마:\n"
                + schema.model_dump_json()
                + "\n\n승인된 참고 문항:\n"
                + json.dumps(_retrieve_rag(), ensure_ascii=False),
            ),
        ]
    )
    if len(result.questions) != len(FACTOR_ORDER):
        raise ValueError("Question plan must contain exactly 7 questions")
    by_factor: dict[Factor, InterviewQuestion] = {}
    for question in result.questions:
        if question.factor in by_factor:
            raise ValueError(f"Duplicate question for {question.factor.value}")
        by_factor[question.factor] = question
    if set(by_factor) != set(FACTOR_ORDER):
        raise ValueError("Question plan must contain every factor exactly once")

    return [
        by_factor[factor].model_copy(
            update={
                "order": index,
                "direction": "direct",
                "text": _as_single_question(by_factor[factor].text),
                "status": "pending",
                "followup_count": 0,
            }
        )
        for index, factor in enumerate(FACTOR_ORDER, start=1)
    ]


def assess_answer_with_model(
    question: InterviewQuestion,
    previous_answers: list[str],
) -> SufficiencyDecision:
    model = get_chat_model()
    if model is None:
        raise RuntimeError("LLM provider is not configured")
    structured = model.with_structured_output(SufficiencyDecision)
    decision = structured.invoke(
        [
            (
                "system",
                "현재 기본 질문의 의도에 답할 정보가 충분한지만 판정한다. 점수를 매기지 말고 다음 기본 질문으로 넘어갈지도 판단하지 마라. "
                "상황, 학생의 생각 또는 행동, 이유나 결과 중 핵심이 빠졌을 때만 짧고 중립적인 후속 질문 하나를 제안하라. "
                "후속 질문은 하나의 의문문으로 작성하고 물음표 하나로 끝내며 정답이나 전략을 암시하지 마라.",
            ),
            (
                "human",
                f"기본 질문: {question.text}\n질문 의도: {question.intent}\n현재까지 답변: "
                + json.dumps(previous_answers, ensure_ascii=False),
            ),
        ]
    )
    if decision.followup:
        decision.followup = _as_single_question(decision.followup)
    return decision


def recommend_next_question_with_model(
    session: StudySession,
    candidates: list[InterviewQuestion],
) -> tuple[InterviewQuestion, str]:
    if not candidates:
        raise ValueError("At least one pending interview question is required")
    model = get_chat_model()
    if model is None:
        raise RuntimeError("LLM provider is not configured")
    structured = model.with_structured_output(NextQuestionDecision)
    decision = structured.invoke(
        [
            (
                "system",
                "당신은 회고 인터뷰의 다음 문항 선택 에이전트다. 아직 묻지 않은 후보 중 현재까지의 대화와 의미상 가장 자연스럽게 이어지는 문항 하나만 선택한다. "
                "방금 학생이 언급한 생각·행동·판단 근거를 더 자연스럽게 확장할 수 있는 문항을 우선하며 점수를 예측하거나 문항을 생략하지 않는다. "
                "반드시 제공된 question_id 중 하나를 그대로 반환하고 학생에게 보여 줄 새 질문은 작성하지 않는다.",
            ),
            (
                "human",
                "현재까지의 인터뷰 대화:\n"
                + json.dumps([turn.model_dump(mode="json") for turn in session.interview_turns], ensure_ascii=False)
                + "\n\n남은 후보 문항:\n"
                + json.dumps(
                    [
                        {
                            "question_id": question.id,
                            "factor": question.factor.value,
                            "text": question.text,
                            "intent": question.intent,
                        }
                        for question in candidates
                    ],
                    ensure_ascii=False,
                ),
            ),
        ]
    )
    selected = next((question for question in candidates if question.id == decision.question_id), None)
    if selected is None:
        from .demo import recommend_next_question

        fallback, fallback_reason = recommend_next_question(session, candidates)
        return fallback, f"모델이 유효하지 않은 문항 ID를 반환하여 데모 선택 규칙을 적용했습니다: {fallback_reason}"
    return selected, decision.reason or "현재 대화와 가장 자연스럽게 이어지는 문항으로 선택했습니다."


def _rate_one(session: StudySession, question: InterviewQuestion) -> ItemRating:
    model = get_chat_model()
    if model is None:
        raise RuntimeError("LLM provider is not configured")
    turns = [turn for turn in session.interview_turns if turn.question_id == question.id]
    structured = model.with_structured_output(ItemRating)
    result = structured.invoke(
        [
            (
                "system",
                "당신은 회고 인터뷰 문항별 진단 평가자다. 수학 정답 여부나 답변의 길이가 아니라 해당 문항에서 드러난 역량 수준을 평가한다. "
                "점수는 일반적인 5점 리커트 수준으로 해석한다: 1점 매우 낮음, 2점 낮음, 3점 보통, 4점 높음, 5점 매우 높음. "
                "해당 수준을 판단할 명시적 근거가 부족하면 낮은 점수를 추정하지 말고 unable_to_rate로 처리한다. "
                "인터뷰의 해당 문항에 속한 전체 대화를 주 평가 자료로 사용하고, 학생 풀이 스키마와 전사문은 이를 확인·보완하는 부 자료로 사용한다. "
                "다른 문항에서 나온 답변을 현재 문항의 근거로 가져오지 마라. "
                "학생이 자신의 실제 행동·지식·전략과 그 이유를 얼마나 정확하게 인식하고 설명하는지 평가한다. "
                "힌트 클릭 기록만으로 능력 수준을 추정하지 마라. "
                "인터뷰와 스키마·전사의 일치, 보완 또는 상충을 reason에 명시하라.",
            ),
            (
                "human",
                "문항:\n"
                + question.model_dump_json()
                + "\n\n이 문항의 인터뷰 턴:\n"
                + json.dumps([turn.model_dump(mode="json") for turn in turns], ensure_ascii=False)
                + "\n\n학생 풀이 스키마:\n"
                + (session.student_schema.model_dump_json() if session.student_schema else "null")
                + "\n\n전사문:\n"
                + json.dumps([segment.model_dump(mode="json") for segment in session.transcript_segments], ensure_ascii=False),
            ),
        ]
    )
    result.question_id = question.id
    result.factor = question.factor
    result.question_direction = question.direction
    # Preserve an auditable reference to every turn supplied to this item-level rating,
    # including the base question, follow-ups, and all student answers.
    result.interview_turn_ids = [turn.id for turn in turns]
    result.rubric_version = get_settings().rubric_version
    valid_segment_ids = {segment.id for segment in session.transcript_segments}
    result.transcript_segment_ids = [item for item in result.transcript_segment_ids if item in valid_segment_ids]
    return result


def rate_items_with_model(session: StudySession) -> list[ItemRating]:
    with ThreadPoolExecutor(max_workers=4) as executor:
        ratings = list(executor.map(lambda question: _rate_one(session, question), session.questions))
    return sorted(ratings, key=lambda item: next(q.order for q in session.questions if q.id == item.question_id))
