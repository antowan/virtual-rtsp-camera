"""CLI commands and printers for the media of the engine's host: its cameras and encoders.

``vcam devices`` lists the cameras the engine can publish (capability
``device-cameras``); ``vcam doctor`` prints the encoders the engine's ffmpeg
can really use (capability ``encoders``).
"""

from __future__ import annotations

from typing import Any

from rich.markup import escape
from rich.table import Table

from .control_cli import (
    CaFileOption,
    ConfigOption,
    EndpointOption,
    JsonOption,
    TokenFileOption,
    _cell,
    _emit,
    _handled,
    _rows,
    connect,
    console,
)

#: What turns devices on, for a hint when they are off.
ENABLE_DEVICES = (
    "add `devices: {enabled: true}` to the engine's config file, "
    "then run `vcam config reload --apply`"
)


def devices(
    config: ConfigOption = None,
    endpoint: EndpointOption = None,
    token_file: TokenFileOption = None,
    ca_file: CaFileOption = None,
    as_json: JsonOption = False,
) -> None:
    """List the cameras of the engine's host, which `device://ID` sources name."""
    v2 = connect(config, endpoint, token_file, ca_file).require_v2("`vcam devices`")
    with _handled():
        v2.require("device-cameras")
        found = v2.devices()
    if as_json:
        _emit(found)
    else:
        print_device_list(found)


def print_device_list(found: dict[str, Any]) -> None:
    backend = escape(str(found.get("backend") or "none"))
    if not found.get("enabled"):
        console.print(f"Devices are off on this engine (backend {backend}); {ENABLE_DEVICES}.")
        return
    entries = _rows(found.get("devices"))
    if not entries:
        console.print(f"No camera found on the engine's host (backend {backend}).")
        return
    table = Table(title=f"Devices ({backend})", title_justify="left")
    for column in ("source", "name", "present", "used by"):
        table.add_column(column, overflow="fold")
    for entry in entries:
        users = ", ".join(
            f"{user.get('camera')}/{user.get('sensor')}" for user in _rows(entry.get("in_use_by"))
        )
        table.add_row(
            _cell(entry.get("source")),
            _cell(entry.get("name")),
            "yes" if entry.get("present") else "no",
            _cell(users or None),
        )
    console.print(table)


def print_encoders(report: Any) -> None:
    """The tested encoders and what `encoder: auto` picks; never a failure of the check."""
    if not isinstance(report, dict) or not isinstance(report.get("encoders"), list):
        return
    for entry in report["encoders"]:
        if not isinstance(entry, dict):
            continue
        name = escape(str(entry.get("name")))
        kind = "hardware" if entry.get("hardware") else "software"
        if entry.get("usable"):
            console.print(f"[green]OK[/]   encoder {name} ({kind})")
        else:
            console.print(f"[dim]--   encoder {name} ({kind}): not usable[/]")
    auto = report.get("auto")
    if isinstance(auto, dict):
        picks = ", ".join(f"{escape(str(c))} → {escape(str(e))}" for c, e in auto.items())
        console.print(f"[dim]encoder auto: {picks}[/]")
