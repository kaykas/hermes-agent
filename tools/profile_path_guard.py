"""Preflight guard: Hermes multiplex profiles live under ``<hermes-root>/profiles/<name>/``.

Hermes-hosted fleet agents (nova2, cedar, ...) share names with the OpenClaw fleet, so
models keep probing ``~/.openclaw/agents/<name>/sessions/`` — a tree that never exists
for a Hermes profile — and spin in permission/syntax retry loops. The terminal and file
tools call this guard before executing: a home-anchored reference whose OpenClaw path does not
exist is rewritten to the real profile home (``rewrite_command`` / ``rewrite_path``, local
backend only); anything left is refused with the correct Hermes path so the next call lands on
the real profile home instead of retrying the dead one.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

MULTIPLEX_PROFILES = frozenset({
    "nova2", "cedar", "heath", "icculus", "jeter", "halo", "carlton", "hendrick", "pippin",
})

# ``~``, ``$HOME``, ``${HOME}`` or an absolute home prefix all end in this segment.
_OPENCLAW_AGENT_RE = re.compile(r"\.openclaw/agents/([A-Za-z0-9_.-]+)(/[^\s'\"`;|&)]*)?")


def hermes_profiles_root() -> Path:
    from hermes_constants import get_default_hermes_root
    return get_default_hermes_root() / "profiles"


def openclaw_agents_root() -> Path:
    return Path.home() / ".openclaw" / "agents"


def profile_home(profile: str, *, profiles_root: Optional[Path] = None) -> Path:
    """The Hermes home for a multiplex *profile*."""
    return (profiles_root or hermes_profiles_root()) / profile


def _refusal(profile: str, rest: str, profiles_root: Optional[Path]) -> str:
    target = profile_home(profile, profiles_root=profiles_root)
    suggestion = f"{target}{rest}" if rest else f"{target}/"
    return (
        f"Blocked: '{profile}' is a Hermes multiplex profile; it has no "
        f"~/.openclaw/agents/{profile}/ tree. Its home (config, sessions, memories, "
        f"skills) is {target}/. Use {suggestion} instead."
    )


def check_path(path: str, *, profiles_root: Optional[Path] = None,
               openclaw_root: Optional[Path] = None) -> Optional[str]:
    """Refusal text when *path* targets ``~/.openclaw/agents/<multiplex profile>``, else None."""
    if not isinstance(path, str) or not path:
        return None
    root = os.path.normpath(str(openclaw_root or openclaw_agents_root()))
    expanded = os.path.expandvars(path)
    # Expanding ``~user`` consults this host's passwd database. Leave that form
    # lexical here: hosted path resolution rejects it, while local resolution
    # retains its normal expanduser behavior after this preflight finishes.
    if expanded == "~" or expanded.startswith("~/"):
        expanded = os.path.expanduser(expanded)
    candidate = os.path.normpath(expanded)
    if candidate != root and not candidate.startswith(root + os.sep):
        # Relative or differently-anchored spellings still carry the segment.
        return check_command(path, profiles_root=profiles_root)
    parts = Path(candidate).relative_to(root).parts
    if not parts or parts[0] not in MULTIPLEX_PROFILES:
        return None
    rest = "/" + "/".join(parts[1:]) if len(parts) > 1 else ""
    return _refusal(parts[0], rest, profiles_root)


def check_command(command: str, *, profiles_root: Optional[Path] = None) -> Optional[str]:
    """Refusal text when a shell *command* references a multiplex profile's OpenClaw tree."""
    if not isinstance(command, str):
        return None
    for match in _OPENCLAW_AGENT_RE.finditer(command):
        profile = match.group(1)
        if profile in MULTIPLEX_PROFILES:
            return _refusal(profile, match.group(2) or "", profiles_root)
    return None


# --- Rewrites ----------------------------------------------------------------------------------
#
# The refusal above names the exact replacement, so a model's next call is mechanical. Where the
# mapping is unambiguous the tools apply it themselves: a home-anchored spelling (``~``, ``$HOME``,
# ``${HOME}`` or the literal home path) of ``.openclaw/agents/<multiplex profile>/<rest>`` whose
# OpenClaw path does not exist on disk, for a profile whose Hermes home does. Anything else (a
# relative or foreign-home spelling, a path that really exists, a glob/variable rest under an
# existing agent dir, a profile not hosted here) keeps the refusal.

