import asyncio
import json
import re
from contextlib import aclosing

import httpx
from anyio import CancelScope
from starlette.concurrency import run_in_threadpool

from .errors import DomainError
from .llm_questions import MAX_RESPONSE_BYTES, ModelSettings, chat_messages

LINE_END = re.compile(rb"\r\n|\r|\n")
MAX_STREAM_BYTES = 1024 * 1024
MEDIA_TYPE = "application/x-ndjson"


async def quiz_events(result):
    yield _event("quiz", **result)
    text = "正在准备题目，完成后会显示在右侧。" if result["status"] == "GENERATING" else "已在右侧打开练习。"
    yield _event("delta", text=text)
    yield _event("done")


async def notice_events(text):
    yield _event("delta", text=text)
    yield _event("done")


def _event(kind, **fields):
    return (json.dumps({"type": kind, **fields}, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


async def save_streamed_reply(events, save_reply):
    parts = []
    saved = False
    try:
        async with aclosing(events) as stream:
            async for frame in stream:
                event = json.loads(frame)
                if event["type"] == "delta":
                    parts.append(event["text"])
                if event["type"] in {"done", "error"}:
                    reply = "".join(parts).replace("\x00", "\ufffd")
                    with CancelScope(shield=True):
                        await run_in_threadpool(save_reply, reply, event["type"] == "done" and bool(reply.strip()))
                        saved = True
                yield frame
    finally:
        if not saved:
            with CancelScope(shield=True):
                await run_in_threadpool(save_reply, "".join(parts).replace("\x00", "\ufffd"), False)


class InvalidStream(Exception):
    pass


async def _sse_events(response):
    buffer = b""
    data = []
    received = 0
    async for chunk in response.aiter_bytes():
        received += len(chunk)
        if received > MAX_STREAM_BYTES:
            raise InvalidStream()
        buffer += chunk
        # Hold a trailing CR until the next packet tells us whether it is CRLF.
        while (end := LINE_END.search(buffer)) is not None:
            if end.group() == b"\r" and end.end() == len(buffer):
                break
            line, buffer = buffer[:end.start()], buffer[end.end():]
            if not line:
                if data:
                    yield b"\n".join(data)
                    data.clear()
            elif line.startswith(b"data:"):
                data.append(line[5:].removeprefix(b" "))


async def _text_deltas(history, material, *, task_progress=None):
    settings = ModelSettings.from_environment()
    headers = {"Accept": "text/event-stream"}
    if settings.api_key:
        headers["Authorization"] = f"Bearer {settings.api_key}"
    async with asyncio.timeout(70), httpx.AsyncClient(
        follow_redirects=False, timeout=httpx.Timeout(35, connect=10),
    ) as client:
        async with client.stream(
            "POST", settings.endpoint, headers=headers,
            json={
                "model": settings.model, "messages": chat_messages(history, material, task_progress=task_progress),
                "stream": True,
            },
        ) as response:
            if response.status_code in {401, 403}:
                raise DomainError(502, "MODEL_AUTH_ERROR", "模型服务拒绝认证，请检查 API 密钥和权限")
            if response.status_code in {408, 429} or response.status_code >= 500:
                raise DomainError(502, "MODEL_UNAVAILABLE", "模型暂时无法回复，请稍后重试")
            if response.status_code != 200:
                raise DomainError(502, "MODEL_REQUEST_ERROR", "模型服务拒绝了请求，请检查 API 地址和模型名")
            media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type != "text/event-stream":
                raise DomainError(502, "MODEL_STREAM_UNSUPPORTED", "当前模型接口没有返回流式数据，请检查服务商的流式设置")

            has_text = False
            text_bytes = 0
            async for event in _sse_events(response):
                if event == b"[DONE]":
                    if has_text:
                        return
                    raise InvalidStream()
                if not event:
                    continue
                payload = json.loads(event)
                if not isinstance(payload, dict) or payload.get("error"):
                    raise InvalidStream()
                choices = payload.get("choices")
                if not isinstance(choices, list):
                    raise InvalidStream()
                if not choices:
                    continue
                choice = choices[0]
                if not isinstance(choice, dict) or not isinstance(choice.get("delta"), dict):
                    raise InvalidStream()
                delta = choice["delta"].get("content")
                if delta is not None:
                    if not isinstance(delta, str):
                        raise InvalidStream()
                    text_bytes += len(delta.encode())
                    if text_bytes > MAX_RESPONSE_BYTES:
                        raise DomainError(502, "CHAT_LENGTH_LIMIT", "回复达到长度上限，已保留收到的内容")
                    if delta:
                        has_text = has_text or bool(delta.strip())
                        yield delta
                finish_reason = choice.get("finish_reason")
                if finish_reason == "length":
                    raise DomainError(502, "CHAT_LENGTH_LIMIT", "模型达到输出长度上限，已保留收到的内容")
                if finish_reason == "stop":
                    if has_text:
                        return
                    raise InvalidStream()
                if finish_reason is not None:
                    raise InvalidStream()
            # EOF without an explicit terminal event is an incomplete reply.
            raise InvalidStream()


async def chat_events(history, material=None, *, task_progress=None):
    if material is not None and not material["passages"] and not task_progress:
        page = material.get("page")
        text = (
            f"在当前资料的第 {page} 页没有找到可用于回答的文字。请核对页码，或换个关键词。"
            if page is not None else
            "在当前资料中没有找到与这个问题匹配的文字。可以换个关键词，或试试总结这份资料。"
        )
        yield _event("delta", text=text)
        yield _event("done")
        return

    try:
        options = {"task_progress": task_progress} if task_progress else {}
        async with aclosing(_text_deltas(history, material, **options)) as stream:
            async for text in stream:
                yield _event("delta", text=text)
    except DomainError as error:
        yield _event("error", code=error.code, message=str(error))
    except (TimeoutError, httpx.RequestError):
        yield _event("error", code="MODEL_UNAVAILABLE", message="模型连接超时或中断，请重试")
    except (InvalidStream, ValueError):
        yield _event("error", code="CHAT_STREAM_INVALID", message="模型回复中断或格式异常，请重试")
    else:
        if material and material.get("web"):
            entries = [
                f"[{index}] {source['title']} — {source['url']}"
                for index, source in enumerate(material["passages"], 1)
            ]
            yield _event("delta", text="\n\n联网检索来源\n" + "\n".join(entries))
        elif material and material["passages"]:
            locations = dict.fromkeys(
                f"第 {passage['page']} 页" if "page" in passage else f"第 {passage['line']} 行"
                for passage in material["passages"]
            )
            yield _event("delta", text="\n\n检索到的资料位置为" + "、".join(locations) + "。")
        yield _event("done")
