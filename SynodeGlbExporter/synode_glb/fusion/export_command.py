"""Fusion UI integration: toolbar button, command dialog and export workflow.

Equivalent of SwAddin.cs (command group / toolbar button) and
Commands/ExportGlbCommand.cs (save dialog, export, success / error messages).

The public helpers of this module (toolbar registration, export options, progress dialog, design
access, logging) are shared with fusion/synode_commands.py.
"""

import os
import tempfile
import traceback
import uuid
from typing import List, Optional, Tuple

import adsk.core
import adsk.fusion

from ..core import config as config_module
from ..core.coordinate_converter import ConversionOptions, convert_fusion_scene_to_gltf
from ..core.errors import ConfigError, ExportCancelled, ExportError
from ..core.gltf_writer import write_glb
from ..core.output_path import normalize_output_path
from ..core.scene import scene_statistics
from ..core.uploader import upload_glb
from .geometry_extractor import FusionGeometryExtractor

CMD_ID = "SynodeGlbExporter_ExportGlb"
CMD_NAME = "Export to GLB"
CMD_TOOLTIP = "Export active Fusion design to GLB"
CMD_DESCRIPTION = "Export the active Fusion design (components, bodies, transforms and appearances) to a GLB file."
EXPORT_TITLE = CMD_NAME
WORKSPACE_ID = "FusionSolidEnvironment"
PANEL_ID = "SolidScriptsAddinsPanel"
LOG_PREFIX = "[Synode GLB] "

DEST_FILE = "Save to file"
DEST_UPLOAD = "Upload to server"
QUALITY_LABELS = [("low", "Low"), ("normal", "Normal"), ("high", "High"), ("very_high", "Very high")]
AXIS_Y = "Y-up (no conversion)"
AXIS_Z = "Z-up -> rotate to glTF Y-up"

NO_DESIGN_TEXT = "No active Fusion design. Open a design in the DESIGN workspace."
NO_DESIGN_ERROR = "No active Fusion design. Open a design in the DESIGN workspace and try again."
DETAILS_IN_TEXT_COMMANDS = "Details were written to the TEXT COMMANDS window."
# Default Fusion cm -> metres factor (see ExportConfig.unit_scale).
DEFAULT_UNIT_SCALE = config_module.ExportConfig.unit_scale

_ADDIN_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RESOURCE_DIR = os.path.join(_ADDIN_DIR, "resources", "export_glb")
CONFIG_PATH = os.path.join(_ADDIN_DIR, "config.json")

# Fusion only keeps weak references to event handlers: they must stay alive here.
_app_handlers = []
_command_handlers = []


# ---------------------------------------------------------------- lifecycle
def start():
    ui = adsk.core.Application.get().userInterface
    panel = require_toolbar_panel(ui)
    register_command(ui, panel, CMD_ID, CMD_NAME, CMD_TOOLTIP, RESOURCE_DIR, _CommandCreatedHandler(),
                     _app_handlers, description=CMD_DESCRIPTION)


def stop():
    try:
        ui = adsk.core.Application.get().userInterface
        unregister_command(ui, toolbar_panel(ui), CMD_ID)
    finally:
        _app_handlers.clear()
        _command_handlers.clear()


# ------------------------------------------------- toolbar (shared with synode_commands)
def toolbar_panel(ui):
    """The ADD-INS panel of the DESIGN workspace, or None if Fusion does not provide it."""
    workspace = ui.workspaces.itemById(WORKSPACE_ID)
    if workspace is None:
        return None
    return workspace.toolbarPanels.itemById(PANEL_ID)


def require_toolbar_panel(ui):
    panel = toolbar_panel(ui)
    if panel is None:
        raise RuntimeError("Fusion toolbar panel '{}' was not found in workspace '{}'.".format(PANEL_ID, WORKSPACE_ID))
    return panel


