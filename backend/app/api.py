import os
import uuid
from functools import partial
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, File, Form, Header, Query, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, model_validator

from . import auth, chat_history, documents as document_service, learning, reviews
from .chat_stream import MEDIA_TYPE, chat_events, notice_events, quiz_events, save_streamed_reply
from .chat_tasks import plan_chat
from .conversation_agent import plan_conversation
from .database import Database
from .errors import DomainError
from .fixture import DOCUMENT_ID
from .llm_questions import chat_reply
from .question_types import MAX_QUESTIONS_PER_ROUND

COOKIE = "learning_session"


class LoginBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=256, repr=False)


class NewSessionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    goal_id: str = Field(min_length=1, max_length=80)
    topic_id: str = Field(min_length=1, max_length=80)
    document_id: str = Field(min_length=1, max_length=80)


class Answer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    question_id: str = Field(min_length=1, max_length=80)
    version: int = Field(ge=1)
    option_id: str | None = Field(default=None, min_length=1, max_length=20)
    text: str | None = Field(default=None, min_length=1, max_length=1200)

    @model_validator(mode="after")
    def check_response(self):
        if (self.option_id is None) == (self.text is None):
            raise ValueError("Answer requires exactly one response field")
        return self


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: list[Answer] = Field(min_length=1, max_length=MAX_QUESTIONS_PER_ROUND)


class ChatTurn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=3000)


class ChatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[ChatTurn] = Field(min_length=1, max_length=13)
    goal_id: str | None = Field(default=None, min_length=1, max_length=80)
    document_id: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def check_history(self):
        if len(self.messages) % 2 == 0 or sum(len(turn.content) for turn in self.messages) > 12000:
            raise ValueError("Chat history is too long or has no pending user turn")
        if any(turn.role != ("user" if index % 2 == 0 else "assistant") for index, turn in enumerate(self.messages)):
            raise ValueError("Chat turns must alternate")
        return self


