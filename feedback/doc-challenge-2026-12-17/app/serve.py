# WSGI server with session middleware (the documented app.use() needs an App object; `lynpy serve` exposes none).
import sys
from socketserver import ThreadingMixIn
from wsgiref.simple_server import make_server, WSGIServer, WSGIRequestHandler
from lyn import App, Auth

app = App.from_config(".")
app.use(Auth.session_middleware(cookie_name="lyn_session"))


class Threaded(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class Quiet(WSGIRequestHandler):
    def log_message(self, *a):
        pass


port = int(sys.argv[1]) if len(sys.argv) > 1 else 9231
make_server("127.0.0.1", port, app, server_class=Threaded, handler_class=Quiet).serve_forever()
