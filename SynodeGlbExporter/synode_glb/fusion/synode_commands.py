"""Fusion UI for Synode Projects: "Login to Synode" and "Upload to Asset Library" toolbar buttons.

* Login opens the Synode login page in the web browser (OAuth 2.0 Authorization Code + PKCE, see
  core/oauth.py) and waits until the browser comes back to the add-in (loopback redirect on 127.0.0.1).
  The session is saved securely (core/token_store.py), so the user stays logged in between uploads and
  Fusion restarts. When logged in, the button becomes "Logout from Synode".
* Upload sends the last exported GLB (or a new export of the active design, or any GLB file) to the
  Asset Library of the Synode workspace chosen at login. The upload runs in a worker thread while this
  (main) thread keeps Fusion responsive and shows the progress. The worker never calls the Fusion API.
"""

import html
import os
import re
import shutil
import tempfile
import threading
import time
import traceback
import webbrowser
from typing import List, Optional, Tuple

import adsk.core

from ..core.errors import AuthError, ConfigError, ExportCancelled, ExportError
from ..core.synode_client import SynodeClient, check_glb_file, clean_asset_name
from . import export_command

LOGIN_CMD_ID = "SynodeGlbExporter_SynodeLogin"
LOGIN_NAME = "Login to Synode"
LOGOUT_NAME = "Logout from Synode"
LOGIN_TOOLTIP = "Log in to your Synode account in the web browser"
LOGIN_TITLE = "Synode"
UPLOAD_CMD_ID = "SynodeGlbExporter_UploadAssetLibrary"
UPLOAD_NAME = "Upload to Asset Library"
UPLOAD_TOOLTIP = "Upload a GLB model to the Synode Asset Library"
UPLOAD_TITLE = "Upload to Asset Library"

_ADDIN_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LOGIN_RESOURCE_DIR = os.path.join(_ADDIN_DIR, "resources", "synode_login")
UPLOAD_RESOURCE_DIR = os.path.join(_ADDIN_DIR, "resources", "upload_asset")

SOURCE_LAST = "last"
SOURCE_EXPORT = "export"
SOURCE_BROWSE = "browse"
SOURCE_EXPORT_LABEL = "Export the active design now"
SOURCE_BROWSE_LABEL = "Choose a GLB file..."

# Main-thread polling period while waiting for the browser or the upload worker (keeps Fusion responsive).
_POLL_INTERVAL_SECONDS = 0.1
_UPLOAD_PROGRESS_MAXIMUM = 100  # the upload progress dialog shows a percentage
_MAX_FILE_NAME_LENGTH = 100
_FALLBACK_FILE_NAME = "fusion-export"

_UNSAFE_FILE_CHARACTERS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RESERVED_FILE_NAMES = {"CON", "PRN", "AUX", "NUL"} | {"COM{}".format(i) for i in range(1, 10)} | \
    {"LPT{}".format(i) for i in range(1, 10)}
_VERSION_SUFFIX = re.compile(r"\s+v\d+$")

# Fusion only keeps weak references to event handlers: they must stay alive here.
_app_handlers = []
_command_handlers = []
_client = None

_log = export_command.log


# ---------------------------------------------------------------- lifecycle
def start():
    ui = adsk.core.Application.get().userInterface
    panel = export_command.require_toolbar_panel(ui)
    commands = (
        (LOGIN_CMD_ID, LOGIN_NAME, LOGIN_TOOLTIP, LOGIN_RESOURCE_DIR, _LoginCreatedHandler()),
        (UPLOAD_CMD_ID, UPLOAD_NAME, UPLOAD_TOOLTIP, UPLOAD_RESOURCE_DIR, _UploadCreatedHandler()),
    )
    for cmd_id, name, tooltip, resource_dir, handler in commands:
        if not os.path.isdir(resource_dir):
            resource_dir = export_command.RESOURCE_DIR  # missing icons: reuse the export icons
        export_command.register_command(ui, panel, cmd_id, name, tooltip, resource_dir, handler, _app_handlers)
    _update_login_button()


