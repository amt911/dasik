"""Which package owns each of many paths — one ``pacman -Qo`` for all of them.

Four actions used to ask one path at a time: 31 processes and ~3.9 s of a real
``plan`` (torre, 2026-12-16), against 0.13 s for one call carrying every path.

The batch is only trusted where it is unambiguous. pacman prints an owned path
as it RESOLVED it (``/bin/ls`` comes back as ``/usr/bin/ls``) and an unowned one
on stderr as given, and its exit code counts errors across the whole batch. A
path the batch output does not name verbatim — resolved differently, a
localized message — is asked again on its own, which is the old one-path
question with the old one-path answer.
"""
from typing import Dict, Iterable, Optional

from ..command_worker.command_worker import Command

_OWNED = " is owned by "
_UNOWNED = "error: No package owns "


def _text(result, attr: str) -> str:
    raw = getattr(result, attr, b"") or b""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) else ""


def _single(path: str, target) -> Optional[str]:
    """One path, one process: the package name, ``""`` when pacman says it is
    owned but the name cannot be read, None when unowned or unknown."""
    try:
        result = Command.execute("pacman", ["-Qo", path], target=target)
    except Exception:      # nosec B110 - a failed probe just means "unknown"
        return None
    if getattr(result, "returncode", 1) != 0:
        return None
    out = _text(result, "stdout")
    return out.split(_OWNED, 1)[1].split()[0] if _OWNED in out else ""


def pacman_owners(paths: Iterable[str], target) -> Dict[str, Optional[str]]:
    """``{path: owner}`` for every path in *paths*.

    The owner is the package name; ``""`` when pacman says the path is owned
    but in words this cannot read; None when nothing owns it or the probe could
    not run. Callers that only ask "is it a package's?" test the value against
    None; callers that name the package use its truthiness.
    """
    wanted = list(dict.fromkeys(paths))
    if not wanted:
        return {}
    try:
        result = Command.execute("pacman", ["-Qo", *wanted], target=target)
    except Exception:      # nosec B110 - a failed probe just means "unknown"
        return {path: None for path in wanted}
    owned: Dict[str, str] = {}
    for line in _text(result, "stdout").splitlines():
        if _OWNED in line:
            printed, rest = line.split(_OWNED, 1)
            words = rest.split()
            if words:
                owned.setdefault(printed, words[0])
    unowned = {line[len(_UNOWNED):].strip()
               for line in _text(result, "stderr").splitlines()
               if line.startswith(_UNOWNED)}
    answer: Dict[str, Optional[str]] = {}
    for path in wanted:
        if path in owned:
            answer[path] = owned[path]
        elif path in unowned:
            answer[path] = None
        else:
            answer[path] = _single(path, target)
    return answer
