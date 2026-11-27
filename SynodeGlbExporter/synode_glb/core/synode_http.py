"""Small JSON / binary HTTP client for the Synode plugin API (stdlib only, no Fusion dependency).

* Requests and responses are JSON, except chunk uploads (raw bytes).
* Errors are raised as HttpError with the plugin API error code (`error`) and its
  user-facing description (`error_description`).
* Redirects are never followed, so a Bearer token cannot be forwarded to another host.
* No proxy is used for servers on this computer (localhost), the system proxy settings otherwise.
"""

import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional

USER_AGENT = "Mozilla/5.0 (compatible; SynodeFusionAddin/1.1)"
MAX_RESPONSE_BYTES = 1024 * 1024
_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


class HttpError(Exception):
    """Failed request. `status` is 0 when the server could not be reached."""

    def __init__(self, status: int, code: str, description: str, retryable: bool = False):
        super().__init__(description or code)
        self.status = status
        self.code = code
        self.description = description or code
        self.retryable = retryable


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # urllib then raises HTTPError with the 3xx status


_OPENERS = {}


def _opener(url: str):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    local = host in _LOOPBACK_HOSTS
    if local not in _OPENERS:
        handlers = [_NoRedirect()]
        if local:
            handlers.append(urllib.request.ProxyHandler({}))
        _OPENERS[local] = urllib.request.build_opener(*handlers)
    return _OPENERS[local]


def _read_limited(response) -> bytes:
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise HttpError(response.status, "invalid_response", "The server response is too large.")
    return data


def _error_from_body(status: int, raw: bytes) -> HttpError:
    code = "http_{}".format(status)
    description = ""
    try:
        body = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        body = None
    if isinstance(body, dict):
        if isinstance(body.get("error"), str) and body["error"]:
            code = body["error"]
        for key in ("error_description", "message"):
            if isinstance(body.get(key), str) and body[key].strip():
                description = body[key].strip()
                break
    if not description:
        description = "The server answered HTTP {}.".format(status)
    return HttpError(status, code, description, retryable=status >= 500 or status == 429)


def request_json(method: str, url: str, body=None, headers: Optional[dict] = None, timeout: float = 30.0,
                 data: Optional[bytes] = None, content_type: str = "application/octet-stream") -> dict:
    """Sends a request and returns the decoded JSON object of a 2xx response.

    `body` is sent as JSON; `data` (bytes) is sent as is with `content_type`.
    """
    request_headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    payload = None
    if body is not None:
        payload = json.dumps(body).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    elif data is not None:
        payload = bytes(data)
        request_headers["Content-Type"] = content_type
    if payload is not None:
        request_headers["Content-Length"] = str(len(payload))
    request_headers.update(headers or {})

    request = urllib.request.Request(url, data=payload, method=method.upper(), headers=request_headers)
    host = urllib.parse.urlsplit(url).netloc
    try:
        with _opener(url).open(request, timeout=timeout) as response:
            status = response.status
            raw = _read_limited(response)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(MAX_RESPONSE_BYTES)
        except Exception:
            raw = b""
        finally:
            exc.close()
        if 300 <= exc.code < 400:
            raise HttpError(exc.code, "unexpected_redirect",
                            "The server at {} answered with a redirect (HTTP {}). Check the Synode address in "
                            "config.json.".format(host, exc.code))
        raise _error_from_body(exc.code, raw)
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, socket.timeout):
            raise HttpError(0, "timeout", "{} did not respond in time.".format(host), retryable=True)
        raise HttpError(0, "network_error", "Cannot connect to {}: {}".format(host, reason), retryable=True)
    except socket.timeout:
        raise HttpError(0, "timeout", "{} did not respond in time.".format(host), retryable=True)
    except (http.client.HTTPException, OSError) as exc:
        raise HttpError(0, "network_error", "The connection to {} failed: {}".format(host, exc), retryable=True)

    if not raw:
        return {}
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        result = None
    if not isinstance(result, dict):
        raise HttpError(status, "invalid_response",
                        "The server at {} did not answer like the Synode plugin API.".format(host))
    return result
