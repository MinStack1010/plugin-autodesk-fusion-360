"""Connection of the add-in to Synode Projects: browser login, saved session and Asset Library upload.

No Fusion dependency (works with any Python 3.7+). The Fusion commands (fusion/synode_commands.py) use it:

* start_login() / complete_login(): OAuth 2.0 Authorization Code + PKCE in the user's web browser
  (core/oauth.py); the resulting session (access + refresh token, user, workspace) is saved with
  TokenStore (DPAPI on Windows), never the password.
* access_token(): returns a valid access token and refreshes it shortly before it expires, so the user
  does not have to log in again for every upload. A rejected refresh clears the session (AuthError).
* upload_glb(): validates the GLB and uploads it in chunks to the Asset Library of the workspace chosen
  at login (`/plugin-api/assets/uploads`). It makes no Fusion API call, so it can run in a worker thread.
"""

import os
import re
import struct
import threading
import time
import urllib.parse
from typing import Callable, Optional

from .errors import AuthError, ExportCancelled, ExportError, UploadError
from .oauth import CallbackResult, LoginFlow, exchange_code, refresh_tokens
from .synode_http import HttpError, request_json
from .token_store import TokenStore, expiry_from_response

HEALTH_PATH = "/plugin-api/health"
HEALTH_SERVICE = "synode-plugin-api"
ME_PATH = "/plugin-api/me"
UPLOADS_PATH = "/plugin-api/assets/uploads"
CHUNK_PATH = "/plugin-api/assets/uploads/chunks/{}"
UPLOAD_TOKEN_HEADER = "X-Synode-Upload-Token"
ASSET_LIBRARY_PATH = "/asset-library"

REQUEST_TIMEOUT_SECONDS = 30.0
HEALTH_TIMEOUT_SECONDS = 10.0  # short: only checks that Synode Projects is reachable before the browser opens
CANCEL_POLL_SECONDS = 0.1  # how often a retry delay checks for cancellation
REFRESH_MARGIN_SECONDS = 60.0  # the access token is refreshed when it expires within this delay
MIN_VALID_SECONDS = 5.0  # an access token closer than this to its expiry is not used any more
RETRY_DELAYS_SECONDS = (1.0, 2.0, 4.0)  # retries of a chunk after a network / server error

MIN_GLB_BYTES = 20
MAX_GLB_BYTES = 1024 * 1024 * 1024  # Asset Library limit for 3D files
MAX_CHUNK_BYTES = 64 * 1024 * 1024
MAX_ASSET_NAME_LENGTH = 200
GLB_MAGIC = 0x46546C67  # "glTF"
GLB_VERSION = 2
GLB_CHUNK_JSON = 0x4E4F534A  # "JSON"
GLB_HEADER_BYTES = 20  # 12-byte file header + 8-byte header of the first (JSON) chunk

_CONTROL_CHARACTERS = re.compile(r"[\x00-\x1f\x7f]")
_WHITESPACE = re.compile(r"\s+")
_USER_KEYS = ("id", "email", "name")
_SESSION_KEYS = ("organization_id", "workspace_id", "organization_name", "workspace_name")


# ----------------------------------------------------------------- helpers
def clean_asset_name(value) -> str:
    """Same normalisation as the plugin API: no control characters, single spaces, at most 200 characters."""
    if not isinstance(value, str):
        return ""
    text = _WHITESPACE.sub(" ", _CONTROL_CHARACTERS.sub("", value)).strip()
    return text[:MAX_ASSET_NAME_LENGTH].strip()


