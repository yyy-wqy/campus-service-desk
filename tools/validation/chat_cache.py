"""Check a warm browser cache across the inline-chat to dialog upgrade.

Run: python -m tools.validation.chat_cache
Uses a temporary HTTP fixture, not the working database or logged-in sessions.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit


def main():
    os.environ.setdefault("PYTHON_DOTENV_DISABLED", "1")
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
    import django
    django.setup()
    from django.template.loader import render_to_string
    from playwright.sync_api import sync_playwright, expect

    root = Path(__file__).resolve().parents[2]
    reporter = SimpleNamespace(pk=1)
    worker = SimpleNamespace(real_name="测试维修员", username="test-worker")
    ticket = SimpleNamespace(pk=2, reporter_id=1, current_assignee=worker,
                             number="TEST-002", title="缓存升级验证")
    panel = render_to_string("chat/_panel.html", {
        "user": reporter, "ticket": ticket, "can_read_chat": True,
        "can_send_chat": True, "csrf_token": "test-only",
    })
    html = f'<!doctype html><html><head><meta charset="utf-8"></head><body>{panel}</body></html>'
    static_requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            cache = "no-store"
            content_type = "text/html; charset=utf-8"
            if path == "/warm":
                # The previous inline-chat script had no dialog click handler.
                body = '<script src="/static/js/chat.js"></script>'
            elif path == "/tickets/2/":
                self.server.upgraded = True
                body = html
            elif path.startswith("/static/js/"):
                static_requests.append(self.path)
                content_type = "text/javascript; charset=utf-8"
                cache = "public, max-age=86400"
                if path == "/static/js/chat.js" and not self.server.upgraded:
                    body = "window.legacyChatScriptLoaded = true;"
                else:
                    body = (root / path.lstrip("/")).read_text(encoding="utf-8")
            elif path == "/chat/2/messages/":
                content_type = "application/json"
                body = json.dumps({"messages": [], "has_more": False, "can_send": True,
                                   "notice": "", "peer": {"name": "测试维修员", "role": "维修员"}})
            else:
                self.send_error(404)
                return
            data = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", cache)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.upgraded = False
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(channel="msedge", headless=True)
                page = browser.new_page()
                base = f"http://127.0.0.1:{server.server_port}"
                page.goto(base + "/warm")
                assert page.evaluate("window.legacyChatScriptLoaded === true")
                page.goto(base + "/tickets/2/")
                page.locator("#chat-open").click()
                expect(page.locator("#chat-dialog")).to_be_visible(timeout=2000)
                expect(page.locator("#chat-content")).to_be_enabled()
                page.locator("#chat-close").click()
                expect(page.locator("#chat-dialog")).not_to_be_visible()
                assert static_requests.count("/static/js/chat.js") == 1
                assert any(url.startswith("/static/js/chat.js?") for url in static_requests)
                browser.close()
            print(json.dumps({"result": "PASS", "static_requests": static_requests,
                              "check": "cached legacy script does not break the new dialog"}))
        finally:
            server.shutdown()
            thread.join(timeout=5)


if __name__ == "__main__":
    main()
