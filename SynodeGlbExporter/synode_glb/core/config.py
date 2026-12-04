"""Add-in configuration (replaces the hard-coded ExportOptions of the SolidWorks plugin)."""

import json
import math
import os
import re
import urllib.parse
from dataclasses import dataclass

from .errors import ConfigError

MESH_QUALITIES = ("low", "normal", "high", "very_high")
UP_AXES = ("auto", "y", "z")

# Plain http:// is only accepted for a Synode Projects server running on this computer (development).
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
_CLIENT_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LOCALE_PATTERN = re.compile(r"^[a-z]{2}$")


@dataclass
class ExportConfig:
    # Multiplier from Fusion internal length unit (cm) to output units. 0.01 -> metres,
    # which matches the SolidWorks plugin output (SolidWorks API is in metres, UnitScale = 1).
    unit_scale: float = 0.01
    upload_url: str = ""
    api_key: str = "API_KEY_DEV"
    upload_timeout_seconds: float = 120.0
    default_file_name: str = "fusion-export.glb"
    mesh_quality: str = "high"
    up_axis: str = "auto"
    # Synode Projects (web app that hosts the login page, the plugin API and the Asset Library).
    # Production default, same as the SolidWorks and Inventor add-ins (override in config.json for development).
    synode_web_url: str = "https://synode-plugin-test-dot-synode-rc.nn.r.appspot.com"
    synode_client_id: str = "synode-fusion360"
    synode_locale: str = "en"
    auth_timeout_seconds: float = 300.0


def _number(data, key, default):
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ConfigError("config.json: '{}' must be a positive number.".format(key))
    return float(value)


def _text(data, key, default):
    value = data.get(key, default)
    if not isinstance(value, str):
        raise ConfigError("config.json: '{}' must be a string.".format(key))
    return value


def _choice(data, key, default, choices):
    value = _text(data, key, default).strip().lower()
    if value not in choices:
        raise ConfigError("config.json: '{}' must be one of: {}.".format(key, ", ".join(choices)))
    return value


def _pattern(data, key, default, pattern, description):
    value = _text(data, key, default).strip()
    if not pattern.match(value):
        raise ConfigError("config.json: '{}' must be {}.".format(key, description))
    return value


def _web_url(data, key, default):
    """Base address of Synode Projects, without a trailing slash (tokens are only sent over https or to localhost)."""
    value = _text(data, key, default).strip().rstrip("/")
    parsed = urllib.parse.urlsplit(value)
    try:
        parsed.port
    except ValueError:
        raise ConfigError("config.json: '{}' contains an invalid port.".format(key))
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ConfigError("config.json: '{}' must be the address of Synode Projects, e.g. https://synode.example.com."
                          .format(key))
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ConfigError("config.json: '{}' must not contain a query string, a fragment or credentials.".format(key))
    if parsed.scheme == "http" and parsed.hostname.lower() not in LOOPBACK_HOSTS:
        raise ConfigError("config.json: '{}' must use https:// (http:// is only allowed for localhost).".format(key))
    return value


def parse_config(data: dict) -> ExportConfig:
    if not isinstance(data, dict):
        raise ConfigError("config.json must contain a JSON object.")
    defaults = ExportConfig()
    file_name = _text(data, "default_file_name", defaults.default_file_name).strip() or defaults.default_file_name
    if not file_name.lower().endswith(".glb"):
        file_name += ".glb"
    return ExportConfig(
        unit_scale=_number(data, "unit_scale", defaults.unit_scale),
        upload_url=_text(data, "upload_url", defaults.upload_url).strip(),
        api_key=_text(data, "api_key", defaults.api_key),
        upload_timeout_seconds=_number(data, "upload_timeout_seconds", defaults.upload_timeout_seconds),
        default_file_name=file_name,
        mesh_quality=_choice(data, "mesh_quality", defaults.mesh_quality, MESH_QUALITIES),
        up_axis=_choice(data, "up_axis", defaults.up_axis, UP_AXES),
        synode_web_url=_web_url(data, "synode_web_url", defaults.synode_web_url),
        synode_client_id=_pattern(data, "synode_client_id", defaults.synode_client_id, _CLIENT_ID_PATTERN,
                                  "1-64 letters, digits, '.', '_' or '-'"),
        synode_locale=_pattern(data, "synode_locale", defaults.synode_locale, _LOCALE_PATTERN,
                               "a two-letter language code of Synode Projects (en, fr, nl, de, es, se, fi, it)"),
        auth_timeout_seconds=_number(data, "auth_timeout_seconds", defaults.auth_timeout_seconds),
    )


def load_config(path: str) -> ExportConfig:
    """Loads config.json; a missing file yields the defaults."""
    if not os.path.exists(path):
        return ExportConfig()
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise ConfigError("config.json is not valid JSON (line {}, column {}): {}".format(exc.lineno, exc.colno, exc.msg))
    except OSError as exc:
        raise ConfigError("Cannot read config.json: {}".format(exc))
    return parse_config(data)
