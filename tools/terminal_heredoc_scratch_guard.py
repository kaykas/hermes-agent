"""Local terminal guards for Python heredocs and scratch-script syntax.

Long Python heredocs are fragile in agent-issued shell commands. Keep short probes
convenient, but move substantial code into a real scratch file and compile it before
any foreground process is spawned.
"""

from __future__ import annotations

import hashlib
import os
import py_compile
import re
import shlex
from pathlib import Path


_PYTHON_HEREDOC_START = re.compile(
    r"\bpython(?:3(?:\.\d+)?)?\b[^\n]*?<<-?\s*(?P<quote>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)[^\n]*\n"
)
_PY_PATH = re.compile(r"(?P<path>(?:/[^\s'\"]+|~[^\s'\"]*|\$HOME[^\s'\"]*)\.py)")


def reject_python_heredoc(command: str) -> str | None:
    """Return a block reason for Python heredocs longer than three body lines."""
    if not command:
        return None
    for match in _PYTHON_HEREDOC_START.finditer(command):
        tag = match.group("tag")
        remainder = command[match.end():]
        lines = remainder.splitlines()
        body = []
        terminated = False
        for line in lines:
            if line.strip() == tag:
                terminated = True
                break
            body.append(line)
        if not terminated or len(body) > 3:
            return (
                "Python heredocs over three lines (including unterminated heredocs) are blocked. "
                "Write the probe with write_file under /Users/jkw/.hermes/cache/scratch/, "
                "then run python3 -m py_compile before executing it. For approved local probes, "
                "use /Users/jkw/.hermes/scripts/scratch-py.sh < FILE with that reviewed file."
            )
    return None


# Any heredoc operator (``<<`` / ``<<-``), not a here-string (``<<<``).
_HEREDOC_OP = re.compile(
    r"(?<!<)<<(?P<dash>-?)(?!<)\s*(?P<quote>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_]*)(?P=quote)"
)
_BARE_HEREDOC_OP = re.compile(r"(?<!<)<<(?!<)")
_PYTHON_WORD = re.compile(r"\bpython(?:3(?:\.\d+)?)?\b")
# Redirections that may sit between ``python3 -`` and the heredoc (``2>&1``, ``> out.log``).
_REDIRECT = re.compile(r"\d*>>?&?\s*[^\s;&|<>()]+")
# Short interpreter flags that keep the program on stdin; -W/-X take a value.
_STDIN_SAFE_FLAG = re.compile(r"-[uBIEsSOqbdvR]+")
_VALUE_FLAGS = ("-W", "-X")


def _reads_program_from_stdin(args: str) -> bool:
    """True when the interpreter argv between ``python3`` and ``<<`` takes its program from
    stdin (``python3 -``, ``python3 -u``, bare ``python3``) — not ``-c``/``-m``/a script path,
    where the heredoc is data and compiling it as Python would be wrong."""
    args = _REDIRECT.sub(" ", args)
    if re.search(r"[;&|()`<>]|\$\(", args):
        return False
    try:
        tokens = shlex.split(args)
    except ValueError:
        return False
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token == "-":
            return True
        if token in _VALUE_FLAGS:
            i += 2
            continue
        if token.startswith(_VALUE_FLAGS) or _STDIN_SAFE_FLAG.fullmatch(token):
            i += 1
            continue
        return False  # -c / -m / -i / a script path / anything unrecognised
    return True


def _balanced_quotes(text: str) -> bool:
    return text.count("'") % 2 == 0 and text.count('"') % 2 == 0


def _python_heredoc_op(line: str, ops: list[re.Match]) -> re.Match | None:
    """The single heredoc operator on *line* when it feeds a Python program on stdin."""
    if len(ops) != 1:
        return None
    op = ops[0]
    head = line[:op.start()]
    words = list(_PYTHON_WORD.finditer(head))
    if not words:
        return None
    word = words[-1]
    if not _balanced_quotes(head[:word.start()]):
        return None
    return op if _reads_program_from_stdin(head[word.end():]) else None


def _scratch_root() -> Path:
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "cache" / "scratch"