def register_command(ui, panel, cmd_id: str, name: str, tooltip: str, resource_dir: str, created_handler,
                     handler_refs: list, description: Optional[str] = None):
    """(Re)creates a button command definition and its promoted control in `panel`.

    Stale definitions / controls of a previous run of the add-in are removed first. The created handler is
    appended to `handler_refs` so that Fusion's weak reference stays valid.
    """
    stale = ui.commandDefinitions.itemById(cmd_id)
    if stale:
        stale.deleteMe()
    command_definition = ui.commandDefinitions.addButtonDefinition(cmd_id, name, tooltip, resource_dir)
    if description:
        command_definition.tooltipDescription = description
    command_definition.commandCreated.add(created_handler)
    handler_refs.append(created_handler)

    existing = panel.controls.itemById(cmd_id)
    if existing:
        existing.deleteMe()
    control = panel.controls.addCommand(command_definition)
    control.isPromoted = True
    return command_definition


def unregister_command(ui, panel, cmd_id: str) -> None:
    """Removes the toolbar control (if `panel` is known) and the command definition."""
    if panel is not None:
        control = panel.controls.itemById(cmd_id)
        if control:
            control.deleteMe()
    command_definition = ui.commandDefinitions.itemById(cmd_id)
    if command_definition:
        command_definition.deleteMe()


# ----------------------------------------------------------------- helpers
def log(message: str) -> None:
    """Writes to Fusion's TEXT COMMANDS window. Never raises (logging must not break a command)."""
    try:
        adsk.core.Application.get().log(LOG_PREFIX + message)
    except Exception:
        pass


def active_design():
    app = adsk.core.Application.get()
    product = app.activeProduct
    return adsk.fusion.Design.cast(product) if product is not None else None


def document_name() -> Optional[str]:
    app = adsk.core.Application.get()
    try:
        document = app.activeDocument
        return document.name if document is not None else None
    except Exception:
        return None


def preferred_up_axis() -> str:
    """Best-effort guess from Fusion's 'default modeling orientation' preference."""
    try:
        preferences = adsk.core.Application.get().preferences.generalPreferences
        if preferences.defaultModelingOrientation == adsk.core.DefaultModelingOrientations.ZUpModelingOrientation:
            return "z"
    except Exception:
        pass
    return "y"


def load_config_safely() -> Tuple[config_module.ExportConfig, Optional[str]]:
    """Returns (config, error message or None). config.json is read again for every command so edits apply
    without restarting the add-in; an invalid file yields the defaults plus the error to display."""
    try:
        return config_module.load_config(CONFIG_PATH), None
    except ConfigError as exc:
        return config_module.ExportConfig(), str(exc)


# Backwards-compatible private names (used by older code and the test harness).
_toolbar_panel = toolbar_panel
_log = log
_active_design = active_design
_document_name = document_name
_preferred_up_axis = preferred_up_axis


def _ask_output_path(ui, default_file_name: str) -> Optional[str]:
    dialog = ui.createFileDialog()
    dialog.title = EXPORT_TITLE
    dialog.filter = "GLB files (*.glb)"
    dialog.initialFilename = default_file_name
    if dialog.showSave() != adsk.core.DialogResults.DialogOK:
        return None
    return dialog.filename


