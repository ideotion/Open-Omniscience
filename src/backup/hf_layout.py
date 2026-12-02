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
#: Row 616: Python's JSON parser costs memory per VALUE, not per byte (64 MB of ``{},{},...`` took about 1.6 GB to
#: check). A JSON document (a ``.json`` file, a safetensors header) weighing more than this, as ``_json_value_bound``
#: weighs it, is refused unparsed. Worst check measured at the cap: about 500 MB, and about 750 MB when one long string
#: also holds a character above U+FFFF (Python then keeps the text at 4 bytes a character; ``_JSON_MAX`` bounds that
#: part). Real files weigh by their vocabulary, not their bytes (indentation adds bytes, never weight): a 262,144-entry
#: tokenizer (Gemma 3's, the largest common vocabulary) with twice as many merges stored as pairs, unindented, weighs
#: 2.6 M; a 900,000-entry Unigram vocabulary 3.6 M; a 100,000-tensor index about 0.3 M.
_JSON_MAX_VALUES = 5_000_000
_TEXT_MAX = 16 * 1024 * 1024  # a real vocab.txt or merges.txt is about 1 MB
_SAFETENSORS_MAX_HEADER = 64 * 1024 * 1024
_CHUNK = 1024 * 1024


def _ext(base: str) -> str:
    return "." + base.rsplit(".", 1)[-1].lower() if "." in base else ""


def _read_all(fh, size: int, cap: int) -> bytes | None:  # noqa: ANN001
    if size > cap:
        return None
    return fh.read(size + 1)[:size + 1]


def _json_value_bound(data: bytes) -> int:
    """The weight of the JSON document ``data``, an upper bound on what parsing it costs: every value but the first
    follows a ``,`` or a ``:`` or opens with ``[`` or ``{``, and a list costs about twice a plain value, an object
    about four times (measured: a one-key object and its key cost about 370 bytes, three delimiters). Counted in C over
    the bytes, before anything is parsed; characters inside strings only make it larger, never smaller."""
    return data.count(b",") + data.count(b":") + 2 * data.count(b"[") + 4 * data.count(b"{") + 1


def _json_small_enough(data: bytes) -> bool:
    """Row 616: whether ``data`` may be handed to the JSON parser at all (see ``_JSON_MAX_VALUES``)."""
    return _json_value_bound(data) <= _JSON_MAX_VALUES


def _utf8_text(data: bytes) -> str | None:
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


#: The opcodes that import or look up something callable. Nothing in a pickle can call anything unless one of these
#: ran first (REDUCE, BUILD, OBJ and NEWOBJ only call what one of them put on the stack), so a load that never reaches
#: one runs no code; text that happens to start with ``R`` (REDUCE on an empty stack) is not refused for it.
_PICKLE_SOURCES = frozenset({"GLOBAL", "INST", "STACK_GLOBAL", "EXT1", "EXT2", "EXT4"})


_STRTOL0 = __import__("re").compile(rb"[ \t\n\v\f\r]*[+-]?(0[xX][0-9a-fA-F]+|0[0-7]*|[1-9][0-9]*)")
#: Real text stops parsing as pickle opcodes within a few bytes; a file that keeps parsing this long is refused unread.
_PICKLE_SCAN_OPS = 4096


def _int_base0(line: bytes, long: bool) -> bool:
    """Whether the unpickler would accept ``line`` (an ``I``/``L`` argument): it reads it with ``int(x, 0)``, which
    takes ``0x``/``0o``/``0b`` and underscores that :mod:`pickletools` refuses."""
    s = line[:-1] if long and line.endswith(b"L") else line
    if not long and s in (b"00", b"01"):
        return True
    # The C unpickler tries ``strtol(s, &end, 0)`` first for INT, which also takes a leading-zero octal (``012``),
    # leading white space and a sign; only when that fails does it fall back to Python's base-0 parse.
    if not long and _STRTOL0.fullmatch(s):
        return True
    try:
        int(s, 0)
    except ValueError:
        return False
    return True


