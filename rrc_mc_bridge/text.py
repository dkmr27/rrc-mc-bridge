"""Text cleaning, formatting and truncation. Pure functions, no I/O."""

from __future__ import annotations

import re
import unicodedata

MESH_MAX_TEXT_BYTES = 160  # MeshCore MAX_TEXT_LEN, includes "<node_name>: "
NAME_MAX_CHARS = 24
ELLIPSIS = "…"

_WS = re.compile(r"\s+")


def clean_text(s: str) -> str:
    """Drop control/format characters (incl. newlines, NUL), collapse whitespace."""
    out = []
    for ch in s:
        cat = unicodedata.category(ch)
        if ch in "\r\n\t":
            out.append(" ")
        elif cat in ("Cc", "Cf", "Cs", "Co") and ch != "‍":  # keep ZWJ for emoji
            continue
        else:
            out.append(ch)
    return _WS.sub(" ", "".join(out)).strip()


def clean_name(s: str) -> str:
    """Clean a display name so it cannot fake the bridge's message format."""
    s = clean_text(s)
    for bad in "<>:":
        s = s.replace(bad, "_")
    return s[:NAME_MAX_CHARS].strip()


def truncate_bytes(s: str, max_bytes: int, *, ellipsis: bool = True) -> str:
    """Cut s to at most max_bytes of UTF-8 on a character boundary."""
    b = s.encode("utf-8")
    if len(b) <= max_bytes:
        return s
    tail = ELLIPSIS.encode("utf-8") if ellipsis else b""
    budget = max(max_bytes - len(tail), 0)
    cut = b[:budget].decode("utf-8", errors="ignore")
    return cut.rstrip() + (ELLIPSIS if ellipsis else "")


def split_mesh_text(raw: str) -> tuple[str, str]:
    """MeshCore channel frames carry "Sender: message". Returns (sender, message)."""
    raw = raw.rstrip("\x00")
    sender, sep, msg = raw.partition(": ")
    if not sep:
        return "", raw
    return sender, msg


def rrc_nick(sender: str, suffix: str, max_bytes: int = 32) -> str:
    """Nick shown on RRC for a mesh sender, e.g. 'alice~mc' (fits rrcd's 32 bytes)."""
    name = clean_name(sender) or "unknown"
    budget = max_bytes - len(suffix.encode("utf-8"))
    name = truncate_bytes(name, budget, ellipsis=False)
    return f"{name}{suffix}"


def mesh_line(text_prefix: str, name: str, text: str, node_name: str) -> str:
    """Channel text for the mesh, e.g. '<bob> hi'. Firmware adds '<node_name>: '."""
    budget = MESH_MAX_TEXT_BYTES - len(f"{node_name}: ".encode("utf-8"))
    return truncate_bytes(f"{text_prefix}<{clean_name(name) or 'unknown'}> {text}", budget)
