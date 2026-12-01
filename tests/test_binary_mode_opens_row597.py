"""Row 597: every ``os.open`` in ``src/`` asks for a binary descriptor, or is listed here with the reason it need not.

Windows opens a descriptor in TEXT mode unless ``O_BINARY`` is given: a raw ``os.write`` then writes each 0x0A as 0D 0A, and
``os.read`` turns 0D 0A into 0A and stops at a 0x1A byte. A file object (``os.fdopen(fd, "wb")``) sets the descriptor binary
itself, so the sites that write through one were exact (measured on Windows; tests/test_keyfile_binary_row597.py proves the key
files); the flag makes every site exact by construction, whatever a later edit writes through.
POSIX has no text mode, so no Linux test sees it happen; this guard reads the source instead.

An ``os.open`` (or the uninstall watcher's ``open_at``, inside ``uninstall._WATCHER_SRC``, which an AST walk of the module cannot
see) passes when its flags name ``O_BINARY``, directly or through a name or a helper call resolved in the same module, or open
a directory (``O_DIRECTORY``, ``DIR_FLAGS``/``DIRF``). Anything else is listed in :data:`ALLOWED` by ``path::function`` with
its reason; the list is zero-slack (an entry that no longer matches a site fails), so it only shrinks. ``os`` imported under
another name is followed.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

#: ``path::function`` -> why that open needs no O_BINARY. Keep it short; prefer adding the flag.
ALLOWED: dict[str, str] = {
    "src/backup/folder_backup.py::_write_manifest_atomically": "opens the parent DIRECTORY to fsync the rename; no bytes",
    "src/backup/folder_backup.py::_process_can_open": "opens os.devnull to test for free handles; no bytes",
}
#: The same, for the parts of ``src/safety/crypto_erase.py`` and the uninstall watcher that row 596 (lane D) fixes.
ALLOWED_ROW_596 = "row 596 (lane D) adds O_BINARY to the erase's and the watcher's opens"
#: Those sites by name, zero-slack both ways: a new non-binary open in either file fails, and each one row 596 fixes leaves here.
ROW_596_SITES = frozenset({
    "src/safety/crypto_erase.py::_corpus_open",
    "src/safety/crypto_erase.py::_drop_one_temp",
    "src/safety/crypto_erase.py::_hold",
    "src/safety/crypto_erase.py::_keyed_evidence_kept",
    "src/safety/crypto_erase.py::_leftover_open",
    "src/safety/crypto_erase.py::_open_and_unlink_plain_at",
    "src/safety/crypto_erase.py::_recovery_open",
    "src/safety/uninstall.py::_WATCHER_SRC::<module>",
    "src/safety/uninstall.py::_WATCHER_SRC::keep",
    "src/safety/uninstall.py::_WATCHER_SRC::open_at",
})

_EXEMPT_TOKENS = ("O_BINARY", "O_DIRECTORY", "DIR_FLAGS", "DIRF")


def _functions(tree: ast.AST) -> dict[ast.AST, str]:
    """Every node inside a function, mapped to the function's qualified name (``<module>`` outside one)."""
    owner: dict[ast.AST, str] = {}

    def walk(node: ast.AST, name: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                inner = child.name if name == "<module>" else f"{name}.{child.name}"
                owner[child] = inner
                walk(child, inner)
            else:
                owner[child] = name
                walk(child, name)

    walk(tree, "<module>")
    return owner


def _names_exempt(expr: ast.AST) -> bool:
    """Whether ``expr`` itself names O_BINARY or a directory flag: an attribute or name spelled so, or the string in a
    ``getattr(os, "O_BINARY", 0)``. Never through a docstring or comment (the AST has none), and never under ``~`` (a mask
    that takes the flag away)."""
    if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, ast.Invert):
        return False
    if isinstance(expr, ast.Attribute) and expr.attr in _EXEMPT_TOKENS:
        return True
    if isinstance(expr, ast.Name) and expr.id in _EXEMPT_TOKENS:
        return True
    if isinstance(expr, ast.Constant) and expr.value in _EXEMPT_TOKENS:
        return True
    return any(_names_exempt(c) for c in ast.iter_child_nodes(expr))


def _resolves_binary(expr: ast.AST, text: str, scopes: list[ast.AST], defs: dict[str, ast.AST], depth: int = 0) -> bool:
    """Whether the flags expression ``expr`` names O_BINARY or a directory, directly or through the names and helper calls
    it uses (assignments in the enclosing function or the module; what a helper returns). Flow-insensitive: a name counts when
    any assignment to it in scope resolves, so a later reassignment without the flag is not seen (a stated limit)."""
    if _names_exempt(expr):
        return True
    if depth > 4:
        return False
    for node in ast.walk(expr):
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Invert):
            continue
        if isinstance(node, ast.Name):
            for scope in scopes:
                body = scope.body if isinstance(scope, ast.Module) else [scope]  # the module's own statements, not its functions'
                for a in (n for top in body for n in (ast.walk(top) if not isinstance(scope, ast.Module) else [top])):
                    targets = []
                    if isinstance(a, ast.Assign):
                        targets = [t for t in a.targets if isinstance(t, ast.Name) and t.id == node.id]
                    elif isinstance(a, (ast.AugAssign, ast.AnnAssign)) and isinstance(a.target, ast.Name) and a.target.id == node.id:
                        targets = [a.target]
                    if targets and a.value is not None and _resolves_binary(a.value, text, scopes, defs, depth + 1):
                        return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in defs:
            helper = defs[node.func.id]
            returns = [r.value for r in ast.walk(helper) if isinstance(r, ast.Return) and r.value is not None]
            if returns and all(_resolves_binary(r, text, [helper, *scopes], defs, depth + 1) for r in returns):
                return True
    return False