def _is_pickle_stream(data: bytes) -> bool:
    """Whether a pickle loader reading ``data`` from its first byte -- once, or again and again as a loader that reads
    several pickles in a row does -- would reach an opcode that imports something callable (read, never run).

    Each opcode is read as the unpickler reads it, not as :mod:`pickletools` does (an ``I``/``L`` argument the
    unpickler takes in base 0 would stop :func:`pickletools.genops` early); a global's names must be importable
    names, since anything else stops the load before it runs. Text that keeps parsing as opcodes past
    ``_PICKLE_SCAN_OPS`` is treated as a pickle: no real text does."""
    import io
    import pickletools

    code2op = {op.code: op for op in pickletools.opcodes}
    ident = _ident_re()
    stream = io.BytesIO(data)
    ops = 0
    while stream.tell() < len(data):
        while True:  # one pickle
            c = stream.read(1)
            if not c:
                return False
            op = code2op.get(c.decode("latin-1"))
            if op is None:
                return False
            ops += 1
            if ops > _PICKLE_SCAN_OPS:
                return True
            if op.name in ("INT", "LONG"):
                line = stream.readline()
                if not line.endswith(b"\n") or not _int_base0(line[:-1], op.name == "LONG"):
                    return False
                continue
            if op.name in ("GLOBAL", "INST"):
                mod, name = stream.readline(), stream.readline()
                return bool(mod.endswith(b"\n") and name.endswith(b"\n") and ident.fullmatch(mod[:-1])
                            and ident.fullmatch(name[:-1]))
            if op.name in _PICKLE_SOURCES:
                return True
            if op.arg is not None:
                try:
                    op.arg.reader(stream)
                except Exception:  # noqa: BLE001 - the loader stops here too
                    return False
            if op.name == "STOP":
                break
    return False


def _ident_re():  # noqa: ANN202
    import re

    return re.compile(rb"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*")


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
    raw = fh.read(n)
    if not _json_small_enough(raw):
        return False  # row 616: the header is JSON too, and is never parsed past the value cap
    try:
        header = json.loads(raw.decode("utf-8"))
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


#: Keys whose value names another file or folder a loader then opens (``vocab_file``, ``base_model_name_or_path``,
#: ``cache_dir`` ...). ``_name_or_path`` is left out: it records where the model was saved and loaders overwrite it.
_PATH_KEY_SUFFIXES = ("_file", "_path", "_dir", "name_or_path")
#: Of those, the keys whose value a loader opens as a file or model, where ``org/name`` would be ANOTHER repository.
#: ``name_or_path`` and ``_name_or_path`` are left out: they record where a model was saved (``meta-llama/...`` in
#: most tokenizer_config.json files) and loaders overwrite them on load, so refusing them would leave common models out.
_REPO_KEY_SUFFIXES = ("_file", "_path", "_dir", "base_model_name_or_path")
_DIFFUSERS_LIBRARIES = frozenset({"diffusers", "transformers"})


def _plain_rel(v: str) -> bool:
    """A relative path that stays inside the folder it is read from: no root, drive, home, ``..`` or backslash."""
    if not v or v.startswith(("/", "~")) or "\\" in v or ":" in v:
        return False
    return all(x not in ("", ".", "..") for x in v.split("/"))