def check_glb_file(path: str) -> int:
    """Checks that `path` is a complete glTF 2.0 binary file accepted by the Asset Library; returns its size."""
    name = os.path.basename(path)
    if not name.lower().endswith(".glb"):
        raise ExportError("Only .glb files can be uploaded to the Asset Library:\n{}".format(path))
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as handle:
            header = handle.read(GLB_HEADER_BYTES)
    except OSError as exc:
        raise ExportError("Cannot read the GLB file:\n{}\n\n{}".format(path, exc.strerror or exc))
    if size < MIN_GLB_BYTES or len(header) < GLB_HEADER_BYTES:
        raise ExportError("'{}' is not a valid GLB file: the file is too small.".format(name))
    if size > MAX_GLB_BYTES:
        raise ExportError("'{}' is {}; the Asset Library accepts 3D files up to 1 GB.".format(name, _megabytes(size)))
    magic, version, length, json_length, json_type = struct.unpack("<5I", header)
    if magic != GLB_MAGIC:
        raise ExportError("'{}' is not a GLB file (the glTF binary header is missing).".format(name))
    if version != GLB_VERSION:
        raise ExportError("'{}' uses glTF version {}; only glTF 2.0 is supported.".format(name, version))
    if length != size:
        raise ExportError("'{}' is incomplete or corrupt: its header announces {:,} bytes but the file has {:,} bytes."
                          .format(name, length, size))
    if json_type != GLB_CHUNK_JSON or json_length == 0 or GLB_HEADER_BYTES + json_length > length:
        raise ExportError("'{}' is corrupt: the glTF JSON chunk is missing.".format(name))
    return size


def _megabytes(size: int) -> str:
    return "{:.1f} MB".format(size / (1024.0 * 1024.0))


def _positive_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _remaining_seconds(session: dict) -> float:
    try:
        return float(session.get("expires_at") or 0) - time.time()
    except (TypeError, ValueError):
        return 0.0


def _wait(seconds: float, check_cancel: Callable[[], None]) -> None:
    deadline = time.monotonic() + seconds
    while True:
        check_cancel()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(CANCEL_POLL_SECONDS, remaining))