def _flags_arg(call: ast.Call) -> ast.AST | None:
    if len(call.args) > 1:
        return call.args[1]
    return next((k.value for k in call.keywords if k.arg == "flags"), None)


def _opens_without_binary(text: str, where: str) -> list[str]:
    """``path::function`` of every os.open / open_at call in ``text`` whose flags do not resolve to O_BINARY or a directory."""
    tree = ast.parse(text)
    owner = _functions(tree)
    defs = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    parents: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            parents[child] = node
    names_of_os = {"os"} | {
        a.asname for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names if a.name == "os" and a.asname
    }
    out: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        is_os_open = (
            isinstance(f, ast.Attribute) and f.attr == "open" and isinstance(f.value, ast.Name) and f.value.id in names_of_os
        )
        is_open_at = isinstance(f, ast.Name) and f.id == "open_at"
        if not (is_os_open or is_open_at):
            continue
        flags = _flags_arg(node)
        if is_open_at and isinstance(flags, ast.Name) and flags.id == "flags":
            continue  # the watcher's helper passing its caller's flags on: the caller is checked
        scopes: list[ast.AST] = []
        up = parents.get(node)
        while up is not None:
            if isinstance(up, (ast.FunctionDef, ast.AsyncFunctionDef)):
                scopes.append(up)
            up = parents.get(up)
        scopes.append(tree)
        if flags is None or not _resolves_binary(flags, text, scopes, defs):
            out.append(f"{where}::{owner.get(node, '<module>')}")
    return sorted(set(out))


def _watcher_source() -> str:
    from src.safety import uninstall

    return uninstall._WATCHER_SRC


def _all_missing() -> list[str]:
    missing: list[str] = []
    for p in sorted(SRC.rglob("*.py")):
        rel = p.relative_to(ROOT).as_posix()
        missing += _opens_without_binary(p.read_text(encoding="utf-8"), rel)
    missing += _opens_without_binary(_watcher_source(), "src/safety/uninstall.py::_WATCHER_SRC")
    return missing


def _allowed(site: str) -> bool:
    return site in ALLOWED or site in ROW_596_SITES


def test_every_os_open_in_src_asks_for_a_binary_descriptor():
    bad = [s for s in _all_missing() if not _allowed(s)]
    assert not bad, (
        "these os.open calls give a TEXT-mode descriptor on Windows (each 0x0A written as 0D 0A, reads stop at 0x1A): add "
        f'getattr(os, "O_BINARY", 0) to their flags, or list them in ALLOWED with the reason: {bad}'
    )


def test_the_allowed_list_has_no_entry_left_over():
    missing = set(_all_missing())
    stale = sorted(k for k in ALLOWED if k not in missing)
    assert not stale, f"these ALLOWED entries match no open any more: remove them (the list only shrinks): {stale}"


def test_row_596s_sites_are_still_the_ones_it_names():
    """While row 596 has not landed, the erase's and the watcher's opens are allowed as one group; once none is left, this
    group (and this test) is removed, so the allowance cannot outlive the fix."""
    left = {s for s in _all_missing() if s in ROW_596_SITES}
    gone = sorted(ROW_596_SITES - left)
    assert not gone, f"these row-596 sites ask for O_BINARY now: remove them from ROW_596_SITES (and the group once empty): {gone}"


def test_the_guard_sees_what_it_must():
    """Negative space: the checker finds a bare open, a name assigned without O_BINARY and a helper without it, and passes
    the binary and directory forms."""
    src = (
        "import os\n"
        "def bad1(p): return os.open(p, os.O_WRONLY)\n"
        "def bad2(p):\n    flags = os.O_RDONLY\n    return os.open(p, flags)\n"
        "def _f(): return os.O_RDONLY\n"
        "def bad3(p): return os.open(p, _f())\n"
        "def ok1(p): return os.open(p, os.O_WRONLY | getattr(os, 'O_BINARY', 0))\n"
        "def ok2(p):\n    b = getattr(os, 'O_BINARY', 0)\n    flags = os.O_RDONLY | b\n    return os.open(p, flags)\n"
        "def ok3(p): return os.open(p, os.O_RDONLY | os.O_DIRECTORY)\n"
        "def _g(): return os.O_RDONLY | getattr(os, 'O_BINARY', 0)\n"
        "def ok4(p): return os.open(p, _g())\n"
        "def bad4(p): return os.open(p)\n"
        "def bad5(p):\n    import os as _o\n    return _o.open(p, _o.O_RDONLY)\n"
        "def _h():\n    \"\"\"never O_BINARY\"\"\"\n    return os.O_RDONLY  # O_BINARY\n"
        "def bad6(p): return os.open(p, _h())\n"
        "def bad7(p): return os.open(p, os.O_RDONLY & ~getattr(os, 'O_BINARY', 0))\n"
    )
    assert _opens_without_binary(src, "x.py") == [
        "x.py::bad1", "x.py::bad2", "x.py::bad3", "x.py::bad4", "x.py::bad5", "x.py::bad6", "x.py::bad7"
    ]