def _json_redirect_refusal(base: str, doc) -> str | None:  # noqa: ANN001
    """Row 607: JSON that is inert by itself but makes a loader run code or open a file outside the model's folder.

    * ``modules.json`` (sentence-transformers) names, per module, a class to import and a folder to load it from:
      only ``sentence_transformers.`` classes and relative folders inside the model are kept, since any other class
      is imported and its own ``load`` (``joblib``, ``torch.load`` ...) is called on that folder.
    * ``auto_map`` / ``custom_pipeline`` naming code in another repository (``org/repo--module.Class``).
    * ``model_index.json`` naming a library other than diffusers or transformers.
    * A path-valued key (see ``_PATH_KEY_SUFFIXES``) holding an absolute path or one that climbs out (``..``)."""
    if base == "modules.json":
        if not isinstance(doc, list):
            return HF_REFUSED_CODE
        for m in doc:
            if not isinstance(m, dict):
                return HF_REFUSED_CODE
            typ, path = m.get("type"), m.get("path", "")
            if not isinstance(typ, str) or not typ.startswith("sentence_transformers."):
                return HF_REFUSED_CODE
            if not isinstance(path, str) or (path and not _plain_rel(path)):
                return HF_REFUSED_CODE
    if base == "model_index.json" and isinstance(doc, dict):
        for v in doc.values():
            if isinstance(v, list) and v and v[0] is not None and v[0] not in _DIFFUSERS_LIBRARIES:
                return HF_REFUSED_CODE
    stack = [doc]
    while stack:
        node = stack.pop()
        if isinstance(node, list):
            stack.extend(node)
            continue
        if not isinstance(node, dict):
            continue
        for k, v in node.items():
            if k in ("auto_map", "custom_pipeline"):
                vals = v.values() if isinstance(v, dict) else (v if isinstance(v, list) else [v])
                flat: list = []
                for x in vals:
                    flat.extend(x if isinstance(x, list) else [x])
                if any(not isinstance(x, (str, type(None))) or (isinstance(x, str) and ("--" in x or "/" in x)) for x in flat):
                    return HF_REFUSED_CODE
            elif (isinstance(k, str) and k != "_name_or_path" and k.endswith(_PATH_KEY_SUFFIXES) and isinstance(v, str)
                  and v and not _plain_rel(v) and ("/" in v or "\\" in v or v.startswith("~") or ":" in v or v == "..")):
                return HF_REFUSED_BINARY
            elif (isinstance(k, str) and k.endswith(_REPO_KEY_SUFFIXES) and isinstance(v, str) and "/" in v
                  and (k == "base_model_name_or_path" or not k.endswith("name_or_path"))):
                # A file, folder or base model named as ``org/name`` is another repository (or a folder off the
                # model's own): a loader would open it from the cache or fetch it. These keys name a file of the
                # model itself, so a slash never belongs in them.
                return HF_REFUSED_BINARY
            stack.append(v)
    return None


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
    if ext == ".json" and not _json_small_enough(data):
        return HF_REFUSED_BINARY  # row 616: heavier than any real model file; refused before it is even decoded
    text = _utf8_text(data)
    if text is None or _is_pickle_stream(data):
        return HF_REFUSED_BINARY
    if ext == ".json":
        del data  # the text is what is parsed: the bytes are not kept beside the parsed document
        try:
            doc = json.loads(text)
        except (ValueError, RecursionError):
            return HF_REFUSED_BINARY
        wm = doc.get("weight_map") if isinstance(doc, dict) else None
        if wm is not None and (
                not isinstance(wm, dict) or not all(isinstance(v, str) and v.endswith(".safetensors") for v in wm.values())):
            return HF_REFUSED_PICKLE
        if wm is not None and not all(_plain_rel(v) for v in wm.values()):
            return HF_REFUSED_BINARY
        why = _json_redirect_refusal(base.lower(), doc)
        if why is not None:
            return why
    if in_refs and not ext:
        # A ref names the snapshot folder a loader opens: only a commit hash, never a path (``../``) elsewhere.
        import re

        if re.fullmatch(r"[0-9a-f]{40}", text.strip()) is None:
            return HF_REFUSED_BINARY
    return None


# -- Row 612 (R903(2)): a model a restore left files out of never reads as cached ---------------------------------------
# The restore records, in the model's own folder of the live cache, which of its files it left out and why. The record's
# name is not one the backup writes or a restore places (hf_member_allowed refuses it), so it never travels between
# computers; loaders read snapshots/ and refs/ and never this file. The cache check reads it back: a listed file that is
# still not on the disk keeps the model incomplete, and once a download has put every listed file there the model reads
# as complete again with no step of its own.

#: The record's name inside ``<hub cache>/models--<org>--<name>/``.
HF_INCOMPLETE_NAME = ".oo-restore-incomplete.json"
HF_CORRUPT = "checksum"  # its bytes did not match the backup's recorded checksum
HF_MISSING = "missing"  # a file the model's own index names is not in the snapshot
HF_NOT_RESTORED = "not-restored"  # the restore meant to place it and did not (stopped, refused, or never reached)
HF_RECORD_UNREADABLE = "record-unreadable"  # the record is there but cannot be read: never read as complete
#: Placed by a restore, then found holding other bytes when it was read again from its live name.
HF_CHANGED_AFTER_PLACING = "changed-after-placing"
#: Placed by a restore (it matched the recorded checksum before it took its name), but it could not be read again.
HF_NOT_READ_BACK = "not-read-back"
#: Written for each file a restore means to place, before it places the model's first file; dropped at the end of that
#: restore for the files it placed (read again where a checksum was recorded) or found placed during its copy. A restore
#: that is killed in between leaves it, so a placed file nobody read again keeps the model incomplete.
HF_NOT_YET_VERIFIED = "not-yet-verified"
#: Reasons kept in the record even while the file is on the disk: the file there is not one a restore verified, so its
#: presence does not complete the model. A download of the model (``hf_clear_record``) removes them with the record.
_KEPT_WHEN_ON_DISK = frozenset({HF_CHANGED_AFTER_PLACING, HF_NOT_READ_BACK, HF_NOT_YET_VERIFIED})
_RECORD_MAX = 4 * 1024 * 1024
#: A real sharded model names tens to hundreds of shards; an index naming more is a gap in itself, never walked.
_INDEX_SHARDS_MAX = 10000
HF_INDEX_TOO_LARGE = "index-too-large"
#: Row 616: an index that is there but cannot be read (a link to a missing blob, not JSON, no ``weight_map`` table): the
#: shards it would name are unknown, so the model is never read as complete.
HF_INDEX_UNREADABLE = "index-unreadable"
_INDEX_MAX = 64 * 1024 * 1024


