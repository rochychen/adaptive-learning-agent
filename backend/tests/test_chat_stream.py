import asyncio
import json
import os
import unittest
from contextlib import aclosing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from unittest.mock import patch

from app.chat_stream import chat_events, save_streamed_reply

HISTORY = [{"role": "user", "content": "解释一下列表"}]


def sse(delta, finish_reason=None):
    payload = {"choices": [{"delta": delta, "finish_reason": finish_reason}]}
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\r\n\r\n").encode()


@contextmanager
def fake_stream(write_body, *, status=200):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append((self.path, self.headers.get("Authorization"), body))
            self.send_response(status)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.end_headers()
            try:
                write_body(self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {
                "QUESTION_MODEL_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
                "QUESTION_MODEL_NAME": "fake-stream-model",
                "QUESTION_MODEL_API_KEY": "fake-stream-key",
            }):
                yield received
        finally:
            server.shutdown()
            thread.join(timeout=5)


class ChatStreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_closing_a_saved_stream_preserves_partial_reply(self):
        saved = []

        async def frames():
            yield b'{"type":"delta","text":"partial"}\n'
            yield b'{"type":"done"}\n'

        async with aclosing(save_streamed_reply(frames(), lambda *args: saved.append(args))) as stream:
            self.assertEqual(json.loads(await anext(stream)), {"type": "delta", "text": "partial"})
        self.assertEqual(saved, [("partial", False)])

    async def test_delivers_first_delta_before_provider_finishes(self):
        send_tail = Event()
        first = sse({"content": "你好"})
        split = first.index("你".encode()) + 1

        def write(output):
            output.write(sse({"role": "assistant"}))
            output.write(first[:split])
            output.flush()
            output.write(first[split:-1])
            output.flush()
            output.write(first[-1:])
            output.flush()
            if send_tail.wait(6):
                output.write(sse({"content": "，列表。\n"}))
                output.write(sse({}, "stop"))
                output.flush()

        with fake_stream(write) as requests:
            try:
                async with asyncio.timeout(5), aclosing(chat_events(HISTORY)) as stream:
                    first_event = json.loads(await anext(stream))
                    self.assertEqual(first_event, {"type": "delta", "text": "你好"})
                    self.assertFalse(send_tail.is_set())
                    send_tail.set()
                    remaining = [json.loads(event) async for event in stream]
            finally:
                send_tail.set()
        self.assertEqual(remaining, [{"type": "delta", "text": "，列表。\n"}, {"type": "done"}])
        self.assertEqual(requests[0][0], "/v1/chat/completions")
        self.assertEqual(requests[0][1], "Bearer fake-stream-key")
        self.assertTrue(requests[0][2]["stream"])
        self.assertEqual(requests[0][2]["messages"][1:], HISTORY)

    async def test_clean_done_ignores_reasoning_content(self):
        def write(output):
            output.write(sse({"reasoning_content": "hidden"}))
            output.write(sse({"content": "可见回复"}))
            output.write(b"data: [DONE]\n\n")
            output.flush()

        with fake_stream(write):
            events = [json.loads(event) async for event in chat_events(HISTORY)]
        self.assertEqual(events, [{"type": "delta", "text": "可见回复"}, {"type": "done"}])

    async def test_truncated_stream_preserves_delta_and_reports_error(self):
        def write(output):
            output.write(sse({"content": "收到一半"}))
            output.flush()

        with fake_stream(write):
            events = [json.loads(event) async for event in chat_events(HISTORY)]
        self.assertEqual(events[0], {"type": "delta", "text": "收到一半"})
        self.assertEqual(events[1]["type"], "error")
        self.assertEqual(events[1]["code"], "CHAT_STREAM_INVALID")
        self.assertEqual(len(events), 2)

    async def test_auth_failure_is_forwarded_as_safe_error(self):
        with fake_stream(lambda output: output.write(b"upstream private details"), status=401):
            events = [json.loads(event) async for event in chat_events(HISTORY)]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["code"], "MODEL_AUTH_ERROR")
        self.assertNotIn("upstream private details", str(events))

    async def test_stream_can_close_before_provider_finishes(self):
        send_tail = Event()

        def write(output):
            output.write(sse({"content": "先给一部分"}))
            output.flush()
            send_tail.wait(6)

        with fake_stream(write):
            try:
                async with asyncio.timeout(5), aclosing(chat_events(HISTORY)) as stream:
                    self.assertEqual(json.loads(await anext(stream))["text"], "先给一部分")
                self.assertFalse(send_tail.is_set())
            finally:
                send_tail.set()
