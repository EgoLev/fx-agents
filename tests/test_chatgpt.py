"""ChatGPT subscription transport against a local HTTP stream and a synthetic sign-in (offline)."""
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src")]
from framex_agents import chatgpt


def token(exp, account="acct-1"):
    part = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return ".".join([part({"alg": "none"}), part({"exp": exp, "https://api.openai.com/auth": {
        "chatgpt_account_id": account, "chatgpt_plan_type": "pro"}}), "sig"])


class Stream(BaseHTTPRequestHandler):
    seen = []
    reply = b""
    status = 200

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Stream.seen.append((self.headers, body))
        self.send_response(Stream.status)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(Stream.reply)

    def log_message(self, *args):
        pass


def events(*items):
    return "".join("data: " + json.dumps(e) + "\n\n" for e in items).encode()


DONE = {"type": "response.completed", "response": {"status": "completed", "model": "m",
        "output": [{"type": "message", "content": [{"type": "output_text", "text": '{"a": 1}'}]}],
        "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}}}


class ChatGPTTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        self.token = token(int(time.time()) + 3600)
        self.write(self.token)
        patcher = patch.dict(os.environ, {"CODEX_HOME": self.home.name})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Stream)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/responses"
        Stream.seen, Stream.status, Stream.reply = [], 200, events({"type": "response.created"}, DONE)

    def write(self, value):
        (Path(self.home.name) / "auth.json").write_text(json.dumps({"tokens": {"access_token": value, "refresh_token": "r"}}))

    def test_streams_and_returns_the_final_response(self):
        reply = chatgpt.respond({"model": "m", "instructions": "x", "input": [], "stream": False, "store": True}, endpoint=self.url)
        self.assertEqual(chatgpt.output_text(reply), '{"a": 1}')
        headers, body = Stream.seen[0]
        self.assertIs(body["stream"], True)
        self.assertIs(body["store"], False)
        self.assertEqual(headers["originator"], "framex-agents")
        self.assertEqual(headers["ChatGPT-Account-ID"], "acct-1")

    def test_auth_file_is_never_written(self):
        before = (Path(self.home.name) / "auth.json").read_bytes()
        chatgpt.respond({"model": "m", "input": []}, endpoint=self.url)
        self.assertEqual((Path(self.home.name) / "auth.json").read_bytes(), before)

    def test_expired_sign_in_is_refused_without_a_request(self):
        self.write(token(int(time.time()) + 60))
        with self.assertRaisesRegex(chatgpt.ChatGPTError, "expired"):
            chatgpt.respond({"model": "m", "input": []}, endpoint=self.url)
        self.assertEqual(Stream.seen, [])

    def test_missing_sign_in(self):
        (Path(self.home.name) / "auth.json").unlink()
        with self.assertRaisesRegex(chatgpt.ChatGPTError, "codex login"):
            chatgpt.credential()

    def test_error_event_and_http_error_never_show_the_token(self):
        Stream.reply = events({"type": "error", "error": {"message": "bad " + self.token}})
        with self.assertRaises(chatgpt.ChatGPTError) as caught:
            chatgpt.respond({"model": "m", "input": []}, endpoint=self.url)
        self.assertNotIn(self.token, str(caught.exception))
        Stream.status, Stream.reply = 429, b'{"detail": "limit"}'
        with self.assertRaisesRegex(chatgpt.ChatGPTError, "usage limit") as caught:
            chatgpt.respond({"model": "m", "input": []}, endpoint=self.url)
        self.assertNotIn(self.token, str(caught.exception))

    def test_stream_without_final_response(self):
        Stream.reply = events({"type": "response.created"})
        with self.assertRaisesRegex(chatgpt.ChatGPTError, "without a final response"):
            chatgpt.respond({"model": "m", "input": []}, endpoint=self.url)


class ProviderTest(ChatGPTTest):
    """The agent loop's provider over the subscription: same Responses dialogue, own transport."""

    def provider(self):
        from framex_agents.providers import JsonProvider
        return JsonProvider(chatgpt.provider("chatgpt/m", 30, 1024) | {"endpoint": self.url})

    def test_tool_call_proposal_and_model_name(self):
        Stream.reply = events({"type": "response.completed", "response": {"status": "completed", "error": None,
            "incomplete_details": None, "usage": {"input_tokens": 4, "output_tokens": 3},
            "output": [{"type": "function_call", "call_id": "c1", "name": "_praxis_list", "arguments": "{}", "status": "completed"}]}})
        reply = self.provider().complete_tools({"model": "chatgpt/m", "instructions": "x", "store": False, "stream": False,
                                                "input": [{"role": "user", "content": "hi"}], "tools": [{"type": "function", "name": "_praxis_list"}]})
        self.assertEqual(reply.response_status, "complete", reply.problem)
        self.assertEqual(reply.tokens, 7)
        self.assertEqual(Stream.seen[0][1]["model"], "m")

    def test_sign_in_and_plan_limit_end_the_task(self):
        from framex.provider import ProviderHTTPError
        (Path(self.home.name) / "auth.json").unlink()
        with self.assertRaises(ProviderHTTPError) as caught:
            self.provider().complete_tools({"model": "chatgpt/m", "instructions": "x", "input": []})
        self.assertEqual((caught.exception.status, caught.exception.category), (401, "chatgpt_sign_in"))
        self.write(self.token)
        Stream.status, Stream.reply = 429, b"{}"
        with self.assertRaises(ProviderHTTPError) as caught:
            self.provider().complete_tools({"model": "chatgpt/m", "instructions": "x", "input": []})
        self.assertEqual(caught.exception.category, "insufficient_quota")

    def test_cost_is_zero_only_over_the_subscription(self):
        self.assertEqual(chatgpt.call_cost({"provider": {"adapter_version": chatgpt.ADAPTER}}), 0.0)
        self.assertIsNone(chatgpt.call_cost({"provider": {"adapter_version": "praxis-openrouter-tools-1"}, "response": {"usage": {}}}))
        self.assertEqual(chatgpt.call_cost({"response": {"usage": {"cost": 0.01}}}), 0.01)


if __name__ == "__main__":
    unittest.main()