def _read_record(repo_root) -> list[dict] | None:  # noqa: ANN001
    """The entries of a repo's record (``[]`` when there is none), or ``None`` when it is there but unreadable."""
    import json
    import os

    p = _inside(repo_root, HF_INCOMPLETE_NAME)
    if p is None:
        return None
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    import stat as _stat

    if not _stat.S_ISREG(st.st_mode) or st.st_size > _RECORD_MAX:
        return None
    try:
        with open(p, "rb") as fh:
            raw = fh.read(_RECORD_MAX + 1)
        if not _json_small_enough(raw):
            return None  # row 616: never parsed; an unreadable record keeps the model incomplete
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None
    files = doc.get("files") if isinstance(doc, dict) else None
    if not isinstance(files, list):
        return None
    out = []
    for e in files:
        if isinstance(e, dict) and isinstance(e.get("rel"), str) and isinstance(e.get("why"), str):
            out.append({"rel": e["rel"], "why": e["why"]})
    return out


def _on_disk(repo_root, rel: str) -> bool:  # noqa: ANN001
    import os

    parts = rel.split("/")
    if not parts or any(x in ("", ".", "..") for x in parts):
        return False
    p = _inside(repo_root, *parts)
    return p is not None and os.path.isfile(p)


def _inside(base, *parts: str) -> str | None:  # noqa: ANN001
    """``base`` joined with ``parts``, or ``None`` when the result is not strictly inside ``base``. The callers already
    refuse ``..`` and empty parts; this is the same rule said where the path is built."""
    import os

    root = os.path.normpath(str(base))
    full = os.path.normpath(os.path.join(root, *parts))
    return full if full.startswith(root + os.sep) else None


