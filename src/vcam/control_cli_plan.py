"""Printing a plan: what a configuration change would add, restart or remove.

``vcam config plan``, ``--dry-run`` and a refused disruptive change print a
plan from ``POST /config/plan`` or a v2 write. A v1 plan lists the changed
cameras by name; a v2 plan gives the effect on every camera, scene, server and
replay, and the media path each stream of a changed camera lands on
(capability ``media-paths``), which decides what the stream supports.
"""

from __future__ import annotations

from typing import Any

from rich.console import Console
from rich.markup import escape


def _cell(value: Any) -> str:
    # Plans name sources, paths and reasons, which can contain Rich markup. As
    # control_cli._cell, which imports this module and so cannot be imported here.
    return escape("" if value is None else str(value))


def print_plan(plan: dict[str, Any], out: Console) -> None:
    changes = plan.get("plan") or plan
    if isinstance(changes.get("cameras"), list):
        print_plan_v2(changes, out)
        return
    for label, key in (("add", "added"), ("remove", "removed"), ("update", "updated")):
        for item in changes.get(key) or []:
            out.print(f"  {label:<7} {_cell(item.get('name'))} (port {_cell(item.get('port'))})")
    for item in changes.get("restart_required") or []:
        out.print(f"  restart {_cell(item)}")
    if not any(changes.get(k) for k in ("added", "removed", "updated", "restart_required")):
        out.print("  no changes")
    if changes.get("disruptive"):
        reasons = ", ".join(changes.get("disruptive_reasons") or []) or "full restart"
        out.print(f"[yellow]disruptive:[/] {_cell(reasons)}")


def print_plan_v2(plan: dict[str, Any], out: Console) -> None:
    """A v2 plan: the effect on every camera, scene, server and replay that changes.

    Under an added, updated or restarted camera, each of its streams with the
    media path that serves it, when the engine reports them.
    """
    paths: dict[str, list[tuple[Any, Any]]] = {}
    for entry in plan.get("media_paths") or []:
        if isinstance(entry, dict) and entry.get("camera") is not None:
            paths.setdefault(str(entry["camera"]), []).append(
                (entry.get("stream"), entry.get("media_path"))
            )
    changed = 0
    for kind, key, label in (
        ("camera", "cameras", "id"),
        ("scene", "scenes", "id"),
        ("server", "servers", "port"),
        ("replay", "replays", "id"),
    ):
        for item in plan.get(key) or []:
            if not isinstance(item, dict) or item.get("effect") in (None, "none"):
                continue
            changed += 1
            reason = f" ({_cell(item['reason'])})" if item.get("reason") else ""
            out.print(f"  {_cell(item['effect']):<8} {kind} {_cell(item.get(label))}{reason}")
            if kind == "camera" and item["effect"] != "remove":
                for stream, media_path in paths.get(str(item.get(label)), []):
                    out.print(f"{'':11}stream {_cell(stream)}: {_cell(media_path)}")
    for item in plan.get("restart_required") or []:
        changed += 1
        out.print(f"  restart  engine ({_cell(item)})")
    if not changed:
        out.print("  no changes")
    if plan.get("disruptive"):
        reasons = "; ".join(str(r) for r in plan.get("reasons") or []) or "other streams restart"
        out.print(f"[yellow]disruptive:[/] {_cell(reasons)}")
