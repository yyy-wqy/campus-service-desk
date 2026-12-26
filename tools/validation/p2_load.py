"""Run a five-minute P2 HTTP test against a fresh, loopback-only database."""
import threading
from django.core.servers.basehttp import ThreadedWSGIServer, WSGIRequestHandler
from django.core.wsgi import get_wsgi_application
from .prepare import prepare, settings
from .load import run


def main():
    if settings.SETTINGS_MODULE != "tools.validation.settings":
        raise RuntimeError("Use tools.validation.settings")
    prepare()
    with ThreadedWSGIServer(("127.0.0.1", 0), WSGIRequestHandler) as server:
        server.set_app(get_wsgi_application())
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            run(settings.VALIDATION_ROOT, f"http://127.0.0.1:{server.server_port}", p1=True, p2=True)
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    main()
