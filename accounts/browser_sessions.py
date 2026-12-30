"""Give each browser entry its own URL and cookie namespace."""
import re
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponse
from django.urls import get_script_prefix, set_script_prefix
from django.utils.html import escape


SCOPE = re.compile(r"^/session/([0-9a-f]{32})(/.*)$")


class BrowserSessionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def _redirect_bridge(self, response):
        """Let a tab with sessionStorage restore its scope before a redirect."""
        location = response.get("Location")
        if not location:
            return response
        target = urlsplit(location)
        if target.scheme or target.netloc or not location.startswith("/"):
            return response
        fallback = escape(location)
        bridge = HttpResponse(
            '<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            '<title>正在打开页面…</title>'
            '<script src="/static/js/session-context.js?v=1"></script>'
            f'<noscript><meta http-equiv="refresh" content="0;url={fallback}"></noscript>'
            '</head><body><p>正在打开页面…</p>'
            f'<p><a href="{fallback}">继续</a></p></body></html>'
        )
        bridge["Cache-Control"] = "no-store"
        for name, cookie in response.cookies.items():
            bridge.cookies[name] = cookie.value
            bridge.cookies[name].update(cookie)
        return bridge

    def __call__(self, request):
        match = SCOPE.match(request.path_info)
        if not match:
            # Unscoped URLs are the ordinary site. Without JavaScript they work
            # as before; the browser script upgrades them to an isolated scope
            # when it runs. Never answer them with a JavaScript-only document.
            response = self.get_response(request)
            if response.get("Content-Type", "").startswith("text/html"):
                response["Cache-Control"] = "no-store"
                if (request.method == "GET" and "text/html" in request.headers.get("Accept", "")
                        and not request.path_info.startswith("/accounts/reset/")
                        and response.status_code in (301, 302, 303, 307, 308)):
                    return self._redirect_bridge(response)
            return response

        scope, path = match.groups()
        prefix = f"/session/{scope}"
        cookie_names = (settings.SESSION_COOKIE_NAME, settings.CSRF_COOKIE_NAME, "messages")
        for name in cookie_names:
            value = request.COOKIES.pop(f"{name}_{scope}", None)
            request.COOKIES.pop(name, None)
            if value is not None:
                request.COOKIES[name] = value

        previous_prefix = get_script_prefix()
        request.path_info = path
        request.META["PATH_INFO"] = path
        request.META["SCRIPT_NAME"] = prefix
        set_script_prefix(prefix)
        try:
            response = self.get_response(request)
        finally:
            set_script_prefix(previous_prefix)

        for name in cookie_names:
            if name in response.cookies:
                cookie = response.cookies.pop(name)
                scoped_name = f"{name}_{scope}"
                response.cookies[scoped_name] = cookie.value
                response.cookies[scoped_name].update(cookie)
                response.cookies[scoped_name]["path"] = prefix + "/"

        # Also cover existing views returning literal root-relative redirects.
        location = response.get("Location")
        if location:
            target = urlsplit(location)
            if not target.netloc and not target.scheme and location.startswith("/"):
                if not target.path.startswith(("/session/", "/static/", "/media/")):
                    response["Location"] = prefix + location
        response["Cache-Control"] = "no-store"
        return response
