"""Synode GLB Exporter - Autodesk Fusion add-in entry point.

Fusion calls run() when the add-in is started and stop() when it is stopped or
Fusion shuts down.

The Synode commands (Login to Synode / Upload to Asset Library) are started
separately: if they fail, the GLB export command keeps working.
"""

import traceback

import adsk.core

from .synode_glb.fusion import export_command

_synode_commands = None


def run(context):
    global _synode_commands
    try:
        export_command.start()
    except Exception:
        adsk.core.Application.get().userInterface.messageBox(
            "Synode GLB Exporter failed to start:\n{}".format(traceback.format_exc()))

    try:
        from .synode_glb.fusion import synode_commands
        _synode_commands = synode_commands
        synode_commands.start()
    except Exception:
        adsk.core.Application.get().userInterface.messageBox(
            "Synode Login / Upload commands failed to start (the GLB export still works):\n{}".format(
                traceback.format_exc()))


def stop(context):
    global _synode_commands
    if _synode_commands is not None:
        try:
            _synode_commands.stop()
        except Exception:
            adsk.core.Application.get().userInterface.messageBox(
                "Synode Login / Upload commands failed to stop cleanly:\n{}".format(traceback.format_exc()))
        _synode_commands = None

    try:
        export_command.stop()
    except Exception:
        adsk.core.Application.get().userInterface.messageBox(
            "Synode GLB Exporter failed to stop cleanly:\n{}".format(traceback.format_exc()))
