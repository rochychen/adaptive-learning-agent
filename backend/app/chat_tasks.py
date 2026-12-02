import re
import unicodedata
from dataclasses import dataclass
from typing import Literal, NotRequired, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langsmith import tracing_context

from . import documents, learning
from .database import Database
from .document_questions import MAX_PDF_PAGES, NUMBER, PAGE, PAGE_RANGE, parse_number
from .errors import DomainError, not_found
from .fixture import DOCUMENT_ID
from .material_retrieval import follow_up_page
from .question_types import MAX_QUESTIONS_PER_ROUND, MIXED_TYPES

REQUEST = re.compile(
    r"(?:出|生成|设计|编|来|给我)(?:\s|[零〇一二两三四五六七八九十百几多\d]|套|个|些|道|份|组|练习|测试|单项|多项|选择|判断|填空|简答|单选|多选|问答|论述){0,20}(?:题|测验|练习)"
    r"|(?:我想|让我|想要)(?:做|练)(?:[^，。；！？]{0,12})(?:题|测验)"
    r"|(?:make|generate|create|give me)(?:[^.!?]{0,30})(?:quiz|questions)|\bquiz me\b",
    re.IGNORECASE,
)
EXPLAIN = re.compile(r"(?:怎么|如何|为什么|什么是|什么叫|介绍|讲解|解释|原理|规则)(?:[^，,]{0,24})(?:出题|生成题|生成练习)")
ABOUT_QUIZZES = re.compile(r"出题(?:规则|原理|流程|功能|质量)(?:是|有|如何|怎么样)|出题[^，,]{0,12}(?:是什么|怎么做|如何实现)")
NEGATED = re.compile(r"不要|不用|不用再|先不|暂不|无需|不需要|不想|别|停止|do not|don't|without", re.IGNORECASE)
COUNT = re.compile(rf"({NUMBER})\s*[道个题]\s*(?=(?:单项|单选|选择|判断|填空|简答|练习|测验|题))|({NUMBER})\s*题(?=$|[\s，,。！？!?])")
TYPE_NAMES = {"单项选择": "single_choice", "单选": "single_choice", "选择": "single_choice",
              "判断": "true_false", "填空": "fill_blank", "简答": "short_answer"}
TYPE = re.compile(r"(单项选择|单选|选择|判断|填空|简答)\s*题")
QUESTION_UNIT_TYPO = re.compile(
    rf"({NUMBER})\s*[到刀]\s*(?=(?:单项选择|单选|选择|判断|填空|简答|多项选择|多选|问答|论述|测试|练习)?\s*题)"
)
BARE_QUIZ = re.compile(r"^(?:请|麻烦)?\s*(?:帮我|给我)?\s*出(?:点|些)?题(?:吧|呢)?[。.!！?？]*$")


def wants_quiz(message):
    message = QUESTION_UNIT_TYPO.sub(r"\1道", message)
    return any(
        REQUEST.search(part) and not EXPLAIN.search(part) and not ABOUT_QUIZZES.search(part) and not NEGATED.search(part)
        for part in re.split(r"[。！？；\n!?;]", message)
    )


def _quiz_spec(message, *, inherited_page=None):
    message = QUESTION_UNIT_TYPO.sub(r"\1道", message)
    pages = {parse_number(match) for match in PAGE.findall(message)}
    if PAGE_RANGE.search(message) or len(pages) > 1:
        raise DomainError(422, "INVALID_QUIZ_PAGE", "每次可指定一个 PDF 页码，例如「根据第 2 页出 3 道判断题」")
    page = next(iter(pages), inherited_page)
    if page is not None and not 1 <= page <= MAX_PDF_PAGES:
        raise DomainError(422, "INVALID_QUIZ_PAGE", f"请指定第 1 至 {MAX_PDF_PAGES} 页")
    counts = {parse_number(first or second) for first, second in COUNT.findall(message)}
    if len(counts) > 1 or any(not 1 <= count <= MAX_QUESTIONS_PER_ROUND for count in counts):
        raise DomainError(422, "INVALID_QUIZ_COUNT", f"请指定 1 至 {MAX_QUESTIONS_PER_ROUND} 道题")
    types = {TYPE_NAMES[name] for name in TYPE.findall(message)}
    if len(types) > 1 or re.search(r"多选题|多项选择题|问答题|论述题", message):
        raise DomainError(422, "INVALID_QUIZ_TYPE", "每次可指定一种题型，支持单选、判断、填空和简答")
    kind = next(iter(types), None)
    count = next(iter(counts), None)
    if page is None and count is None and kind is None:
        return None
    if count is None:
        count = 1 if kind else len(MIXED_TYPES)
    requested_types = [kind or MIXED_TYPES[index % len(MIXED_TYPES)] for index in range(count)]
    return {"page": page, "question_types": requested_types}


def start_chat_quiz(db, user_id, goal_id, document_id, spec=None):
    goals = learning.list_goals(db, user_id)
    goal = next((row for row in goals if goal_id is None or row["goal_id"] == goal_id), None)
    if goal is None:
        raise not_found()
    selected = document_id or DOCUMENT_ID
    result = learning.create_session(db, user_id, goal["goal_id"], goal["topic_id"], selected, generation_spec=spec)
    return {**result, "document_id": selected}


class ChatState(TypedDict):
    message: str
    previous_questions: tuple[str, ...]
    goal_id: str | None
    document_id: str | None
    intent: NotRequired[Literal["chat", "quiz"]]
    material: NotRequired[dict | None]
    quiz: NotRequired[dict]


@dataclass(frozen=True)
class ChatContext:
    db: Database
    user_id: str


def _identify_intent(state: ChatState):
    message = unicodedata.normalize("NFKC", state["message"])
    return {"message": message, "intent": "quiz" if wants_quiz(message) else "chat"}


def _read_material(state: ChatState, runtime: Runtime[ChatContext]):
    context = runtime.context
    return {"material": documents.chat_material(
        context.db, context.user_id, state["document_id"], state["message"], state["previous_questions"],
    )}


def _prepare_quiz(state: ChatState, runtime: Runtime[ChatContext]):
    context = runtime.context
    message = state["message"]
    # 只有「帮我出题」这类简短请求才沿用先前讨论的页码。
    page = follow_up_page(state["previous_questions"]) if BARE_QUIZ.fullmatch(message) else None
    spec = _quiz_spec(message, inherited_page=page)
    return {"quiz": start_chat_quiz(context.db, context.user_id, state["goal_id"], state["document_id"], spec)}


# 规则模式先识别出题意图，再分流到资料检索或练习创建。
_chat_builder = StateGraph(ChatState, context_schema=ChatContext)
_chat_builder.add_node("identify_intent", _identify_intent)
_chat_builder.add_node("read_material", _read_material)
_chat_builder.add_node("prepare_quiz", _prepare_quiz)
_chat_builder.add_edge(START, "identify_intent")
_chat_builder.add_conditional_edges(
    "identify_intent", lambda state: state["intent"], {"chat": "read_material", "quiz": "prepare_quiz"},
)
_chat_builder.add_edge("read_material", END)
_chat_builder.add_edge("prepare_quiz", END)
_chat_graph = _chat_builder.compile()


def plan_chat(db, user_id, message, goal_id, document_id, *, previous_questions=()):
    with tracing_context(enabled=False):
        return _chat_graph.invoke(
            {"message": message, "goal_id": goal_id, "document_id": document_id,
             "previous_questions": previous_questions},
            context=ChatContext(db, user_id),
        )
