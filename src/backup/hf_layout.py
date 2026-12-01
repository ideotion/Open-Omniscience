"""The one shape a folder backup writes in its ``hf_models`` category (R777).

Kept in its own small module so the import scan (which stays crypto-free and import-light) and the
restore read the SAME rule: what the preview counts is what the restore places.
"""

from __future__ import annotations

#: R784: what a backup's ``hub/`` folder in its ``hf_models`` category stands for. Recorded in the
#: manifest of every backup that writes it: ``hub/`` is the Hugging Face hub cache folder ITSELF
#: (``HF_HUB_CACHE`` when set, whatever that folder is named), and a restore places it in the hub
#: cache folder of the computer it runs on. A backup made before this marker read
#: ``<parent of HF_HUB_CACHE>/hub``, so when that computer's cache folder was not named ``hub`` its
#: models are not in the backup at all; what it does hold still has the hub cache's own shape, so it
#: restores to the same place.
HF_LAYOUT = "hub-cache-1"


def hf_member_allowed(rel: str) -> bool:
    """Whether ``rel`` (relative to the ``hf_models`` category folder) has the one shape the backup
    writes there: ``hub/models--<repo>/refs/...`` or ``hub/models--<repo>/snapshots/...`` (see
    ``folder_backup.collect_hf_model_items``) (R777). A hidden name INSIDE a snapshot (a model repo's own
    ``.gitattributes``) is part of the model and stays inside the cache, so it is allowed there.

    The restore destination is the Hugging Face hub cache folder (R784), which ``HF_HUB_CACHE`` can
    point anywhere, a person's own home folder included; without this a backup carrying
    ``hf_models/hub/.bash_profile`` would have placed it there. Anything else in the folder is refused, counted and said, never placed."""
    parts = rel.split("/")
    if len(parts) < 4 or parts[0] != "hub" or not parts[1].startswith("models--") or parts[2] not in ("refs", "snapshots"):
        return False
    return all(x and x not in (".", "..") for x in parts)


def hf_live_rel(rel: str) -> str | None:
    """Where ``rel`` (relative to the ``hf_models`` category) goes inside the live hub cache folder
    (R784): the leading ``hub/`` is the cache folder itself, so it is dropped. ``None`` for anything
    outside the one shape :func:`hf_member_allowed` accepts -- never placed."""
    if not hf_member_allowed(rel):
        return None
    return rel.split("/", 1)[1]


# -- Row 607 (R899): what a restore may place in the model cache -------------------------------------------------------
# An ALLOW-list by name, each name with the content its loaders expect checked in full: no file is kept because of
# what its first bytes look like (a 4-byte magic or an 8-byte length can open a pickle just as well), and nothing is
# kept under a name this list does not know. Loaders pick files by name, so the name decides which check applies.

#: The reason codes a refused model-cache file carries (the restore result lists each file with one).
HF_REFUSED_PICKLE = "pickle-format"  # a weight-file name a loader may unpickle, or an index naming such a file
HF_REFUSED_CODE = "code"  # a file a loader may run
HF_REFUSED_BINARY = "not-a-safe-format"  # a name this list does not know, or content that is not what its name says
HF_REFUSED_NAME = "name"  # a name a system would change (a trailing dot or space, a stream suffix)
HF_REFUSED_UNREAD = "unread"  # it could not be read to be checked: never placed unchecked

_PICKLE_EXTS = frozenset({".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt", ".joblib", ".npy", ".npz", ".th", ".tar"})
_CODE_EXTS = frozenset({".py", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib", ".exe", ".sh", ".bat", ".cmd", ".ps1",
                        ".js", ".ipynb"})
#: YAML is left out: some loaders build objects from tags in it (``!new:``, ``!apply:``).
_TEXT_EXTS = frozenset({".txt", ".md", ".jinja"})
_TEXT_NAMES = frozenset({".gitattributes", "license", "notice", "readme", "copying"})  # exactly these names
_JSON_MAX = 64 * 1024 * 1024  # a real tokenizer.json is tens of MB
_TEXT_MAX = 64 * 1024 * 1024
_SAFETENSORS_MAX_HEADER = 64 * 1024 * 1024
_CHUNK = 1024 * 1024


def _ext(base: str) -> str:
    return "." + base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _read_all(fh, size: int, cap: int) -> bytes | None:  # noqa: ANN001
    if size > cap:
        return None
    return fh.read(size + 1)[:size + 1]