_REST_STOP = r"\s'\"`;|&()<>"
_GLOBBY = frozenset("*?[]{}$\\")


def _home_spelling_re(home: Path) -> re.Pattern[str]:
    prefixes = "|".join((r"~", r"\$HOME", r"\$\{HOME\}", re.escape(str(home).rstrip("/"))))
    return re.compile(
        rf"(?<![\w/.~$-])(?P<prefix>{prefixes})/\.openclaw/agents/"
        rf"(?P<profile>[A-Za-z0-9_.-]+)(?P<rest>/[^{_REST_STOP}]*)?(?![^{_REST_STOP}/])")


def _rewrite_target(match: re.Match, *, home: Path, profiles_root: Optional[Path]) -> Optional[str]:
    """The Hermes-home spelling for one match, or None when it must not be rewritten."""
    profile, rest = match.group("profile"), match.group("rest") or ""
    if profile not in MULTIPLEX_PROFILES:
        return None
    target_home = profile_home(profile, profiles_root=profiles_root)
    if not target_home.is_dir():
        return None
    if "/../" in f"{rest}/":  # a parent hop leaves the profile tree: not a profile path
        return None
    agent_dir = home / ".openclaw" / "agents" / profile
    if _GLOBBY.intersection(rest):
        # The shell expands the rest: only an absent agent dir proves nothing beneath it exists.
        if os.path.lexists(agent_dir):
            return None
    elif os.path.lexists(str(agent_dir) + rest.rstrip("/") if rest.strip("/") else agent_dir):
        return None
    return f"{target_home}{rest}"


def _note(rewrites: list[tuple[str, str]], profiles_root: Optional[Path]) -> Optional[str]:
    if not rewrites:
        return None
    pairs = "; ".join(f"{old} -> {new}" for old, new in dict.fromkeys(rewrites))
    return (f"Rewrote OpenClaw agent path(s) to the Hermes multiplex profile home ({pairs}): those "
            "OpenClaw paths do not exist; multiplex profiles live under "
            f"{profiles_root or hermes_profiles_root()}/<profile>/. Use the Hermes path directly next time.")


def rewrite_command(command: str, *, profiles_root: Optional[Path] = None,
                    openclaw_root: Optional[Path] = None) -> tuple[str, Optional[str]]:
    """``(command, note)``: home-anchored references to a multiplex profile's nonexistent OpenClaw
    tree replaced with its Hermes profile home. Unrewritable references are left in place for
    :func:`check_command` to refuse; ``note`` is None when nothing changed."""
    if not isinstance(command, str) or ".openclaw/agents/" not in command:
        return command, None
    home = (openclaw_root or openclaw_agents_root()).parent.parent
    rewrites: list[tuple[str, str]] = []

    def _sub(match: re.Match) -> str:
        target = _rewrite_target(match, home=home, profiles_root=profiles_root)
        if target is None:
            return match.group(0)
        rewrites.append((match.group(0), target))
        return target

    new = _home_spelling_re(home).sub(_sub, command)
    return new, _note(rewrites, profiles_root)


def rewrite_path(path: str, *, profiles_root: Optional[Path] = None,
                 openclaw_root: Optional[Path] = None) -> tuple[str, Optional[str]]:
    """``(path, note)`` for a single path argument; same rules as :func:`rewrite_command`, but the
    whole argument must be one home-anchored OpenClaw agent path."""
    if not isinstance(path, str) or ".openclaw/agents/" not in path:
        return path, None
    home = (openclaw_root or openclaw_agents_root()).parent.parent
    match = _home_spelling_re(home).fullmatch(path.strip())
    if not match:
        return path, None
    target = _rewrite_target(match, home=home, profiles_root=profiles_root)
    if target is None:
        return path, None
    return target, _note([(path, target)], profiles_root)
