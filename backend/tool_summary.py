"""One line saying what a tool call did, for the transcript.

The transcript shows each tool call as its name and this line: the command it
ran, the file it touched, the pattern or query it searched for. The arguments
themselves never leave the backend, because a write's arguments hold the whole
file and a shell call can carry a heredoc of any size.
"""

import os

TOOL_SUMMARY_MAX = 120

# Paths read as ~/... so the part that differs fits in the line.
_HOME = os.path.expanduser("~").rstrip("/")

# Read at most this much of any one value before collapsing whitespace, so a
# 1 MB heredoc in a shell command costs a slice, not a split of the whole thing.
_READ_MAX = TOOL_SUMMARY_MAX * 4

# What a one-word verb (create, strReplace, search, complete) acts on.
_VERB_OBJECTS = ("path", "file_path", "query", "task_list_description", "context_update")

# Last resort, in order: whatever names the call best.
_FALLBACK_KEYS = ("command", "path", "file_path", "query", "url", "task", "label",
                  "__tool_use_purpose")


def _one_line(value) -> str:
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if not isinstance(value, str):
        return ""
    return " ".join(value[:_READ_MAX].split())


def _cap(text: str) -> str:
    if _HOME and _HOME != "~":
        text = text.replace(_HOME + "/", "~/")
    if len(text) <= TOOL_SUMMARY_MAX:
        return text
    return text[:TOOL_SUMMARY_MAX - 1].rstrip() + "…"


def tool_summary(name: str, inp) -> str:
    """At most TOOL_SUMMARY_MAX characters on one line; empty when unknown."""
    if not isinstance(inp, dict):
        return ""

    def s(key):
        return _one_line(inp.get(key))

    verb = s("command") or s("operation")
    if verb and " " not in verb:
        obj = next((s(k) for k in _VERB_OBJECTS if s(k)), "")
        if obj:
            return _cap(f"{verb} {obj}")

    ops = inp.get("operations")
    if isinstance(ops, list):
        paths = [p for p in (_one_line(o.get("path")) for o in ops if isinstance(o, dict)) if p]
        if paths:
            return _cap(", ".join(paths))

    if s("service_name") and s("operation_name"):
        region = s("region")
        return _cap(f"{s('service_name')} {s('operation_name')}"
                    + (f" ({region})" if region else ""))

    if s("pattern"):
        where = s("path") or s("file_path")
        return _cap(s("pattern") + (f" in {where}" if where else ""))

    for key in _FALLBACK_KEYS:
        value = s(key)
        if value:
            return _cap(value)
    return ""