def _utf8_text(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


_PICKLE_CALLS = frozenset({"GLOBAL", "STACK_GLOBAL", "REDUCE", "INST", "OBJ", "NEWOBJ", "NEWOBJ_EX", "BUILD", "EXT1", "EXT2",
                           "EXT4"})


def _is_pickle_stream(data: bytes) -> bool:
    """Whether ``data`` begins with a complete pickle program that imports or calls something (read with
    :mod:`pickletools`, never run). A protocol-0 pickle is plain ASCII, so a text name alone would not refuse it; a
    README that happens to start ``1.`` is a complete pickle too, but one that calls nothing, so it is kept."""
    import io
    import pickletools

    calls = False
    try:
        for op, _arg, _pos in pickletools.genops(io.BytesIO(data)):
            if op.name in _PICKLE_CALLS:
                calls = True
            if op.name == "STOP":
                return calls
    except Exception:  # noqa: BLE001 - not a pickle program
        return False
    return False


def _safetensors_ok(fh, size: int) -> bool:  # noqa: ANN001
    """A whole safetensors file: the 8-byte header length, a JSON object header of exactly that length, and tensors whose
    byte ranges lie inside the file and reach its end."""
    import json

    first = fh.read(8)
    if len(first) < 8:
        return False
    n = int.from_bytes(first, "little")
    if n < 2 or n > _SAFETENSORS_MAX_HEADER or 8 + n > size:
        return False
    try:
        header = json.loads(fh.read(n).decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    if not isinstance(header, dict):
        return False
    end = 0
    for key, val in header.items():
        if key == "__metadata__":
            continue
        offs = val.get("data_offsets") if isinstance(val, dict) else None
        if (not isinstance(offs, list) or len(offs) != 2 or not all(isinstance(x, int) for x in offs)
                or not 0 <= offs[0] <= offs[1]):
            return False
        end = max(end, offs[1])
    return 8 + n + end == size


def _gguf_ok(fh) -> bool:  # noqa: ANN001
    head = fh.read(8)
    return len(head) == 8 and head[:4] == b"GGUF" and int.from_bytes(head[4:8], "little") in (1, 2, 3)


def hf_file_refusal(path, rel: str) -> str | None:  # noqa: ANN001 - a str or a Path
    """Row 607 (R899): ``None`` when the model-cache file at ``path`` (``rel`` inside the category, which names it) may
    be restored, else its reason code.

    Kept: ``*.safetensors`` that parse as a whole safetensors file; ``*.gguf`` with GGUF's magic and a known version;
    ``*.json`` that parse as JSON (an index's ``weight_map`` may name only ``*.safetensors`` files, since a loader
    reads every other shard it names with a pickle loader); and UTF-8 text under a text name (``.txt``, ``.md``,
    ``.jinja``, a file named exactly README, LICENSE, NOTICE or COPYING, ``.gitattributes``) that is not a pickle program; a ``refs/`` entry
    holds a 40-character commit hash and nothing else.
    Everything else is refused, whatever its bytes: pickle-based weights and code by name, and any name not on this
    list."""
    import json
    import os

    parts = rel.replace("\\", "/").split("/")
    base = parts[-1]
    if not base or base[-1] in ". " or ":" in base or any(ord(c) < 32 for c in base):
        return HF_REFUSED_NAME
    ext = _ext(base)
    if ext in _PICKLE_EXTS:
        return HF_REFUSED_PICKLE
    if ext in _CODE_EXTS:
        return HF_REFUSED_CODE
    in_refs = len(parts) == 4 and parts[2] == "refs"  # hub/models--<repo>/refs/<name>
    texty = ext in _TEXT_EXTS or base.lower() in _TEXT_NAMES or (in_refs and not ext)
    if ext not in (".safetensors", ".gguf", ".json") and not texty:
        return HF_REFUSED_BINARY
    try:
        with open(path, "rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if ext == ".safetensors":
                return None if _safetensors_ok(fh, size) else HF_REFUSED_BINARY
            if ext == ".gguf":
                return None if _gguf_ok(fh) else HF_REFUSED_BINARY
            data = _read_all(fh, size, _JSON_MAX if ext == ".json" else _TEXT_MAX)
    except OSError:
        return HF_REFUSED_UNREAD
    if data is None or len(data) != size:
        return HF_REFUSED_BINARY if data is None else HF_REFUSED_UNREAD  # too large to check, or changed while read
    text = _utf8_text(data)
    if text is None or _is_pickle_stream(data):
        return HF_REFUSED_BINARY
    if ext == ".json":
        try:
            doc = json.loads(text)
        except (ValueError, RecursionError):
            return HF_REFUSED_BINARY
        wm = doc.get("weight_map") if isinstance(doc, dict) else None
        if wm is not None and (
                not isinstance(wm, dict) or not all(isinstance(v, str) and v.endswith(".safetensors") for v in wm.values())):
            return HF_REFUSED_PICKLE
    if in_refs and not ext:
        # A ref names the snapshot folder a loader opens: only a commit hash, never a path (``../``) elsewhere.
        import re

        if re.fullmatch(r"[0-9a-f]{40}", text.strip()) is None:
            return HF_REFUSED_BINARY
    return None