# ------------------------------------------------------------------ client
class SynodeClient:
    """Synode session of the add-in for one configuration (Synode address + client id). Thread safe."""

    def __init__(self, config, store: Optional[TokenStore] = None):
        self.config = config
        self.web_url = config.synode_web_url.rstrip("/")
        self._store = store if store is not None else TokenStore()
        self._lock = threading.RLock()
        self._session = None
        self._loaded = False
        # Set when the session could only be kept in memory (it is then lost when Fusion closes).
        self.storage_warning = None

    # ------------------------------------------------------------ session
    @property
    def session(self) -> Optional[dict]:
        """The saved session, if it was created for the configured Synode address and client."""
        with self._lock:
            if not self._loaded:
                self._loaded = True
                stored = self._store.load()
                if stored is not None and stored.get("web_url") == self.web_url and \
                        stored.get("client_id") == self.config.synode_client_id:
                    self._session = stored
            return self._session

    @property
    def is_logged_in(self) -> bool:
        session = self.session
        if session is None:
            return False
        return bool(session.get("refresh_token")) or _remaining_seconds(session) > MIN_VALID_SECONDS

    @property
    def user_label(self) -> str:
        user = (self.session or {}).get("user") or {}
        name = str(user.get("name") or "").strip()
        email = str(user.get("email") or "").strip()
        if name and email and name != email:
            return "{} ({})".format(name, email)
        return name or email or "Synode user"

    @property
    def workspace_label(self) -> str:
        session = self.session or {}
        names = [str(session.get(key) or "").strip() for key in ("organization_name", "workspace_name")]
        names = [value for value in names if value]
        return " / ".join(names) if names else str(session.get("workspace_id") or "")

    def logout(self) -> None:
        """Forgets the session on this computer (the next upload asks to log in again)."""
        with self._lock:
            self._session = None
            self._loaded = True
            try:
                self._store.clear()
            except OSError as exc:
                raise ExportError("The saved Synode session could not be deleted ({}):\n{}".format(exc, self._store.path))

    # -------------------------------------------------------------- login
    def check_server(self) -> dict:
        """Checks that `synode_web_url` is Synode Projects with the plugin API, before the browser is opened."""
        try:
            health = request_json("GET", self.web_url + HEALTH_PATH, timeout=HEALTH_TIMEOUT_SECONDS)
        except HttpError as exc:
            if exc.status == 0:
                raise UploadError("Cannot reach Synode Projects at {}. Check that it is running and 'synode_web_url' "
                                  "in config.json.\n\n{}".format(self.web_url, exc.description))
            health = {}
        if health.get("service") != HEALTH_SERVICE:
            raise UploadError("{} did not answer like Synode Projects with the plugin API (/plugin-api). Check "
                              "'synode_web_url' in config.json.".format(self.web_url))
        return health

    def start_login(self) -> LoginFlow:
        """Prepares a browser login. Call flow.start(), open flow.authorize_url, then poll the flow."""
        try:
            return LoginFlow(self.web_url, self.config.synode_locale, self.config.synode_client_id)
        except OSError as exc:
            raise AuthError("Cannot prepare the Synode login: the add-in could not listen on 127.0.0.1 ({}).".format(exc))

    def complete_login(self, flow: LoginFlow, result: Optional[CallbackResult]) -> dict:
        """Exchanges the authorization code brought back by the browser for a session and saves it."""
        if result is None:
            raise AuthError("The Synode login did not complete. Try again.")
        if result.error:
            if result.error == "access_denied":
                raise AuthError("The Synode login was cancelled in the web browser.")
            raise AuthError("The Synode login failed: {}".format(result.error_description or result.error))
        if not result.code:
            raise AuthError("Synode did not return an authorization code. Try again.")
        try:
            response = exchange_code(flow.web_url, flow.client_id, flow.redirect_uri, result.code, flow.code_verifier,
                                     timeout=REQUEST_TIMEOUT_SECONDS)
        except HttpError as exc:
            if exc.code == "unauthorized_client":
                raise AuthError("This Synode server ({}) does not recognise the plugin client '{}'. The Synode web app "
                                "must be deployed with this client registered.".format(flow.web_url, flow.client_id))
            if exc.code in ("invalid_grant", "invalid_request"):
                raise AuthError("The Synode login could not be completed: {} Try again.".format(exc.description))
            raise self._translate(exc)
        session = self._session_from(response, {"created_at": time.time()})
        self._remember(session)
        return session

    # ------------------------------------------------------------- tokens
    def access_token(self, force_refresh: bool = False) -> str:
        """Returns a valid access token; it is refreshed when it expires within a minute (or when forced)."""
        with self._lock:
            session = self.session
            if session is None:
                raise AuthError("You are not logged in to Synode. Click 'Login to Synode' first.")
            remaining = _remaining_seconds(session)
            if not force_refresh and remaining > REFRESH_MARGIN_SECONDS:
                return session["access_token"]
            still_valid = not force_refresh and remaining > MIN_VALID_SECONDS

            refresh_token = session.get("refresh_token")
            if not refresh_token:
                if still_valid:
                    return session["access_token"]
                self._forget()
                raise AuthError("Your Synode session has expired. Log in to Synode again.")
            try:
                response = refresh_tokens(self.web_url, self.config.synode_client_id, refresh_token,
                                          access_token=session.get("access_token"),
                                          organization_id=session.get("organization_id"),
                                          workspace_id=session.get("workspace_id"),
                                          timeout=REQUEST_TIMEOUT_SECONDS)
            except HttpError as exc:
                if exc.status in (400, 401, 403):
                    self._forget()
                    raise AuthError("Your Synode session has expired or was revoked. Log in to Synode again.")
                if still_valid:
                    return session["access_token"]  # temporary failure: the current token still works
                raise self._translate(exc)
            refreshed = self._session_from(response, session)
            self._remember(refreshed)
            return refreshed["access_token"]

    def me(self) -> dict:
        """Checks the session with Synode; returns `{user, organization_id, workspace_id}`."""
        try:
            return self._request("GET", ME_PATH)
        except HttpError as exc:
            raise self._translate(exc)

    # ------------------------------------------------------------- upload
    def upload_glb(self, path: str, name: Optional[str] = None,
                   on_progress: Optional[Callable[[int, int, str], None]] = None,
                   should_cancel: Optional[Callable[[], bool]] = None) -> dict:
        """Uploads a GLB file to the Asset Library of the session's workspace.

        `on_progress(sent_bytes, total_bytes, message)` reports the progress; `should_cancel()` is checked
        before each chunk and between retries (ExportCancelled). Returns
        `{asset_id, name, size, asset_library_url, viewer_url}`.
        """
        size = check_glb_file(path)
        file_name = os.path.basename(path)
        asset_name = clean_asset_name(name) or clean_asset_name(os.path.splitext(file_name)[0]) or "Model"

        def check_cancel():
            if should_cancel is not None and should_cancel():
                raise ExportCancelled("Upload cancelled.")

        def report(sent, message):
            if on_progress is not None:
                on_progress(sent, size, message)

        check_cancel()
        report(0, "Starting the upload...")
        try:
            started = self._request("POST", UPLOADS_PATH, body={
                "name": asset_name,
                "fileName": file_name,
                "size": size,
                "client": self.config.synode_client_id,
            })
        except HttpError as exc:
            raise self._translate(exc)

        upload_token = started.get("uploadToken")
        chunk_size = started.get("chunkSize")
        total_chunks = started.get("totalChunks")
        if not isinstance(upload_token, str) or not upload_token or not _positive_int(chunk_size) or \
                chunk_size > MAX_CHUNK_BYTES or not _positive_int(total_chunks) or \
                total_chunks != max(1, (size + chunk_size - 1) // chunk_size):
            raise UploadError("Synode answered the upload request in an unexpected way. Check 'synode_web_url' in "
                              "config.json and that the add-in is up to date.")

        try:
            handle = open(path, "rb")
        except OSError as exc:
            raise ExportError("Cannot read the GLB file:\n{}\n\n{}".format(path, exc.strerror or exc))
        with handle:
            for index in range(total_chunks):
                check_cancel()
                data = handle.read(chunk_size)
                if len(data) != min(chunk_size, size - index * chunk_size):
                    raise ExportError("'{}' changed while it was being uploaded. Try again.".format(file_name))
                result = self._upload_chunk(index, data, upload_token, check_cancel)
                sent = index * chunk_size + len(data)
                report(sent, "{} of {} uploaded".format(_megabytes(sent), _megabytes(size)))
                if result.get("done") is True:
                    return self._upload_result(result, asset_name, size)
                upload_token = result.get("uploadToken")
                if not isinstance(upload_token, str) or not upload_token:
                    raise UploadError("Synode did not continue the upload (no upload token was returned). Try again.")
        raise UploadError("Synode did not confirm the upload. Check the Asset Library, then try again.")

    def page_url(self, path: str) -> str:
        """Address of a Synode Projects page. Only app paths are accepted: no URL of a response is opened as is."""
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or "\\" in path:
            path = ASSET_LIBRARY_PATH
        return "{}/{}{}".format(self.web_url, self.config.synode_locale, urllib.parse.quote(path, safe="/-_.~"))

    # ----------------------------------------------------------- internals
    def _upload_chunk(self, index: int, data: bytes, upload_token: str, check_cancel: Callable[[], None]) -> dict:
        attempt = 0
        while True:
            try:
                return self._request("PUT", CHUNK_PATH.format(index), data=data,
                                     headers={UPLOAD_TOKEN_HEADER: upload_token},
                                     timeout=self.config.upload_timeout_seconds)
            except HttpError as exc:
                if not exc.retryable or attempt >= len(RETRY_DELAYS_SECONDS):
                    raise self._translate(exc)
                _wait(RETRY_DELAYS_SECONDS[attempt], check_cancel)
                attempt += 1

    def _upload_result(self, result: dict, asset_name: str, size: int) -> dict:
        asset = result.get("asset") if isinstance(result.get("asset"), dict) else {}
        viewer_path = result.get("viewerPath")
        return {
            "asset_id": str(asset.get("_id") or ""),
            "name": str(asset.get("name") or asset_name),
            "size": size,
            "asset_library_url": self.page_url(result.get("assetLibraryPath") or ASSET_LIBRARY_PATH),
            "viewer_url": self.page_url(viewer_path) if isinstance(viewer_path, str) and viewer_path else "",
        }

    def _request(self, method: str, path: str, body=None, data: Optional[bytes] = None,
                 headers: Optional[dict] = None, timeout: float = REQUEST_TIMEOUT_SECONDS) -> dict:
        """Authorized plugin API request (raises HttpError). A 401 is retried once with a refreshed token."""
        url = self.web_url + path
        for attempt in (0, 1):
            request_headers = dict(headers or {})
            request_headers["Authorization"] = "Bearer " + self.access_token(force_refresh=attempt == 1)
            try:
                return request_json(method, url, body=body, data=data, headers=request_headers, timeout=timeout)
            except HttpError as exc:
                if exc.status != 401 or attempt == 1:
                    raise
        raise AssertionError("unreachable")

    def _translate(self, exc: HttpError) -> ExportError:
        """User-facing error for a failed plugin API request."""
        if exc.status == 401 or exc.code in ("invalid_token", "workspace_required"):
            self._forget()
            return AuthError("Your Synode session is no longer valid. Log in to Synode again.\n\n({})"
                             .format(exc.description))
        if exc.status == 0:
            return UploadError("Cannot reach Synode Projects at {}.\n\n{}".format(self.web_url, exc.description))
        if exc.code in ("invalid_response", "unexpected_redirect", "not_found") or exc.status in (404, 405):
            return UploadError("{}\n\nCheck 'synode_web_url' in config.json ({}): it must be the address of Synode "
                               "Projects with the plugin API (/plugin-api).".format(exc.description, self.web_url))
        if exc.code == "rate_limited":
            return UploadError("Synode received too many requests. Wait a minute, then try again.")
        return UploadError(exc.description)

    def _session_from(self, response: dict, base: dict) -> dict:
        """Session from a token response; values missing from the response are kept from `base`."""
        access_token = response.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            raise UploadError("Synode did not return an access token.")
        session = dict(base)
        session.update({
            "web_url": self.web_url,
            "client_id": self.config.synode_client_id,
            "access_token": access_token,
            "expires_at": expiry_from_response(response.get("expires_in")),
            "updated_at": time.time(),
        })
        refresh_token = response.get("refresh_token")
        if isinstance(refresh_token, str) and refresh_token:
            session["refresh_token"] = refresh_token
        for key in _SESSION_KEYS:
            value = response.get(key)
            if isinstance(value, (str, int)) and not isinstance(value, bool) and value != "":
                session[key] = value
        user = response.get("user")
        if isinstance(user, dict):
            session["user"] = {key: str(user.get(key) or "") for key in _USER_KEYS}
        return session

    def _remember(self, session: dict) -> None:
        with self._lock:
            self._session = session
            self._loaded = True
            try:
                self._store.save(session)
                self.storage_warning = None
            except OSError as exc:
                self.storage_warning = ("The Synode session could not be saved on this computer ({}). You will have "
                                        "to log in again after restarting Fusion.".format(exc))

    def _forget(self) -> None:
        """Drops an expired / revoked session. The in-memory session is cleared first, so even if the file
        cannot be deleted the add-in treats the user as logged out (the stale tokens are rejected by Synode)."""
        with self._lock:
            self._session = None
            self._loaded = True
            try:
                self._store.clear()
            except OSError:
                pass  # best effort: the caller is already reporting an AuthError to the user
