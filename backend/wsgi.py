"""WSGI entry point for hosts that cannot run ASGI (e.g. PythonAnywhere).

A WSGI server calls `application(environ, start_response)`. The previous version
of this file wrapped our ASGI app in Starlette's `WSGIMiddleware`, which expects
a *WSGI* app and returns *another ASGI* callable — so every request failed with
`TypeError: WSGIMiddleware.__call__() missing 1 required positional argument:
'send'`. Deployment via PA_INSTRUCTIONS.md could never have worked.

a2wsgi names its adapters by the app you *pass in*, not by what you get out:
  * WSGIMiddleware(wsgi_app) -> ASGI wrapper   (wrong direction for us)
  * ASGIMiddleware(asgi_app) -> WSGI wrapper   (what a WSGI host needs)
Hence the adapter below is ASGIMiddleware, despite reading backwards.
"""
from a2wsgi import ASGIMiddleware

from main import app as asgi_app

#: The object a WSGI host imports: `from wsgi import application`
application = ASGIMiddleware(asgi_app)