def _write_and_compile(body: str, scratch_dir: Path) -> tuple[Path, str | None]:
    """Content-addressed scratch file for *body*; ``(path, compile error or None)``."""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:12]
    scratch_dir.mkdir(parents=True, exist_ok=True)
    path = scratch_dir / f"heredoc-{digest}.py"
    try:
        current = path.read_text(encoding="utf-8") if path.is_file() else None
    except OSError:
        current = None
    if current != body:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, path)
    try:
        py_compile.compile(str(path), doraise=True)
    except py_compile.PyCompileError as exc:
        err = exc.exc_value
        lineno = getattr(err, "lineno", None)
        text = (getattr(err, "text", None) or "").strip()
        msg = getattr(err, "msg", None) or str(err)
        where = f"line {lineno}" + (f" ({text!r})" if text else "") if lineno else "unknown line"
        return path, (
            f"Python heredoc body failed py_compile at {where}: {msg}. The command was not run; "
            f"fix the code and resend. The body was saved to {path}.")
    return path, None


def materialize_python_heredocs(
    command: str, *, scratch_dir: Path | None = None,
) -> tuple[str, str | None, str | None]:
    """Rewrite long Python stdin heredocs into a stdin redirect from a compiled scratch file.

    Returns ``(new_command, note or None, error or None)``. A heredoc is materialized only when
    it is over three lines, feeds ``python3 [-]`` its program, is terminated, and shell expansion
    cannot change its body: a quoted tag (``<<'EOF'``) or an unquoted body with no ``$``,
    backtick or backslash. ``python3 - <<'EOF' ... EOF`` then becomes
    ``python3 - < <scratch>/heredoc-<sha12>.py`` — identical stdin. Anything else is left
    unchanged for :func:`reject_python_heredoc` to judge. On a compile error the command must not
    run; ``error`` names the failing line.
    """
    if not command or "<<" not in command or not _PYTHON_WORD.search(command):
        return command, None, None
    lines = command.split("\n")
    out: list[str] = []
    notes: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        ops = list(_HEREDOC_OP.finditer(line))
        if not ops:
            if _BARE_HEREDOC_OP.search(line):  # an operator we cannot parse: stop rewriting
                out.extend(lines[i:])
                break
            out.append(line)
            i += 1
            continue
        if len(_BARE_HEREDOC_OP.findall(line)) != len(ops):
            out.extend(lines[i:])
            break
        # Consume every heredoc body opened on this line, in order.
        j = i + 1
        bodies: list[list[str]] = []
        for op in ops:
            strip_tabs, tag = bool(op.group("dash")), op.group("tag")
            body: list[str] = []
            while j < len(lines) and (lines[j].lstrip("\t") if strip_tabs else lines[j]) != tag:
                body.append(lines[j].lstrip("\t") if strip_tabs else lines[j])
                j += 1
            if j >= len(lines):  # unterminated: leave it to the block
                return command if not notes else "\n".join(out + lines[i:]), _join(notes), None
            bodies.append(body)
            j += 1
        op = _python_heredoc_op(line, ops)
        if op is not None and len(bodies[0]) > 3:
            text = "\n".join(bodies[0]) + "\n"
            if op.group("quote") or not any(ch in text for ch in "$`\\"):
                path, error = _write_and_compile(text, scratch_dir or _scratch_root())
                if error:
                    return command, None, error
                out.append(f"{line[:op.start()]}< {shlex.quote(str(path))}{line[op.end():]}")
                notes.append(
                    f"The {len(bodies[0])}-line Python heredoc ran from {path} via a stdin redirect "
                    "(py_compile passed); edit that file or write a new one instead of resending "
                    "the heredoc.")
                i = j
                continue
        out.extend(lines[i:j])
        i = j
    if not notes:
        return command, None, None
    return "\n".join(out), _join(notes), None


def _join(notes: list[str]) -> str | None:
    return " ".join(notes) if notes else None


def require_scratch_py_compile(command: str) -> str | None:
    """Compile every referenced scratch .py file before the shell can execute it."""
    if not command:
        return None
    from hermes_constants import get_hermes_home
    scratch_root = get_hermes_home() / "cache" / "scratch"
    for match in _PY_PATH.finditer(command):
        raw = match.group("path")
        expanded = os.path.expanduser(os.path.expandvars(raw))
        candidate = Path(expanded)
        try:
            resolved = candidate.resolve(strict=False)
            resolved.relative_to(scratch_root.resolve())
        except (OSError, ValueError):
            continue
        if not resolved.is_file():
            return f"Scratch Python script does not exist: {resolved}. Write it with write_file first."
        try:
            py_compile.compile(str(resolved), doraise=True)
        except py_compile.PyCompileError as exc:
            return f"Scratch Python script failed py_compile before execution: {resolved}: {exc.msg}"
    return None