def _remove_temp_file(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        log("Could not delete temporary file: " + path)


# ------------------------------------------------- shared with synode_commands
_last_export_path = None


def remember_export(path: str) -> None:
    """Remembers the last GLB saved by 'Export to GLB' ('Upload to Asset Library' offers it first)."""
    global _last_export_path
    _last_export_path = path


def last_export_path() -> Optional[str]:
    """Path of the last GLB saved in this Fusion session, if the file still exists."""
    if _last_export_path and os.path.isfile(_last_export_path):
        return _last_export_path
    return None


def add_export_option_inputs(inputs, config) -> None:
    """Adds the 'Mesh quality' and 'Design up axis' dropdowns, preselected from config.json."""
    quality = inputs.addDropDownCommandInput(
        "quality", "Mesh quality", adsk.core.DropDownStyles.TextListDropDownStyle)
    for key, label in QUALITY_LABELS:
        quality.listItems.add(label, key == config.mesh_quality)

    axis = config.up_axis if config.up_axis != "auto" else preferred_up_axis()
    up_axis = inputs.addDropDownCommandInput(
        "up_axis", "Design up axis", adsk.core.DropDownStyles.TextListDropDownStyle)
    up_axis.listItems.add(AXIS_Y, axis == "y")
    up_axis.listItems.add(AXIS_Z, axis == "z")


def selected_export_options(inputs) -> Tuple[str, bool]:
    """Reads the dropdowns of add_export_option_inputs(): (mesh quality key, convert Z-up to Y-up)."""
    quality_label = inputs.itemById("quality").selectedItem.name
    quality = next(key for key, label in QUALITY_LABELS if label == quality_label)
    convert_axis = inputs.itemById("up_axis").selectedItem.name == AXIS_Z
    return quality, convert_axis


def show_export_progress(ui):
    """Shows the cancellable progress dialog used while a design is tessellated and written."""
    progress = ui.createProgressDialog()
    progress.isCancelButtonShown = True
    progress.show(EXPORT_TITLE, "Preparing export...", 0, 1, 0)
    return progress


def tessellation_progress(progress):
    """FusionGeometryExtractor progress callback that updates a (cancellable) Fusion progress dialog."""
    def on_progress(done, total, label):
        maximum = max(total, 1)
        progress.maximumValue = maximum
        progress.progressValue = min(done, maximum)
        progress.message = "Tessellating %v of %m: " + label
        adsk.doEvents()
        if progress.wasCancelled:
            raise ExportCancelled("Export cancelled.")
    return on_progress


def build_gltf_scene(design, quality: str, convert_axis: bool, unit_scale: float, on_progress):
    """Tessellates the design and converts it to a glTF scene. Returns (gltf_scene, statistics, extractor)."""
    extractor = FusionGeometryExtractor(quality, on_progress)
    fusion_scene = extractor.extract(design, document_name())
    gltf_scene = convert_fusion_scene_to_gltf(fusion_scene, ConversionOptions(unit_scale, convert_axis))
    stats = scene_statistics(gltf_scene)
    if stats["meshes"] == 0:
        raise ExportError("The active design contains no visible solid bodies to export.")
    return gltf_scene, stats, extractor


def write_scene(progress, gltf_scene, path: str) -> int:
    """Writes the GLB file while the progress dialog says so. Returns the file size in bytes."""
    progress.message = "Writing GLB..."
    adsk.doEvents()
    return write_glb(gltf_scene, path)


def _export_summary(headline: str, size: int, stats: dict, warnings: List[str]) -> str:
    message = "{}\n\nNodes: {}   Meshes: {}   Triangles: {}   Size: {:,} bytes".format(
        headline, stats["nodes"], stats["meshes"], stats["triangles"], size)
    if warnings:
        message += "\n\nWarnings:\n- " + "\n- ".join(warnings)
    return message


# ----------------------------------------------------------- event handlers
class _CommandCreatedHandler(adsk.core.CommandCreatedEventHandler):
    def notify(self, args):
        ui = adsk.core.Application.get().userInterface
        try:
            command = adsk.core.CommandCreatedEventArgs.cast(args).command
            command.okButtonText = "Export"
            inputs = command.commandInputs
            config, config_error = load_config_safely()

            design_text = (document_name() or "(unnamed design)") if active_design() is not None else NO_DESIGN_TEXT
            inputs.addTextBoxCommandInput("design", "Design", design_text, 1, True)

            destination = inputs.addDropDownCommandInput(
                "destination", "Destination", adsk.core.DropDownStyles.TextListDropDownStyle)
            destination.listItems.add(DEST_FILE, True)
            if config.upload_url:
                destination.listItems.add(DEST_UPLOAD, False)

            add_export_option_inputs(inputs, config)

            if config.unit_scale == DEFAULT_UNIT_SCALE:
                units_text = "Output units: metres (Fusion cm x {:g})".format(config.unit_scale)
            else:
                units_text = "Output scale: Fusion cm x {:g} (from config.json)".format(config.unit_scale)
            inputs.addTextBoxCommandInput("units", "", units_text, 1, True)

            if config_error:
                inputs.addTextBoxCommandInput("config_error", "Config error", config_error, 3, True)

            on_execute = _ExecuteHandler(config, config_error)
            command.execute.add(on_execute)
            on_validate = _ValidateInputsHandler(config_error)
            command.validateInputs.add(on_validate)
            on_destroy = _DestroyHandler()
            command.destroy.add(on_destroy)
            _command_handlers.extend([on_execute, on_validate, on_destroy])
        except Exception:
            log("Command creation failed:\n" + traceback.format_exc())
            ui.messageBox("Failed to open the GLB export command:\n{}".format(traceback.format_exc()))


class _ValidateInputsHandler(adsk.core.ValidateInputsEventHandler):
    def __init__(self, config_error):
        super().__init__()
        self._config_error = config_error

    def notify(self, args):
        event_args = adsk.core.ValidateInputsEventArgs.cast(args)
        event_args.areInputsValid = self._config_error is None and active_design() is not None


class _DestroyHandler(adsk.core.CommandEventHandler):
    def notify(self, args):
        _command_handlers.clear()


class _ExecuteHandler(adsk.core.CommandEventHandler):
    def __init__(self, config, config_error):
        super().__init__()
        self._config = config
        self._config_error = config_error

    def notify(self, args):
        ui = adsk.core.Application.get().userInterface
        try:
            if self._config_error:
                raise ConfigError(self._config_error)
            inputs = adsk.core.CommandEventArgs.cast(args).command.commandInputs
            destination = inputs.itemById("destination").selectedItem.name
            quality, convert_axis = selected_export_options(inputs)

            design = active_design()
            if design is None:
                raise ExportError(NO_DESIGN_ERROR)

            output_path = None
            if destination == DEST_FILE:
                selected = _ask_output_path(ui, self._config.default_file_name)
                if not selected:
                    return  # user cancelled the save dialog
                output_path = normalize_output_path(selected)

            progress = show_export_progress(ui)
            try:
                headline, size, stats, extractor = self._export(progress, design, quality, convert_axis, output_path)
            finally:
                progress.hide()

            message = _export_summary(headline, size, stats, extractor.report.warnings())
            log(message.replace("\n", " | "))
            ui.messageBox(message, EXPORT_TITLE,
                          adsk.core.MessageBoxButtonTypes.OKButtonType,
                          adsk.core.MessageBoxIconTypes.InformationIconType)
        except ExportCancelled:
            log("Export cancelled by the user.")
            ui.messageBox("Export cancelled.", EXPORT_TITLE)
        except ExportError as exc:
            log("Export failed: {}".format(exc))
            ui.messageBox(str(exc), EXPORT_TITLE,
                          adsk.core.MessageBoxButtonTypes.OKButtonType,
                          adsk.core.MessageBoxIconTypes.CriticalIconType)
        except Exception as exc:
            log("Unexpected export error:\n" + traceback.format_exc())
            ui.messageBox("{}\n\n{}".format(exc or type(exc).__name__, DETAILS_IN_TEXT_COMMANDS), EXPORT_TITLE,
                          adsk.core.MessageBoxButtonTypes.OKButtonType,
                          adsk.core.MessageBoxIconTypes.CriticalIconType)

    def _export(self, progress, design, quality: str, convert_axis: bool, output_path: Optional[str]):
        """Tessellates and writes (or uploads) the design. Returns (headline, size, stats, extractor)."""
        gltf_scene, stats, extractor = build_gltf_scene(
            design, quality, convert_axis, self._config.unit_scale, tessellation_progress(progress))
        if output_path is not None:
            size = write_scene(progress, gltf_scene, output_path)
            remember_export(output_path)
            return "GLB exported successfully:\n{}".format(output_path), size, stats, extractor
        size = self._upload_to_server(progress, gltf_scene)
        return "GLB uploaded successfully.", size, stats, extractor

    def _upload_to_server(self, progress, gltf_scene) -> int:
        """Legacy 'Upload to server' destination (config.json upload_url): temporary GLB + multipart POST."""
        temp_path = os.path.join(tempfile.gettempdir(), "fusion-export-{}.glb".format(uuid.uuid4()))
        try:
            size = write_scene(progress, gltf_scene, temp_path)
            progress.message = "Uploading GLB..."
            adsk.doEvents()
            upload_glb(temp_path, self._config.upload_url, self._config.api_key,
                       self._config.upload_timeout_seconds)
        finally:
            _remove_temp_file(temp_path)
        return size
