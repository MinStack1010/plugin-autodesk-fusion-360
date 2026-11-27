"""Browser login to Synode: OAuth 2.0 Authorization Code + PKCE for native apps (RFC 7636, RFC 8252).

Flow (no Fusion dependency, so it can be tested with any Python 3.7+):
1. LoginFlow creates a PKCE verifier/challenge, a random `state` and a one-shot HTTP
   receiver on 127.0.0.1 (random port): redirect_uri = http://127.0.0.1:PORT/callback.
2. The browser opens `{synode_web_url}/{locale}/plugin/authorize?...`; the user logs in to
   Synode Projects (password, Google, ...) and allows the plugin.
3. Synode redirects the browser to the redirect_uri with `code` and `state`.
4. exchange_code() swaps the code (+ PKCE verifier) for the plugin's own tokens at
   `{synode_web_url}/plugin-api/oauth/token`. The password never reaches the plugin.
"""

import base64
import hashlib
import hmac
import html
import secrets
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional

from .synode_http import request_json

CALLBACK_PATH = "/callback"
TOKEN_PATH = "/plugin-api/oauth/token"


# --------------------------------------------------------------------- PKCE
def generate_code_verifier() -> str:
    """86 characters of [A-Za-z0-9_-] (RFC 7636: 43-128 unreserved characters)."""
    return secrets.token_urlsafe(64)[:128]


def code_challenge_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def generate_state() -> str:
    return secrets.token_urlsafe(32)


def build_authorize_url(web_url: str, locale: str, client_id: str, redirect_uri: str, state: str,
                        code_challenge: str) -> str:
    query = urllib.parse.urlencode([
        ("client_id", client_id),
        ("redirect_uri", redirect_uri),
        ("state", state),
        ("code_challenge", code_challenge),
        ("code_challenge_method", "S256"),
        ("response_type", "code"),
    ])
    return "{}/{}/plugin/authorize?{}".format(web_url.rstrip("/"), locale, query)


# ------------------------------------------------------------ token endpoint
def exchange_code(web_url: str, client_id: str, redirect_uri: str, code: str, code_verifier: str,
                  timeout: float = 30.0) -> dict:
    return request_json("POST", web_url.rstrip("/") + TOKEN_PATH, body={
        "grant_type": "authorization_code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code": code,
        "code_verifier": code_verifier,
    }, timeout=timeout)


def refresh_tokens(web_url: str, client_id: str, refresh_token: str, access_token: Optional[str] = None,
                   organization_id=None, workspace_id=None, timeout: float = 30.0) -> dict:
    """The previous access token is sent too: the Synode account service expects it with the refresh token."""
    body = {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh_token}
    if organization_id and workspace_id:
        body["organization_id"] = organization_id
        body["workspace_id"] = workspace_id
    headers = {"Authorization": "Bearer " + access_token} if access_token else None
    return request_json("POST", web_url.rstrip("/") + TOKEN_PATH, body=body, headers=headers, timeout=timeout)


# ------------------------------------------------------------ loopback redirect
class CallbackResult:
    """What the browser brought back: a code, or an OAuth error (e.g. access_denied)."""

    def __init__(self, code: Optional[str] = None, error: Optional[str] = None,
                 error_description: Optional[str] = None):
        self.code = code
        self.error = error
        self.error_description = error_description


