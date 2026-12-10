"""Keep the injected bridge's own names out of reach of the game's store.

``init python`` code runs with the game's store as its globals, so a bare
``id(node)`` in the bridge finds a game's ``define id = Character("Id")``
before the builtin, and a game's ``default types = [...]`` replaces the
``types`` module the bridge imported. Rewriting the bridge source at
injection time binds each builtin and each top-level import to a private
``_rfb_`` name, which no game defines, while the source stays plain Python.
The builtin aliases are set on the ``builtins`` module, so they still resolve
while ``renpy.reload_script()`` has the store wiped.

Ren'Py itself rebinds some builtins in the store (``renpy.minstore``, the
same from 8.0 to 8.6): revertable ``list``, ``dict``, ``set``, ``object``,
``range``, and ``sorted``, and its own ``eval``, ``str``, ``open``, ``print``,
and ``input``. The bridge keeps using those as it always has (its ``eval``
returns revertable containers that ``_renforge_jsonable`` expects;
``builtins.list`` where it needs the plain type).
"""

from __future__ import annotations

import ast
import builtins
import io
import re
import tokenize

PREFIX = "_rfb_"

_RENPY_STORE_NAMES = frozenset({"list", "dict", "set", "object", "range", "sorted",
                                "eval", "str", "open", "print", "input"})
_CONSTANTS = frozenset({"True", "False", "None", "Ellipsis", "NotImplemented"})
GUARDED_BUILTINS = frozenset(
    name for name in dir(builtins)
    if not name.startswith("_") and name not in _CONSTANTS and name not in _RENPY_STORE_NAMES
)
_TOP_IMPORT = re.compile(r"^    import (\w+)\s*(?:#.*)?$")
_TOP_IMPORT_AS = re.compile(r"^    import [\w.]+ as (\w+)\s*(?:#.*)?$")
_HEADER = re.compile(r"^init(?: -?\d+)? python:\s*$")
_SIMPLE_STATEMENT = re.compile(r"^    (?:import |from |[A-Za-z_][\w.]* = )")


def _refuse_unguardable(body: str) -> None:
    """Raise ``ValueError`` for code the token rewrite cannot keep correct.

    A binding of a guarded builtin name (an assignment, parameter, ``def``,
    ``class``, import alias, loop or ``except`` target) would have its reads
    rewritten to the builtin. Python 3.12 tokenizes inside f-strings and 3.11
    does not, so an f-string would make the output depend on the host.
    """
    # The block is indented four spaces; Ren'Py allows comment lines at column 0.
    tree = ast.parse("".join(line[4:] if line.startswith("    ") else line
                             for line in body.splitlines(keepends=True)))
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            raise ValueError("line %d: guarded blocks use %% formatting, not f-strings" % node.lineno)
        bound: list[str] = []
        if isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound.append(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.append(node.name)
        elif isinstance(node, ast.arg):
            bound.append(node.arg)
        elif isinstance(node, ast.alias):
            bound.append(node.asname or node.name.split(".", 1)[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.append(node.name)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            bound.extend(node.names)
        for name in bound:
            if name in GUARDED_BUILTINS:
                raise ValueError("line %d: %r binds a guarded builtin name" % (getattr(node, "lineno", 0), name))


def guard_block(source: str, *, imports: bool = True) -> str:
    """Rewrite one ``init python:`` block so builtins and its imports are private.

    Line numbers are unchanged: the alias bindings replace the first comment
    line of the block. A name is rewritten only where it is read; attribute
    names, keyword arguments, and definitions keep their spelling. A block
    that binds a guarded builtin name, or uses an f-string, is refused
    (``ValueError``), so the output is the same on every host Python.
    """
    lines = source.splitlines(keepends=True)
    if not lines or not _HEADER.match(lines[0]):
        raise ValueError("expected a block that starts with 'init python:'")
    _refuse_unguardable("".join(lines[1:]))
    modules = {m.group(1) for line in lines[1:] if (m := _TOP_IMPORT.match(line))} if imports else set()
    # `import hmac as _hmac`: the alias is the store name, so it is the one renamed.
    alias_rows = {
        row: m.group(1)
        for row, line in enumerate(lines[1:], start=2)
        if imports and (m := _TOP_IMPORT_AS.match(line))
    }
    modules |= set(alias_rows.values())
    guarded = GUARDED_BUILTINS | modules

    tokens = [t for t in tokenize.generate_tokens(io.StringIO(source).readline)
              if t.type not in (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT,
                                tokenize.INDENT, tokenize.DEDENT)]
    edits: list[tuple[int, int, int, str]] = []
    used: set[str] = set()
    for index, token in enumerate(tokens):
        if token.type != tokenize.NAME or token.string not in guarded:
            continue
        before = tokens[index - 1].string if index else ""
        after = tokens[index + 1].string if index + 1 < len(tokens) else ""
        row, col = token.start
        if before == "import" and token.string in modules and after != "as":
            # `import json` binds the private name instead.
            edits.append((row, col, token.end[1], f"{token.string} as {PREFIX}{token.string}"))
            continue
        if before == "as" and alias_rows.get(row) == token.string:
            edits.append((row, col, token.end[1], PREFIX + token.string))
            continue
        if before in (".", "def", "class", "from", "import", "as") or after == "=":
            continue
        used.add(token.string)
        edits.append((row, col, token.end[1], PREFIX + token.string))

    for row, start, end, text in sorted(edits, reverse=True):
        line = lines[row - 1]
        lines[row - 1] = line[:start] + text + line[end:]

    builtin_names = sorted(used - modules)
    if builtin_names:
        # The aliases live on the builtins module, not in the store: a global
        # the store lacks falls back to builtins, and renpy.reload_script()
        # wipes the store under threads that outlive it (the bridge listener).
        binding = "import builtins as _rfb_b; " + "; ".join(
            f"_rfb_b.{PREFIX}{name} = _rfb_b.{name}" for name in builtin_names)
        for index in range(1, len(lines)):
            stripped = lines[index].strip()
            if stripped.startswith("#"):
                lines[index] = f"    {binding}  {stripped}\n"
                break
            if _SIMPLE_STATEMENT.match(lines[index]):
                lines[index] = f"    {binding}; {lines[index].lstrip()}"
                break
            if stripped:
                raise ValueError("the block must open with a comment or a simple statement")
    return "".join(lines)


def guard_rpy(text: str, *, imports: bool = True) -> str:
    """Guard every store ``init python:`` block of a script; nothing else changes.

    ``init python in <store>`` blocks run in their own namespace, which game
    variables do not reach, so they are left alone, as are screens. With
    ``imports=False`` top-level imports stay store names, for scripts whose
    other blocks and screens use them.
    """
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    index = 0
    while index < len(lines):
        if not _HEADER.match(lines[index]):
            out.append(lines[index])
            index += 1
            continue
        end = index + 1
        while end < len(lines) and (not lines[end].strip() or lines[end][:1] in (" ", "\t", "#")):
            end += 1
        out.append(guard_block("".join(lines[index:end]), imports=imports))
        index = end
    return "".join(out)