def stop():
    global _client
    try:
        ui = adsk.core.Application.get().userInterface
        panel = export_command.toolbar_panel(ui)
        for cmd_id in (UPLOAD_CMD_ID, LOGIN_CMD_ID):
            export_command.unregister_command(ui, panel, cmd_id)
    finally:
        _app_handlers.clear()
        _command_handlers.clear()
        _client = None


# ----------------------------------------------------------------- helpers
def _load_config():
    """Returns (config, error message or None); config.json is read again for every command."""
    return export_command.load_config_safely()


def _client_for(config) -> SynodeClient:
    """Shared client (keeps the session in memory), recreated when config.json changed."""
    global _client
    if _client is None or _client.config != config:
        _client = SynodeClient(config)
    return _client


def _login_button_state(client: Optional[SynodeClient]) -> Tuple[str, str]:
    """(button name, tooltip) for the current login state."""
    if client is None or not client.is_logged_in:
        return LOGIN_NAME, LOGIN_TOOLTIP
    tooltip = "Logged in to Synode as {}".format(client.user_label)
    if client.workspace_label:
        tooltip += " (workspace {})".format(client.workspace_label)
    return LOGOUT_NAME, tooltip + ". Click to log out."


def _update_login_button() -> None:
    """Shows the login state on the Login button: "Login to Synode" or "Logout from Synode" + tooltip."""
    try:
        ui = adsk.core.Application.get().userInterface
        command_definition = ui.commandDefinitions.itemById(LOGIN_CMD_ID)
        if command_definition is None:
            return
        config, config_error = _load_config()
        name, tooltip = _login_button_state(_client_for(config) if config_error is None else None)
        try:
            command_definition.controlDefinition.name = name
        except Exception:
            command_definition.name = name
        command_definition.tooltip = tooltip
    except Exception:
        _log("Could not update the Synode login button:\n" + traceback.format_exc())


def _open_in_browser(ui, url: str, purpose: str) -> None:
    try:
        if webbrowser.open(url, new=2):
            return
    except Exception:
        _log("Could not open the web browser:\n" + traceback.format_exc())
    ui.messageBox("Open this address in your web browser {}:\n\n{}".format(purpose, url), LOGIN_TITLE)


def _wait_for_browser_login(progress, flow, timeout: float):
    """Polls the loopback receiver until the browser comes back; keeps Fusion responsive meanwhile."""
    maximum = max(int(timeout), 1)
    started = time.monotonic()
    while True:
        elapsed = time.monotonic() - started
        if elapsed >= timeout:
            raise AuthError("The Synode login timed out after {:.0f} seconds. Click 'Login to Synode' to try "
                            "again.".format(timeout))
        progress.progressValue = min(int(elapsed), maximum)
        progress.message = ("Log in to Synode in your web browser and allow Autodesk Fusion to access your "
                            "account.\nWaiting for the browser... ({} s left)".format(int(timeout - elapsed)))
        adsk.doEvents()
        if progress.wasCancelled:
            raise ExportCancelled("Login cancelled.")
        result = flow.poll(_POLL_INTERVAL_SECONDS)
        if result is not None:
            return result


def _login(ui, client: SynodeClient) -> None:
    """Browser login. Returns once the session is saved; raises AuthError, ExportCancelled or ExportError."""
    client.check_server()  # clear error message if Synode Projects is not reachable, before opening the browser
    timeout = client.config.auth_timeout_seconds
    flow = client.start_login()
    try:
        flow.start()
        _log("Opening the Synode login page ({}).".format(client.web_url))
        _open_in_browser(ui, flow.authorize_url, "to log in to Synode")

        progress = ui.createProgressDialog()
        progress.isCancelButtonShown = True
        progress.show(LOGIN_TITLE, "Waiting for the Synode login in your web browser...", 0, max(int(timeout), 1), 0)
        try:
            result = _wait_for_browser_login(progress, flow, timeout)
            progress.message = "Completing the Synode login..."
            adsk.doEvents()
            client.complete_login(flow, result)
            _log("Logged in to Synode as {} (workspace {}).".format(client.user_label, client.workspace_label or "-"))
        finally:
            progress.hide()
    finally:
        flow.close()  # always stop the loopback receiver