class ChatConversationBody(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    document_id: str = Field(default=DOCUMENT_ID, min_length=1, max_length=80)


class ChatMessageBody(ChatConversationBody):
    content: str = Field(min_length=1, max_length=3000, pattern=r"^[^\x00]+$")
    goal_id: str | None = Field(default=None, min_length=1, max_length=80)


IdempotencyKey = Annotated[
    str, Header(alias="Idempotency-Key", min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$")
]


def _reply(request: Request, data=None, *, error=None, status=200):
    return JSONResponse({"data": data, "error": error, "request_id": request.state.request_id}, status)


def _chat_events(db, user, history, goal_id, document_id):
    plan = plan_chat(
        db, user, history[-1]["content"], goal_id, document_id,
        previous_questions=tuple(turn["content"] for turn in reversed(history[:-1]) if turn["role"] == "user"),
    )
    return _plan_events(history, plan)


def _plan_events(history, plan):
    if plan.get("quiz"):
        return quiz_events(plan["quiz"])
    if plan.get("notice"):
        return notice_events(plan["notice"])
    options = {"task_progress": plan["task_progress"]} if plan.get("task_progress") else {}
    return chat_events(plan.get("history", history), plan.get("material"), **options)


def _chat_response(events):
    return StreamingResponse(
        events, media_type=MEDIA_TYPE,
        headers={"Cache-Control": "no-store, no-transform", "X-Accel-Buffering": "no"},
    )


def create_app(database: Database | None = None):
    api = FastAPI(title="Adaptive Learning Agent", version="0.2.0")
    browser_origins = {
        origin.strip() for origin in os.getenv(
            "BROWSER_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173"
        ).split(",") if origin.strip()
    }
    cookie_secure = os.getenv("COOKIE_SECURE") == "1"

    def get_db():
        return database or Database()

    Db = Annotated[Database, Depends(get_db)]

    def current_user(request: Request, db: Db):
        user_id = auth.authenticated_user(db, request.cookies.get(COOKIE))
        if user_id is None:
            raise DomainError(401, "LOGIN_REQUIRED", "请先登录")
        return user_id

    User = Annotated[str, Depends(current_user)]

    @api.middleware("http")
    async def request_context(request: Request, call_next):
        request.state.request_id = str(uuid.uuid4())
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD", "OPTIONS"} and origin:
            if origin != str(request.base_url).rstrip("/") and origin not in browser_origins:
                return _reply(request, error={"code": "INVALID_ORIGIN", "message": "请求来源无效"}, status=403)
        if request.method == "POST" and request.url.path == "/v1/documents":
            length = request.headers.get("content-length")
            if not length or not length.isascii() or not length.isdecimal() or len(length) > 12:
                return _reply(request, error={"code": "LENGTH_REQUIRED", "message": "上传需要提供文件长度"}, status=411)
            if int(length) > document_service.MAX_REQUEST_BYTES:
                return _reply(request, error={"code": "DOCUMENT_TOO_LARGE", "message": "文件不能超过 10 MiB"}, status=413)
        response = await call_next(request)
        response.headers["X-Request-ID"] = request.state.request_id
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @api.exception_handler(DomainError)
    async def handle_domain(request: Request, error: DomainError):
        return _reply(request, error={"code": error.code, "message": str(error)}, status=error.status)

    @api.exception_handler(RequestValidationError)
    async def handle_invalid_input(request: Request, _error: RequestValidationError):
        return _reply(request, error={"code": "INVALID_INPUT", "message": "请求参数格式无效"}, status=422)

    @api.get("/healthz")
    def check_health(request: Request, db: Db):
        with db.transaction() as connection:
            connection.execute("SELECT 1 FROM users LIMIT 1")
        return _reply(request, {"status": "ok"})

    @api.post("/v1/auth/login")
    def login(request: Request, body: LoginBody, db: Db):
        token = auth.login(db, body.username, body.password)
        if token is None:
            raise DomainError(401, "INVALID_CREDENTIALS", "账号或密码无效")
        response = _reply(request, {"authenticated": True})
        response.set_cookie(
            COOKIE, token, max_age=auth.SESSION_MAX_AGE, httponly=True, samesite="lax",
            secure=cookie_secure,
        )
        return response

    @api.post("/v1/auth/logout", status_code=204)
    def logout(request: Request, db: Db):
        auth.logout(db, request.cookies.get(COOKIE))
        response = Response(status_code=204)
        response.delete_cookie(COOKIE, httponly=True, secure=cookie_secure, samesite="lax")
        return response

    @api.post("/v1/chat")
    def chat(request: Request, body: ChatBody, user: User):
        content = chat_reply([turn.model_dump() for turn in body.messages])
        return _reply(request, {"role": "assistant", "content": content})

    @api.post("/v1/chat/stream")
    def stream_chat(body: ChatBody, db: Db, user: User):
        history = [turn.model_dump() for turn in body.messages]
        return _chat_response(_chat_events(db, user, history, body.goal_id, body.document_id))

    @api.get("/v1/chat/conversations")
    def conversations(request: Request, db: Db, user: User):
        return _reply(request, chat_history.list_conversations(db, user))

    @api.post("/v1/chat/conversations", status_code=201)
    def create_conversation(request: Request, body: ChatConversationBody, db: Db, user: User):
        conversation = chat_history.create_conversation(db, user, body.document_id)
        return _reply(request, conversation, status=201)

    @api.get("/v1/chat/conversations/{conversation_id}")
    def conversation(
        request: Request, conversation_id: str, db: Db, user: User,
        before: Annotated[int | None, Query(ge=1, le=2**63 - 1)] = None,
    ):
        return _reply(request, chat_history.get_history(db, user, conversation_id, before))

    @api.delete("/v1/chat/conversations/{conversation_id}", status_code=204)
    def delete_conversation(conversation_id: str, db: Db, user: User):
        chat_history.delete_conversation(db, user, conversation_id)
        return Response(status_code=204)

    @api.post("/v1/chat/conversations/{conversation_id}/stream")
    def stream_conversation(conversation_id: str, body: ChatMessageBody, db: Db, user: User):
        turn_id, history = chat_history.begin_turn(db, user, conversation_id, body.document_id, body.content)
        try:
            plan = plan_conversation(db, user, conversation_id, body.document_id, body.goal_id, history, turn_id=turn_id)
            events = _plan_events(history, plan)
        except Exception:
            chat_history.finish_turn(db, turn_id, "", False)
            raise
        return _chat_response(save_streamed_reply(events, partial(chat_history.finish_turn, db, turn_id)))

    @api.get("/v1/goals")
    def goals(request: Request, db: Db, user: User):
        return _reply(request, learning.list_goals(db, user))

    @api.get("/v1/goals/{goal_id}/progress")
    def progress(request: Request, goal_id: str, db: Db, user: User, document_id: str = DOCUMENT_ID):
        return _reply(request, learning.get_progress(db, user, goal_id, document_id))

    @api.get("/v1/goals/{goal_id}/reviews")
    def review_list(request: Request, goal_id: str, db: Db, user: User):
        return _reply(request, reviews.list_reviews(db, user, goal_id))

    @api.post("/v1/goals/{goal_id}/reviews/{review_id}/start", status_code=202)
    def start_review(request: Request, goal_id: str, review_id: str, db: Db, user: User):
        return _reply(request, reviews.start_review(db, user, goal_id, review_id), status=202)

    @api.get("/v1/documents")
    def documents(request: Request, db: Db, user: User):
        return _reply(request, document_service.list_documents(db, user))

    @api.post("/v1/documents", status_code=202)
    def upload_document(request: Request, file: Annotated[UploadFile, File()], db: Db, user: User,
                        analyze_only: Annotated[bool, Form()] = False):
        content = file.file.read(document_service.MAX_FILE_BYTES + 1)
        document = document_service.store_upload(db, user, file.filename or "", content, analyze_only=analyze_only)
        return _reply(request, document, status=202)

    @api.get("/v1/documents/{document_id}")
    def document_status(request: Request, document_id: str, db: Db, user: User):
        return _reply(request, document_service.get_document(db, user, document_id))

    @api.post("/v1/documents/{document_id}/regenerate", status_code=202)
    def regenerate_document(request: Request, document_id: str, db: Db, user: User):
        document = document_service.regenerate_document(db, user, document_id)
        return _reply(request, document, status=202)

    @api.post("/v1/sessions", status_code=202)
    def create_session(request: Request, body: NewSessionBody, db: Db, user: User):
        result = learning.create_session(db, user, body.goal_id, body.topic_id, body.document_id)
        return _reply(request, result, status=202)

    @api.get("/v1/sessions/{session_id}")
    def session(request: Request, session_id: str, db: Db, user: User):
        return _reply(request, learning.get_session(db, user, session_id))

    @api.post("/v1/sessions/{session_id}/cancel")
    def cancel_session(request: Request, session_id: str, db: Db, user: User):
        return _reply(request, learning.cancel_session(db, user, session_id))

    @api.post("/v1/sessions/{session_id}/answers", status_code=202)
    def submit(
        request: Request, session_id: str, body: Submission, key: IdempotencyKey, db: Db, user: User
    ):
        result = learning.submit_answers(
            db, user, session_id, key, [answer.model_dump(exclude_none=True) for answer in body.answers]
        )
        return _reply(request, result, status=202 if result["status"] == "SCORING" else 200)

    @api.get("/v1/attempts/{attempt_id}")
    def attempt(request: Request, attempt_id: str, db: Db, user: User):
        return _reply(request, learning.get_attempt(db, user, attempt_id))

    @api.post("/v1/attempts/{attempt_id}/retry", status_code=202)
    def retry(request: Request, attempt_id: str, db: Db, user: User):
        return _reply(request, learning.retry_attempt(db, user, attempt_id), status=202)

    return api


app = create_app()