def record_hf_left_out(cache_root, left_out: list[tuple[str, str]], *, create: bool = False,  # noqa: ANN001
                       done: list[str] | tuple[str, ...] = ()) -> int:
    """Row 612: add ``left_out`` (``(rel inside the hf_models category, reason code)``) to each model's record in the
    live cache at ``cache_root``; an entry listed twice keeps its first reason. Entries whose file is now on the disk
    are dropped (except the reasons in ``_KEPT_WHEN_ON_DISK``), and a record left with none is removed.

    :data:`HF_NOT_YET_VERIFIED` is judged apart. A NEW entry with it is never written for a file already on the disk (it
    was there before this restore placed anything) or named in ``done``; an entry with it already in the record stays
    while its file is on the disk, until a restore names that file in ``done`` (the files it placed, or found placed
    during its copy).

    A restore calls this twice: BEFORE it places anything, with every model file it means to place (``create``: the
    model's folder is made if missing, so a restore that stops or dies part-way leaves each file it never reached
    recorded), and AFTER, with the files it left out and why followed by the same plan again (each placed or already
    present file then drops out). Only a real folder (never a link) gets a record. A record already there that cannot
    be read is never overwritten: it keeps the model incomplete. Returns how many model folders could not be recorded
    (each is logged by the caller)."""
    import contextlib
    import json
    import os
    import secrets
    import stat as _stat

    by_repo: dict[str, list[dict]] = {}
    for rel, why in left_out:
        live = hf_live_rel(rel)
        if live is None:
            continue
        repo, inner = live.split("/", 1)
        by_repo.setdefault(repo, []).append({"rel": inner, "why": why})
    done_by_repo: dict[str, set[str]] = {}
    for rel in done:
        live = hf_live_rel(rel)
        if live is not None:
            repo, inner = live.split("/", 1)
            done_by_repo.setdefault(repo, set()).add(inner)
            by_repo.setdefault(repo, [])
    failed = 0
    for repo, new in sorted(by_repo.items()):
        root = _inside(cache_root, repo)
        if root is None:  # hf_live_rel never gives one, but a record is only ever written inside the cache
            failed += 1
            continue
        try:
            if create:
                os.makedirs(root, exist_ok=True)
            if not _stat.S_ISDIR(os.lstat(root).st_mode):
                failed += create
                continue
        except OSError:
            failed += create
            continue
        old = _read_record(root)
        if old is None:  # unreadable: left as it is, so the model stays incomplete rather than losing what it listed
            failed += 1
            continue
        seen: set[str] = set()
        keep: list[dict] = []
        finished = done_by_repo.get(repo, set())
        for e in new:
            if e["rel"] in seen:
                continue
            on = _on_disk(root, e["rel"])
            if e["why"] == HF_NOT_YET_VERIFIED and (on or e["rel"] in finished):
                continue  # never written for a file already there; an older entry for it is judged below
            if on and e["why"] not in _KEPT_WHEN_ON_DISK:
                continue
            seen.add(e["rel"])
            keep.append(e)
        for e in old:
            if e["rel"] in seen or (e["why"] == HF_NOT_YET_VERIFIED and e["rel"] in finished):
                continue
            if e["why"] not in _KEPT_WHEN_ON_DISK and _on_disk(root, e["rel"]):
                continue
            seen.add(e["rel"])
            keep.append(e)
        dst_or_none = _inside(root, HF_INCOMPLETE_NAME)
        if dst_or_none is None:
            failed += 1
            continue
        dst = dst_or_none
        tmp = dst + f".{secrets.token_hex(8)}.tmp"
        made = False
        try:
            if not keep:
                try:
                    if _stat.S_ISREG(os.lstat(dst).st_mode):
                        os.unlink(dst)
                except FileNotFoundError:
                    pass
                continue
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o644)
            made = True
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"files": keep}, fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, dst)
        except OSError:
            failed += 1
            if made:  # only the file this call created: never one that was there before
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
    return failed


def hf_record_gaps(repo_root) -> list[dict]:  # noqa: ANN001
    """Row 612: every file a model's record lists that is still not on the disk (or, for a reason in
    ``_KEPT_WHEN_ON_DISK``, that is on it but was not verified there), whatever revision it belongs to
    (refs included), as ``[{"file", "why"}]``; a file under ``snapshots/<revision>/`` is named by its path inside the
    revision. An unreadable record is one gap. Any gap keeps the model incomplete: a config the restore left out
    takes a revision out of the configs a check would look at, so the record is read for the whole model."""
    rec = _read_record(repo_root)
    if rec is None:
        return [{"file": HF_INCOMPLETE_NAME, "why": HF_RECORD_UNREADABLE}]
    gaps: list[dict] = []
    seen: set[str] = set()
    for e in rec:
        if e["rel"] in seen or (e["why"] not in _KEPT_WHEN_ON_DISK and _on_disk(repo_root, e["rel"])):
            continue
        seen.add(e["rel"])
        parts = e["rel"].split("/", 2)
        shown = parts[2] if len(parts) == 3 and parts[0] == "snapshots" else e["rel"]
        gaps.append({"file": shown.encode("utf-8", "surrogateescape").decode("utf-8", "replace"), "why": e["why"]})
    return gaps