def _ask_yes(ui, message: str, buttons, icon, accepted) -> bool:
    return ui.messageBox(message, UPLOAD_TITLE, buttons, icon) == accepted


def _ensure_login_then(ui, client: SynodeClient, action):
    """Runs action() with a valid session: logs in first if needed, and once more if the session was revoked."""
    logged_in_now = False
    if not client.is_logged_in:
        if not _ask_yes(ui, "Log in to Synode to upload to the Asset Library.\n\nYour web browser will open the "
                            "Synode login page.", adsk.core.MessageBoxButtonTypes.OKCancelButtonType,
                        adsk.core.MessageBoxIconTypes.InformationIconType, adsk.core.DialogResults.DialogOK):
            raise ExportCancelled("Upload cancelled.")
        _login(ui, client)
        logged_in_now = True
    try:
        return action()
    except AuthError as exc:
        if logged_in_now:
            raise
        _update_login_button()
        if not _ask_yes(ui, "{}\n\nLog in again and retry the upload?".format(exc),
                        adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                        adsk.core.MessageBoxIconTypes.WarningIconType, adsk.core.DialogResults.DialogYes):
            raise ExportCancelled("Upload cancelled.")
        _login(ui, client)
        return action()


def _run_upload(ui, client: SynodeClient, path: str, name: str) -> dict:
    """Uploads in a worker thread (no Fusion API calls there) while this thread updates the progress dialog."""
    lock = threading.Lock()
    status = {"sent": 0, "total": 1, "message": "Starting the upload..."}
    outcome = {}
    cancel = threading.Event()

    def on_progress(sent, total, message):
        with lock:
            status.update(sent=sent, total=max(total, 1), message=message)

    def work():
        try:
            outcome["result"] = client.upload_glb(path, name, on_progress, cancel.is_set)
        except BaseException as exc:  # re-raised in the main thread
            outcome["error"] = exc

    progress = ui.createProgressDialog()
    progress.isCancelButtonShown = True
    progress.show(UPLOAD_TITLE, "Starting the upload...", 0, _UPLOAD_PROGRESS_MAXIMUM, 0)
    worker = threading.Thread(target=work, name="SynodeAssetUpload", daemon=True)
    try:
        worker.start()
        while worker.is_alive():
            with lock:
                sent, total, message = status["sent"], status["total"], status["message"]
            if not cancel.is_set():
                progress.progressValue = min(_UPLOAD_PROGRESS_MAXIMUM, int(_UPLOAD_PROGRESS_MAXIMUM * sent / total))
                progress.message = "Uploading to the Synode Asset Library...\n" + message
            adsk.doEvents()
            if progress.wasCancelled and not cancel.is_set():
                cancel.set()  # the worker stops before the next chunk
                progress.message = "Cancelling the upload..."
            worker.join(_POLL_INTERVAL_SECONDS)
    finally:
        progress.hide()

    if "error" in outcome:
        raise outcome["error"]
    return outcome["result"]


def _export_active_design(ui, config, quality: str, convert_axis: bool, path: str) -> str:
    """Same export as 'Export to GLB', written to `path` (temporary file) for the upload."""
    design = export_command.active_design()
    if design is None:
        raise ExportError(export_command.NO_DESIGN_ERROR)
    progress = export_command.show_export_progress(ui)
    try:
        gltf_scene, stats, extractor = export_command.build_gltf_scene(
            design, quality, convert_axis, config.unit_scale, export_command.tessellation_progress(progress))
        size = export_command.write_scene(progress, gltf_scene, path)
    finally:
        progress.hide()
    _log("Exported the active design for upload. Nodes: {}  Meshes: {}  Triangles: {}  Size: {:,} bytes".format(
        stats["nodes"], stats["meshes"], stats["triangles"], size))
    for warning in extractor.report.warnings():
        _log("Export warning: " + warning)
    return path


