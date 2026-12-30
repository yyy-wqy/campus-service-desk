"""Give each browser entry its own URL and cookie namespace."""
import re
from uuid import uuid4
from urllib.parse import urlsplit

from django.conf import settings
from django.http import HttpResponse
from django.urls import get_script_prefix, set_script_prefix


SCOPE = re.compile(r"^/session/([0-9a-f]{32})(/.*)$")


class BrowserSessionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        match = SCOPE.match(request.path_info)
        if not match:
            if (request.method == "GET" and "text/html" in request.headers.get("Accept", "")
                    and not request.path_info.startswith(("/static/", "/media/", "/session/"))):
                response = HttpResponse(
                    '<!doctype html><html lang="zh-Hans"><head><meta charset="utf-8">'
                    '<title>校园智办</title></head><body>'
                    '<p>正在打开页面…</p><noscript>请启用 JavaScript 以使用独立账号会话。</noscript>'
                    f'<script src="/static/js/session-context.js?v=1" data-new-scope="{uuid4().hex}"></script>'
                    '</body></html>'
                )
                response["Cache-Control"] = "no-store"
                return response
            return self.get_response(request)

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
