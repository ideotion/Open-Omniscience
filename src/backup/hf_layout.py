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


# -- Row 607 (R899): what a restore may place in the model cache, by what the file IS --------------------------------
#: The bytes read from the start of a file to decide what it is.
HF_SNIFF_BYTES = 64 * 1024
#: Weight formats a loader may unpickle. A file under one of these names is refused unless its bytes are safetensors or
#: GGUF, whatever text it reads as (an old pickle protocol is plain ASCII).
_PICKLE_EXTS = frozenset({".bin", ".pt", ".pth", ".pkl", ".pickle", ".ckpt", ".joblib", ".npy", ".npz"})
#: Text a model repo can carry that some loaders RUN rather than read.
_CODE_EXTS = frozenset({".py", ".pyc", ".pyo", ".pyd", ".so", ".dll", ".dylib", ".exe", ".sh", ".bat", ".cmd", ".ps1"})
_SAFETENSORS_MAX_HEADER = 100 * 1024 * 1024

#: The fixed reason codes a refused model-cache file carries (the restore result lists each file with one).
HF_REFUSED_PICKLE = "pickle-format"
HF_REFUSED_CODE = "code"
HF_REFUSED_BINARY = "not-a-safe-format"


def _is_safetensors(head: bytes, size: int | None) -> bool:
    if len(head) < 10:
        return False
    n = int.from_bytes(head[:8], "little")
    if n < 2 or n > _SAFETENSORS_MAX_HEADER or (size is not None and n + 8 > size):
        return False
    return head[8:9] == b"{"


def _is_text(head: bytes, truncated: bool) -> bool:
    if b"\x00" in head:
        return False
    import codecs

    try:
        codecs.getincrementaldecoder("utf-8")("strict").decode(head, final=not truncated)
    except UnicodeDecodeError:
        return False
    return True


def hf_format_refusal(head: bytes, name: str, size: int | None = None) -> str | None:
    """Row 607 (R899): ``None`` when a model-cache file may be restored, else its reason code.

    Kept: safetensors and GGUF, told by their bytes whatever the file is called, and text (JSON, a tokenizer's
    vocabulary, a README, a ref). Refused: anything else, which includes every pickle-based weight format. Decided by
    content AND name: a pickle renamed ``config.json`` is not text and is refused for its bytes; a protocol-0 pickle
    is text, so a weight-file name (``.bin``, ``.pt`` ...) is refused unless its bytes are safetensors or GGUF; and a
    code file (``.py``) is refused though it is text, since a loader can run it. ``head`` is the file's first
    :data:`HF_SNIFF_BYTES` bytes (or all of it), ``size`` its full size when known."""
    if head[:4] == b"GGUF" or _is_safetensors(head, size):
        return None
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name.rsplit("/", 1)[-1] else ""
    if ext in _PICKLE_EXTS:
        return HF_REFUSED_PICKLE
    if ext in _CODE_EXTS:
        return HF_REFUSED_CODE
    truncated = size is None or size > len(head)
    if not _is_text(head, truncated):
        return HF_REFUSED_BINARY
    return None


def hf_file_refusal(path, name: str) -> str | None:  # noqa: ANN001 - a str or a Path
    """:func:`hf_format_refusal` for a file on disk (read once, its first :data:`HF_SNIFF_BYTES` bytes)."""
    import os

    with open(path, "rb") as fh:
        head = fh.read(HF_SNIFF_BYTES)
        size = os.fstat(fh.fileno()).st_size
    return hf_format_refusal(head, name, size)