def _ask_glb_file(ui) -> Optional[str]:
    dialog = ui.createFileDialog()
    dialog.title = "Choose a GLB file to upload"
    dialog.filter = "GLB files (*.glb)"
    dialog.isMultiSelectEnabled = False
    if dialog.showOpen() != adsk.core.DialogResults.DialogOK:
        return None
    return dialog.filename


def _show_upload_success(ui, client: SynodeClient, result: dict) -> None:
    _log("Uploaded '{}' to the Synode Asset Library (asset {}).".format(result["name"], result["asset_id"]))
    lines = ["'{}' was uploaded to the Synode Asset Library.".format(result["name"]), ""]
    if client.workspace_label:
        lines.append("Workspace: {}".format(client.workspace_label))
    lines.append("Size: {:,} bytes".format(result["size"]))
    if client.storage_warning:
        lines += ["", client.storage_warning]
    lines += ["", "The preview thumbnail is generated from the model when the Asset Library is opened in a browser.",
              "", "Open the Asset Library in your web browser?"]
    answer = ui.messageBox("\n".join(lines), UPLOAD_TITLE, adsk.core.MessageBoxButtonTypes.YesNoButtonType,
                           adsk.core.MessageBoxIconTypes.InformationIconType)
    if answer == adsk.core.DialogResults.DialogYes:
        _open_in_browser(ui, result["asset_library_url"], "to see the Asset Library")


def _show_error(ui, title: str, exc: BaseException) -> None:
    """Logs and shows an error; the icon depends on the error type (cancel < auth < expected < unexpected)."""
    buttons = adsk.core.MessageBoxButtonTypes.OKButtonType
    icons = adsk.core.MessageBoxIconTypes
    if isinstance(exc, ExportCancelled):
        _log(str(exc))
        ui.messageBox(str(exc), title)
    elif isinstance(exc, AuthError):
        _log("Synode login: {}".format(exc))
        ui.messageBox(str(exc), title, buttons, icons.WarningIconType)
    elif isinstance(exc, ExportError):
        _log("{} failed: {}".format(title, exc))
        ui.messageBox(str(exc), title, buttons, icons.CriticalIconType)
    else:
        _log("Unexpected error ({}):\n{}".format(title, "".join(
            traceback.format_exception(type(exc), exc, exc.__traceback__))))
        ui.messageBox("{}\n\n{}".format(exc or type(exc).__name__, export_command.DETAILS_IN_TEXT_COMMANDS),
                      title, buttons, icons.CriticalIconType)


def _safe_file_name(name: str) -> str:
    """Windows-safe file name (no reserved characters or device names, bounded length)."""
    text = _UNSAFE_FILE_CHARACTERS.sub("_", name or "").strip().strip(".")[:_MAX_FILE_NAME_LENGTH].strip()
    if text.upper() in _RESERVED_FILE_NAMES:
        text = "_" + text
    return text or _FALLBACK_FILE_NAME


def _strip_version(document_name: str) -> str:
    """'Bracket v3' -> 'Bracket' (Fusion appends the version to document names)."""
    return _VERSION_SUFFIX.sub("", document_name or "").strip()


def _text_box(lines) -> str:
    return "<br>".join(html.escape(line) for line in lines)


# ----------------------------------------------------------- login command
class _LoginCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        ui = adsk.core.Application.get().userInterface
        try:
            # No command inputs: Fusion fires execute immediately (no dialog).
            command = adsk.core.CommandCreatedEventArgs.cast(args).command
            on_execute = _LoginExecuteHandler()
            command.execute.add(on_execute)
            on_destroy = _DestroyHandler()
            command.destroy.add(on_destroy)
            _command_handlers.extend([on_execute, on_destroy])
        except Exception:
            _log("Login command creation failed:\n" + traceback.format_exc())
            ui.messageBox("Failed to open the Synode login command:\n{}".format(traceback.format_exc()))