_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title} - Synode for Autodesk Fusion</title>
<style>
body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
font-family:-apple-system,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;color:#fff;
background:linear-gradient(180deg,#000000,#2B575D)}}
main{{max-width:480px;margin:24px;padding:40px 32px;border-radius:10px;background:rgba(17,24,39,.85);text-align:center}}
h1{{font-size:22px;margin:0 0 12px}}p{{margin:0;line-height:1.5;color:#d1d5db}}
.mark{{font-size:44px;line-height:1;margin-bottom:16px;color:{color}}}
</style></head>
<body><main><div class="mark">{mark}</div><h1>{title}</h1><p>{text}</p></main></body></html>
"""


def _page(title: str, text: str, ok: bool) -> bytes:
    return _PAGE.format(title=html.escape(title), text=html.escape(text), mark="&#10003;" if ok else "&#9888;",
                        color="#4CAF50" if ok else "#FB8C00").encode("utf-8")


class _CallbackHandler(BaseHTTPRequestHandler):
    server_version = "SynodeFusion/1.1"
    sys_version = ""
    timeout = 15  # seconds; idle browser connections must not keep threads alive

    def do_GET(self):
        receiver = self.server.receiver
        parts = urllib.parse.urlsplit(self.path)
        if parts.path != CALLBACK_PATH:
            self._send(404, _page("Not found", "This address is only used to finish the Synode login.", False))
            return

        params = urllib.parse.parse_qs(parts.query, keep_blank_values=True)

        def first(name):
            values = params.get(name)
            return values[0] if values else ""

        if not receiver.matches_state(first("state")):
            # Not our login attempt (old tab, forged request): ignore it and keep waiting.
            self._send(400, _page("Login request not recognized",
                                  "This response does not belong to the current login attempt. Start the login "
                                  "again from Autodesk Fusion.", False))
            return

        error = first("error")
        code = first("code")
        if error:
            accepted = receiver.finish(CallbackResult(error=error[:100], error_description=first("error_description")[:500]))
            page = _page("Login cancelled", "You can close this tab and return to Autodesk Fusion.", False)
        elif code:
            accepted = receiver.finish(CallbackResult(code=code))
            page = _page("Connected to Synode", "You can close this tab and return to Autodesk Fusion.", True)
        else:
            self._send(400, _page("Login failed", "The login response is incomplete. Start the login again from "
                                                  "Autodesk Fusion.", False))
            return

        if not accepted:
            page = _page("Already completed", "This login was already completed. You can close this tab.", True)
        self._send(200, page)

    def do_POST(self):
        self._send(405, _page("Not allowed", "This address is only used to finish the Synode login.", False))

    def _send(self, status: int, body: bytes):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass  # never log request lines: they contain the authorization code


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False


class LoopbackReceiver:
    """One-shot HTTP server on 127.0.0.1 that receives the OAuth redirect (only accepts the expected `state`)."""

    def __init__(self, expected_state: str):
        self._expected_state = expected_state
        self._result = None
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._server = _Server(("127.0.0.1", 0), _CallbackHandler)
        self._server.receiver = self
        self._thread = None
        self.port = self._server.server_address[1]
        self.redirect_uri = "http://127.0.0.1:{}{}".format(self.port, CALLBACK_PATH)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.2},
                                            name="SynodeLoginCallback", daemon=True)
            self._thread.start()

    def matches_state(self, state: str) -> bool:
        return bool(state) and hmac.compare_digest(state.encode("utf-8"), self._expected_state.encode("utf-8"))

    def finish(self, result: CallbackResult) -> bool:
        with self._lock:
            if self._result is not None:
                return False
            self._result = result
        self._done.set()
        return True

    def wait(self, timeout: Optional[float] = None) -> Optional[CallbackResult]:
        self._done.wait(timeout)
        return self._result

    def close(self) -> None:
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(2.0)
            self._thread = None
        self._server.server_close()


class LoginFlow:
    """One browser login attempt. Use as a context manager (or call close()) to stop the receiver."""

    def __init__(self, web_url: str, locale: str, client_id: str):
        self.web_url = web_url.rstrip("/")
        self.client_id = client_id
        self.code_verifier = generate_code_verifier()
        self.state = generate_state()
        self._receiver = LoopbackReceiver(self.state)
        self.redirect_uri = self._receiver.redirect_uri
        self.authorize_url = build_authorize_url(self.web_url, locale, client_id, self.redirect_uri, self.state,
                                                 code_challenge_s256(self.code_verifier))

    def start(self) -> None:
        self._receiver.start()

    def poll(self, timeout: float = 0.0) -> Optional[CallbackResult]:
        """Returns the callback result once the browser came back, else None (after waiting `timeout` seconds)."""
        return self._receiver.wait(timeout)

    def close(self) -> None:
        self._receiver.close()

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False
