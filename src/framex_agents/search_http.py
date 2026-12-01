"""Timed search-provider leaf. Credentials never enter the host reply."""
import base64
import json
import os
import re
import signal
import sys
from urllib.parse import urlencode

# Started with -P, so this directory is not on sys.path (framex_agents/calendar.py would
# shadow the standard library); the sibling module is loaded from its file.
import importlib.util
from pathlib import Path
_spec = importlib.util.spec_from_file_location("research_http", Path(__file__).with_name("research_http.py"))
research_http = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(research_http)
TIMEOUT, failure, fetch = research_http.TIMEOUT, research_http.failure, research_http.fetch


def search(request):
    key = os.environ.get(request["key_env"], "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,512}", key):
        return failure("search_credential_unavailable")
    query = request["query"]
    if not isinstance(query, str) or not query.strip() or len(query.encode()) > 400 or len(query.split()) > 50:
        return failure("invalid_search_query")
    url = request["endpoint"] + "?" + urlencode({"q": query, "count": 5, "result_filter": "web",
        "safesearch": "moderate", "text_decorations": "false", "spellcheck": "false"})
    result = fetch(url, headers={"Accept": "application/json", "X-Subscription-Token": key})
    body = base64.b64decode(result["body"])
    decoded = body.decode("utf-8", errors="replace")
    try:
        # Preserve duplicate fields here: a later duplicate must not hide an
        # escaped credential before the host rejects the ambiguous JSON.
        decoded += json.dumps(json.loads(decoded, object_pairs_hook=list), ensure_ascii=False)
    except (ValueError, RecursionError):
        pass
    if key in decoded or key in json.dumps(result):
        return failure("credential_echo_withheld")
    return result


if __name__ == "__main__":
    signal.setitimer(signal.ITIMER_REAL, TIMEOUT)
    try:
        raw = sys.stdin.buffer.read(4097)
        if len(raw) > 4096:
            raise ValueError("oversized request")
        result = search(json.loads(raw))
    except Exception:
        result = failure("search_transport_unavailable")
    print(json.dumps(result), flush=True)