class _LoginExecuteHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        ui = adsk.core.Application.get().userInterface
        try:
            config, config_error = _load_config()
            if config_error:
                raise ConfigError(config_error)
            client = _client_for(config)
            if client.is_logged_in:
                self._offer_logout(ui, client)
            else:
                _login(ui, client)
                self._show_logged_in(ui, client)
        except Exception as exc:
            _show_error(ui, LOGIN_TITLE, exc)
        finally:
            _update_login_button()

    @staticmethod
    def _offer_logout(ui, client: SynodeClient) -> None:
        answer = ui.messageBox("You are logged in to Synode as {}.\nWorkspace: {}\nSynode: {}\n\nLog out?".format(
            client.user_label, client.workspace_label or "-", client.web_url), LOGIN_TITLE,
            adsk.core.MessageBoxButtonTypes.YesNoButtonType, adsk.core.MessageBoxIconTypes.QuestionIconType)
        if answer == adsk.core.DialogResults.DialogYes:
            client.logout()
            _log("Logged out from Synode.")
            ui.messageBox("You are logged out from Synode.", LOGIN_TITLE)

    @staticmethod
    def _show_logged_in(ui, client: SynodeClient) -> None:
        message = "Logged in to Synode as {}.".format(client.user_label)
        if client.workspace_label:
            message += "\nWorkspace: {}".format(client.workspace_label)
        message += "\n\nYou can now use 'Upload to Asset Library'."
        if client.storage_warning:
            message += "\n\n" + client.storage_warning
        ui.messageBox(message, LOGIN_TITLE, adsk.core.MessageBoxButtonTypes.OKButtonType,
                      adsk.core.MessageBoxIconTypes.InformationIconType)


# ---------------------------------------------------------- upload command
class _UploadDialog:
    """State of one 'Upload to Asset Library' dialog."""

    def __init__(self, inputs, config, config_error):
        self.inputs = inputs
        self.config = config
        self.config_error = config_error
        self.last_path = export_command.last_export_path()
        self.document_name = export_command.document_name() if export_command.active_design() is not None else None
        self.sources = {}  # dropdown label -> SOURCE_*
        self.auto_name = ""

    def source_choices(self) -> Tuple[List[Tuple[str, str]], str]:
        """([(dropdown label, SOURCE_*)], default SOURCE_*): last export first, then export now, then browse."""
        choices = []
        if self.last_path:
            choices.append(("Last export: {}".format(os.path.basename(self.last_path)), SOURCE_LAST))
        choices.append((SOURCE_EXPORT_LABEL, SOURCE_EXPORT))
        choices.append((SOURCE_BROWSE_LABEL, SOURCE_BROWSE))
        if self.last_path:
            default_source = SOURCE_LAST
        elif self.document_name is not None:
            default_source = SOURCE_EXPORT
        else:
            default_source = SOURCE_BROWSE
        return choices, default_source

    def selected_source(self) -> str:
        item = self.inputs.itemById("source").selectedItem
        return self.sources.get(item.name, SOURCE_BROWSE) if item is not None else SOURCE_BROWSE

    def default_name(self, source: str) -> str:
        if source == SOURCE_LAST and self.last_path:
            return clean_asset_name(os.path.splitext(os.path.basename(self.last_path))[0])
        if source == SOURCE_EXPORT:
            return clean_asset_name(_strip_version(self.document_name or ""))
        return ""

    def apply_source(self) -> None:
        """Shows the export options only for 'Export now'; updates the asset name unless the user typed one."""
        source = self.selected_source()
        for input_id in ("quality", "up_axis"):
            command_input = self.inputs.itemById(input_id)
            if command_input is not None:
                command_input.isVisible = source == SOURCE_EXPORT
        name_input = self.inputs.itemById("asset_name")
        if name_input is not None and name_input.value.strip() == self.auto_name:
            self.auto_name = self.default_name(source)
            name_input.value = self.auto_name


def _account_lines(client: Optional[SynodeClient], config) -> List[str]:
    if client is not None and client.is_logged_in:
        return [client.user_label, "Workspace: {}".format(client.workspace_label or "-"),
                "Synode: {}".format(client.web_url)]
    return ["Not logged in: your web browser will open the Synode login page when you click Upload.",
            "Synode: {}".format(config.synode_web_url)]