def hf_clear_record(repo_root, revision: str | None = None) -> None:  # noqa: ANN001
    """Row 612: a download has just laid the model down from the hub, so its restore record is removed whole (a
    record that cannot be read included: this is the one way out of it).

    Row 618: given the ``revision`` the download fetched, the record goes whole only when ``refs/main`` names that
    revision (the server starts with no revision, so it opens what ``refs/main`` names). Otherwise, as after a download
    pinned to a commit, which leaves ``refs/main`` where it was, only that revision's entries go: the rest may be what
    the revision the server opens is missing, and a record that cannot be read stays."""
    import contextlib
    import json
    import os
    import secrets
    import stat as _stat

    dst = _inside(repo_root, HF_INCOMPLETE_NAME)
    if dst is None:
        return
    if revision is not None:
        if not revision or "/" in revision or "\\" in revision or revision in (".", ".."):
            return
        head = ""
        main_ref = _inside(repo_root, "refs", "main")
        if main_ref is not None:
            with contextlib.suppress(OSError, UnicodeDecodeError), open(main_ref, encoding="ascii") as fh:
                head = fh.read(256).strip()
        if head != revision:
            old = _read_record(repo_root)
            if old is None:
                return
            # Another revision's entry goes when its file is on this computer, except for the reasons that mean
            # "on it, but not verified there": a download of a different revision verified nothing of those.
            keep = [
                e for e in old
                if not e["rel"].startswith(f"snapshots/{revision}/")
                and (e["why"] in _KEPT_WHEN_ON_DISK or not _on_disk(repo_root, e["rel"]))
            ]
            if keep:
                if keep == old:
                    return
                tmp = dst + f".{secrets.token_hex(8)}.tmp"
                made = False
                try:
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0), 0o644)
                    made = True
                    with os.fdopen(fd, "w", encoding="utf-8") as out:
                        json.dump({"files": keep}, out, sort_keys=True)
                        out.flush()
                        os.fsync(out.fileno())
                    os.replace(tmp, dst)
                except OSError as exc:
                    # The old record stays (the model reads incomplete, the safe side). Only the record's own name and
                    # the error's class are logged: never the exception's text or the model's folder.
                    import logging

                    logging.getLogger(__name__).warning(
                        "model cache record %s: could not be rewritten after a download, so it was kept (%s)",
                        HF_INCOMPLETE_NAME, type(exc).__name__,
                    )
                    if made:
                        with contextlib.suppress(OSError):
                            os.unlink(tmp)
                return
    try:
        if _stat.S_ISREG(os.lstat(dst).st_mode):
            os.unlink(dst)
    except OSError:
        pass


def hf_revision_gaps(repo_root, rev_dir) -> list[dict]:  # noqa: ANN001
    """Row 612: the shards a ``*.safetensors.index.json`` in snapshot revision ``rev_dir`` names that are not there, as
    ``[{"file", "why": "missing"}]`` (``file`` relative to the revision). ``repo_root`` is the model's folder; what a
    restore left out is :func:`hf_record_gaps`' answer."""
    import json
    import os
    import stat as _stat

    gaps: list[dict] = []
    seen: set[str] = set()
    for dirpath, _dirs, names in os.walk(str(rev_dir)):
        for name in names:
            if not name.endswith(".safetensors.index.json"):
                continue
            here = os.path.relpath(dirpath, str(rev_dir)).replace(os.sep, "/")
            base = "" if here == "." else here + "/"
            try:
                p = os.path.join(dirpath, name)
                st = os.stat(p)  # a snapshot entry is a link into blobs/, so the file it names is what is judged
                if not _stat.S_ISREG(st.st_mode):
                    gaps.append({"file": base + name, "why": HF_INDEX_UNREADABLE})
                    continue
                if st.st_size > _INDEX_MAX:
                    raw = None
                else:
                    with open(p, "rb") as fh:
                        raw = fh.read(_INDEX_MAX + 1)
                if raw is None or len(raw) > _INDEX_MAX or not _json_small_enough(raw):
                    # Row 616: an index too large to read is a gap, never a model read as complete; never parsed.
                    gaps.append({"file": base + name, "why": HF_INDEX_TOO_LARGE})
                    continue
                wm = json.loads(raw.decode("utf-8")).get("weight_map")
            except (OSError, UnicodeDecodeError, ValueError, RecursionError, AttributeError):
                gaps.append({"file": base + name, "why": HF_INDEX_UNREADABLE})  # row 616: never read as complete
                continue
            if not isinstance(wm, dict):
                gaps.append({"file": base + name, "why": HF_INDEX_UNREADABLE})
                continue
            shards = {v for v in wm.values() if isinstance(v, str)}
            if len(shards) > _INDEX_SHARDS_MAX:
                gaps.append({"file": base + name, "why": HF_INDEX_TOO_LARGE})
                continue
            for shard in sorted(shards):
                f = base + shard
                if f in seen:
                    continue
                if not _on_disk(rev_dir, f):
                    seen.add(f)
                    gaps.append({"file": f, "why": HF_MISSING})
    # A name from a foreign drive may not be valid text: shown with a replacement character, never a failure to send.
    for g in gaps:
        g["file"] = g["file"].encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return gaps
