"""Terminal adapter for the fleet's CLI mutation preflight.

Only mutation-capable CLI families enter the preflight. Other shell commands pay
no import or subprocess cost. A known blocked or unverifiable mutation returns a
non-retryable terminal rejection instead of producing a sequence of variants.

The shell string is split at control operators (|, ||, &&, ;, &) and stops at
redirections, and each simple command is checked on its own. Checking the whole
string used to hand a later command's flags to the first one, so
`hermes cron list --json > f; python3 -c ...` was rejected for `-c`.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import shlex
from pathlib import Path

logger = logging.getLogger(__name__)
_MUTATION_COMMANDS = {"git", "gh", "vercel", "hermes"}
_PREFLIGHT_ENV = "HERMES_CLI_PREFLIGHT"
_DEFAULT_PREFLIGHT = Path.home() / ".hermes" / "scripts" / "hermes-cli-preflight.py"
_SEPARATORS = {"|", "||", "&&", ";", "&", "|&", ";;"}
_PUNCT = set("();<>|&")


def _load_preflight():
    path = Path(os.environ.get(_PREFLIGHT_ENV, str(_DEFAULT_PREFLIGHT)))
    spec = importlib.util.spec_from_file_location("hermes_cli_preflight_runtime", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load CLI preflight from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _simple_commands(command: str) -> list[list[str]]:
    """Split a shell string into simple commands, dropping redirections."""
    lex = shlex.shlex(command, posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    tokens = list(lex)
    out: list[list[str]] = []
    cur: list[str] = []
    in_redirect = False
    for tok in tokens:
        is_op = bool(tok) and all(ch in _PUNCT for ch in tok)
        if is_op and tok in _SEPARATORS:
            if cur:
                out.append(cur)
            cur, in_redirect = [], False
            continue
        if is_op:  # redirection such as >, >>, <, >&, 2>&1 pieces, or ( )
            if tok in ("(", ")"):
                continue
            if cur and cur[-1].isdigit():  # the fd number in 2>file
                cur.pop()
            in_redirect = True
            continue
        if in_redirect:  # the redirection target is not an argument
            in_redirect = False
            continue
        cur.append(tok)
    if cur:
        out.append(cur)
    return out


def cli_mutation_block(command: str, *, cwd: str | None = None) -> str | None:
    try:
        commands = _simple_commands(command)
    except ValueError:
        return None
    targets = [argv for argv in commands if argv and Path(argv[0]).name in _MUTATION_COMMANDS]
    if not targets:
        return None
    try:
        preflight = _load_preflight()
    except Exception as exc:
        # A missing/broken optional guard must not make every mutation impossible.
        logger.warning("CLI mutation preflight could not run: %s", exc)
        return None
    for argv in targets:
        try:
            verdict = preflight.check_command(argv, cwd=cwd)
        except Exception as exc:
            logger.warning("CLI mutation preflight could not run: %s", exc)
            continue
        if verdict.code != 0:
            return f"CLI mutation preflight {verdict.status}: {verdict.reason}"
    return None