class _UploadCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        ui = adsk.core.Application.get().userInterface
        try:
            command = adsk.core.CommandCreatedEventArgs.cast(args).command
            command.okButtonText = "Upload"
            inputs = command.commandInputs
            config, config_error = _load_config()
            state = _UploadDialog(inputs, config, config_error)

            client = _client_for(config) if config_error is None else None
            inputs.addTextBoxCommandInput("account", "Synode account", _text_box(_account_lines(client, config)),
                                          3, True)

            source = inputs.addDropDownCommandInput("source", "GLB to upload",
                                                    adsk.core.DropDownStyles.TextListDropDownStyle)
            choices, default_source = state.source_choices()
            for label, key in choices:
                source.listItems.add(label, key == default_source)
                state.sources[label] = key

            state.auto_name = state.default_name(default_source)
            inputs.addStringValueInput("asset_name", "Asset name", state.auto_name)
            export_command.add_export_option_inputs(inputs, config)

            if config_error:
                inputs.addTextBoxCommandInput("config_error", "Config error", _text_box([config_error]), 3, True)
            state.apply_source()

            on_execute = _UploadExecuteHandler(state)
            command.execute.add(on_execute)
            on_changed = _UploadInputChangedHandler(state)
            command.inputChanged.add(on_changed)
            on_validate = _UploadValidateHandler(state)
            command.validateInputs.add(on_validate)
            on_destroy = _DestroyHandler()
            command.destroy.add(on_destroy)
            _command_handlers.extend([on_execute, on_changed, on_validate, on_destroy])
        except Exception:
            _log("Upload command creation failed:\n" + traceback.format_exc())
            ui.messageBox("Failed to open the Upload to Asset Library command:\n{}".format(traceback.format_exc()))


class _UploadInputChangedHandler(adsk.core.InputChangedEventHandler):
    def __init__(self, state):
        super().__init__()
        self._state = state

    def notify(self, args):
        try:
            if adsk.core.InputChangedEventArgs.cast(args).input.id == "source":
                self._state.apply_source()
        except Exception:
            _log("Upload dialog update failed:\n" + traceback.format_exc())


class _UploadValidateHandler(adsk.core.ValidateInputsEventHandler):
    def __init__(self, state):
        super().__init__()
        self._state = state

    def notify(self, args):
        event_args = adsk.core.ValidateInputsEventArgs.cast(args)
        try:
            valid = self._state.config_error is None
            if valid and self._state.selected_source() == SOURCE_EXPORT:
                valid = export_command.active_design() is not None
            event_args.areInputsValid = valid
        except Exception:
            event_args.areInputsValid = False


class _UploadExecuteHandler(adsk.core.CommandEventHandler):
    def __init__(self, state):
        super().__init__()
        self._state = state

    def notify(self, args):
        ui = adsk.core.Application.get().userInterface
        state = self._state
        temp_dir = None
        try:
            if state.config_error:
                raise ConfigError(state.config_error)
            source = state.selected_source()
            asset_name = clean_asset_name(state.inputs.itemById("asset_name").value)
            client = _client_for(state.config)

            if source == SOURCE_LAST:
                path = state.last_path
                if not path or not os.path.isfile(path):
                    raise ExportError("The last exported GLB file no longer exists:\n{}".format(path or ""))
            elif source == SOURCE_BROWSE:
                path = _ask_glb_file(ui)
                if not path:
                    return  # user cancelled the file dialog
            else:
                quality, convert_axis = export_command.selected_export_options(state.inputs)
                file_name = _safe_file_name(asset_name or _strip_version(state.document_name or "")) + ".glb"
                temp_dir = tempfile.mkdtemp(prefix="synode-upload-")
                path = _export_active_design(ui, state.config, quality, convert_axis, os.path.join(temp_dir, file_name))

            check_glb_file(path)  # before asking to log in
            result = _ensure_login_then(ui, client, lambda: _run_upload(ui, client, path, asset_name))
            _show_upload_success(ui, client, result)
        except Exception as exc:
            _show_error(ui, UPLOAD_TITLE, exc)
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)
            _update_login_button()


class _DestroyHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        _command_handlers.clear()
