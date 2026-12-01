"""Opt-in browser boundary and owner-scoped conversation projections."""
import http.client
import json
import threading
import unittest

import test_service as support
from framex_agents.service_http import server


class WebTests(unittest.TestCase):
    setUp = support.ServiceTests.setUp
    close = support.ServiceTests.close
    open = support.ServiceTests.open
    submit = support.ServiceTests.submit
    request = support.ServiceTests.request

    def http(self, enabled=True):
        http = server(self.service, web_ui=enabled)
        thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02})
        thread.start()
        def cleanup():
            http.shutdown()
            http.server_close()
            thread.join(timeout=3)
        self.addCleanup(cleanup)
        return f"http://127.0.0.1:{http.server_port}"

    def raw(self, base, route, *, method="GET", headers=(), body=None):
        connection = http.client.HTTPConnection("127.0.0.1", int(base.rsplit(":", 1)[1]), timeout=8)
        try:
            connection.putrequest(method, route, skip_host=any(key == "Host" for key, _ in headers))
            for key, value in headers:
                connection.putheader(key, value)
            connection.endheaders(body)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_browser_is_opt_in_and_needs_the_exact_loopback_host(self):
        self.open()
        base = self.http(False)
        for route in ("/", "/ui.js", "/activity.js", "/artifacts.js", "/v1/ui/session", "/v1/ui/conversations",
                      "/v1/ui/schedules", "/v1/ui/notifications/pending"):
            self.assertEqual(self.request(base, route)[0], 404)
        self.assertEqual(self.request(base, "/v1/status", headers={"Origin": base})[0], 403)
        enabled = self.http()
        port = enabled.rsplit(":", 1)[1]
        self.assertEqual(self.raw(enabled, "/")[0], 200)
        # No sign-in: the page's own requests are admitted; a request without Host, or a rebound name, is not.
        self.assertEqual(self.raw(enabled, "/v1/ui/session", headers=[("Host", "127.0.0.1:" + port)])[0], 200)
        self.assertEqual(self.raw(enabled, "/v1/ui/session", headers=[("Host", "attacker.example:" + port)])[0], 403)
        self.assertEqual(self.raw(enabled, "/v1/ui/session", headers=[("Host", "localhost:" + port)])[0], 403)
        for route in ("/v1/ui/auto-login", "/v1/ui/sign-in", "/v1/ui/register", "/v1/ui/account"):
            self.assertEqual(self.raw(enabled, route, headers=[("Host", "127.0.0.1:" + port)])[0], 404)

    def test_assets_are_pinned_bounded_and_contain_no_principal_data(self):
        self.open()
        base = self.http()
        for route, mime in (("/", "text/html"), ("/ui.js", "text/javascript"), ("/activity.js", "text/javascript"), ("/artifacts.js", "text/javascript"),
                            ("/ui.css", "text/css"), ("/favicon.svg", "image/svg+xml")):
            code, headers, body = self.raw(base, route)
            self.assertEqual(code, 200)
            self.assertTrue(headers["Content-Type"].startswith(mime))
            self.assertEqual(int(headers["Content-Length"]), len(body))
            self.assertLess(len(body), 65536)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
            self.assertIn("form-action 'none'", headers["Content-Security-Policy"])
            self.assertNotIn("Set-Cookie", headers)
            self.assertNotIn("Access-Control-Allow-Origin", headers)
            for private in (str(self.path), str(self.workspace)):
                self.assertNotIn(private.encode(), body)
        self.assertEqual(self.request(base, "/../service.py")[0], 404)
        self.assertEqual(self.request(base, "/static/index.html")[0], 404)
        self.assertEqual(self.raw(base, "/?token=anything")[0], 400)
        self.assertEqual(self.raw(base, "/", headers=[("Content-Length", "1")], body=b"x")[0], 400)

    def test_exact_browser_origin_and_fetch_metadata(self):
        self.open()
        base = self.http()
        for origin in ("https://foreign.invalid", "null", base + "/", base.replace("127.0.0.1", "localhost")):
            self.assertEqual(self.request(base, "/v1/status", headers={"Origin": origin})[0], 403)
        for site in ("cross-site", "same-site"):
            self.assertEqual(self.request(base, "/v1/status", headers={"Sec-Fetch-Site": site})[0], 403)
        self.assertEqual(self.request(base, "/v1/status", headers={"Host": "foreign.invalid"})[0], 403)
        self.assertEqual(self.raw(base, "/", headers=[("Origin", base), ("Origin", base)])[0], 403)
        self.assertEqual(self.raw(base, "/", headers=[("Sec-Fetch-Site", "none"), ("Sec-Fetch-Site", "none")])[0], 403)
        self.assertEqual(self.request(base, "/v1/status", headers={"Origin": base, "Sec-Fetch-Site": "same-origin"})[0], 200)
        code, headers, _ = self.raw(base, "/v1/messages", method="OPTIONS", headers=[("Origin", "https://foreign.invalid")])
        self.assertGreaterEqual(code, 400)
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_session_shows_the_local_scope_choices(self):
        self.open()
        base = self.http()
        code, alice = self.request(base, "/v1/ui/session")
        self.assertEqual(code, 200)
        self.assertEqual(alice["principal"], "alice")
        self.assertTrue(alice["permissions"]["allow_write"])
        self.assertTrue(alice["authored_demo"])
        self.assertEqual(alice["workspace"], "alice")
        self.assertNotIn("account", alice)
        for private in (str(self.root), "endpoint"):
            self.assertNotIn(private, json.dumps(alice))

    def test_message_projection_preserves_full_text_and_native_outcome(self):
        text = "Untrusted <script>alert(1)</script>\n" + "A" * 15000 + "\nLAST LINE"
        svc = self.open({"Hello": support.answer(text)})
        base = self.http()
        payload = {"idempotency_key": "browser", "request": "Hello", "options": {"allow_write": True}}
        code, accepted = self.request(base, "/v1/messages", payload, headers={"Origin": base})
        self.assertEqual(code, 202)
        pending = self.request(base, "/v1/ui/messages/" + accepted["message"])[1]
        self.assertEqual((pending["request"], pending["execution_status"]), ("Hello", "queued"))
        self.assertTrue(pending["options"]["allow_write"])
        svc.work_once()
        code, result = self.request(base, "/v1/ui/messages/" + accepted["message"])
        self.assertEqual(code, 200)
        self.assertEqual(result["answer"], text)
        self.assertEqual((result["execution_status"], result["workflow_status"]), ("finished", "completed"))
        self.assertFalse(result["uncertain"])
        self.assertEqual(self.request(base, "/v1/ui/messages/" + "0" * 32)[0], 404)
        self.assertEqual(self.request(base, "/v1/messages", payload)[1]["message"], accepted["message"])

    def test_paginated_history_tracks_conversation_tail(self):
        svc = self.open()
        messages = []
        for index in range(35):
            item = self.submit(key=f"history-{index}")
            messages.append(item)
            svc.stop("alice", item["message"])
        base = self.http()
        first = self.request(base, "/v1/ui/conversations")[1]
        self.assertEqual(len(first["conversations"]), 32)
        second = self.request(base, "/v1/ui/conversations/before/" + str(first["next_before"]))[1]
        self.assertEqual(len(second["conversations"]), 3)
        self.assertIsNone(second["next_before"])
        self.assertEqual([c["conversation"] for c in first["conversations"] + second["conversations"]],
                         [m["conversation"] for m in reversed(messages)])
        self.submit(key="followup", conversation=messages[0]["conversation"], after=messages[0]["message"])
        newest = self.request(base, "/v1/ui/conversations")[1]["conversations"][0]
        self.assertEqual(newest["conversation"], messages[0]["conversation"])
        self.assertEqual(newest["execution_status"], "queued")
        for cursor in ("0", "9223372036854775808"):
            self.assertEqual(self.request(base, "/v1/ui/conversations/before/" + cursor)[0], 400)


if __name__ == "__main__":
    unittest.main()
