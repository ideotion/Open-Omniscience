"""Row 1382: what the map scripts run by hand settle before they open anything: which data folder, and whether the passphrase is right.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FOLDER. The installer and the first-launch step record a chosen data folder in ``oo.env``, which only ``scripts/launch.sh`` loads. A
script started from a terminal never saw it and wrote its map data into the default folder. Here the file is READ, never run: its
``export OO_DATA_DIR=`` line is taken as text, and so is ``DATABASE_URL``, which can place the library elsewhere. What the environment
gives always wins, and a line that says one of these in another way is refused, never passed over.

THE PASSPHRASE. ``osm.db`` is encrypted with the library's passphrase. A first read creates the file, so nothing used to notice a mistyped
one, and the app could then not open the file. The library itself is opened first, read-only, and a passphrase it refuses ends the run.
"""

from __future__ import annotations

import os
import re
import shlex
from pathlib import Path


class HandRunRefused(RuntimeError):
    """The run did not start; the message says what to do."""


def _recorded(text: str, name: str) -> str | None:
    """The value ``oo.env`` records for ``name`` (its last line wins, as it does for the shell); None when it records none."""
    value = None
    for line in text.splitlines():
        line = line.strip().removeprefix("export ").lstrip()
        if not line.startswith(f"{name}="):
            if not line.startswith("#") and re.search(rf"(?<![$\w{{]){name}\b", line):
                raise HandRunRefused(f"oo.env sets {name} in a line this script does not read; set {name} for this run")
            continue
        raw = line[len(name) + 1:]
        try:
            words = shlex.split(raw)
        except ValueError:
            words = []
        # Quoting only the shell itself can undo ($'...', a variable, a command) is refused rather than guessed at.
        live = re.sub(r"\\.|'[^']*'", "", raw)  # what the shell would still act on
        if len(words) != 1 or "$" in live or "`" in live:
            raise HandRunRefused(f"the {name} line of oo.env could not be read; set {name} for this run")
        value = words[0]
    return value


def use_the_apps_folder() -> str:
    """Point this process at the folder the app uses, and answer it as text. Call before anything opens a store."""
    from src.safety.data_location import env_file_path

    if not os.environ.get("OO_DATA_DIR"):
        try:
            text = env_file_path().read_text(encoding="utf-8")
        except FileNotFoundError:
            text = ""
        except (OSError, UnicodeError) as exc:
            raise HandRunRefused(f"oo.env could not be read ({type(exc).__name__}); set OO_DATA_DIR for this run") from None
        folder = _recorded(text, "OO_DATA_DIR")
        if folder:
            if not Path(folder).expanduser().is_dir():
                raise HandRunRefused(f"the data folder recorded in oo.env is not there now: {folder}")
            os.environ["OO_DATA_DIR"] = folder
            volume = _recorded(text, "OO_DATA_VOLUME_ID")
            if volume:  # the drive's own mark: a folder that lost its drive is refused by src/paths.py, never made again
                os.environ["OO_DATA_VOLUME_ID"] = volume
        if not os.environ.get("DATABASE_URL"):
            url = _recorded(text, "DATABASE_URL")
            if url:
                os.environ["DATABASE_URL"] = url
    url = os.environ.get("DATABASE_URL", "")
    file = url.removeprefix("sqlite:///")
    if file != url and file and not file.startswith(":") and not Path(file).is_absolute():
        # The launcher goes to the install folder before it starts the app, so that is where a relative path leads from.
        os.environ["DATABASE_URL"] = f"sqlite:///{env_file_path().parent / file}"
    from src.paths import data_dir

    return str(data_dir())


def refuse_a_wrong_passphrase() -> str | None:
    """Raise unless the passphrase of this run opens the library. Answers a line to print when there is no library to check it against."""
    from src.api.unlock import main_db_path
    from src.database.connect import (
        StoreHeldError,
        WrongPassphraseError,
        connect,
        get_passphrase,
        is_encrypted_file,
        plaintext_mode,
    )
    from src.paths import data_dir

    corpus = main_db_path() or data_dir() / "open_omniscience.db"  # DATABASE_URL can place it elsewhere
    encrypted = is_encrypted_file(corpus)
    if encrypted is None:
        try:
            there = corpus.stat().st_size > 0
        except FileNotFoundError:
            there = False
        except OSError:
            there = True
        if there:
            raise HandRunRefused("the library could not be read, so the passphrase could not be checked; nothing was written")
        if os.environ.get("DATABASE_URL"):
            raise HandRunRefused("DATABASE_URL names a library that is not there, so the passphrase could not be checked; nothing was written")
    if encrypted and plaintext_mode():
        raise HandRunRefused("the library is encrypted and OO_DB_PLAINTEXT is set, which would write the map data unencrypted beside it; unset OO_DB_PLAINTEXT and set OO_DB_PASSPHRASE for this run")
    if not get_passphrase():
        if plaintext_mode() or encrypted is False:
            return None
        raise HandRunRefused("the corpus is encrypted (or not created yet); set OO_DB_PASSPHRASE for this run")
    if encrypted is None:
        return None if plaintext_mode() else "no library in this folder yet: the map data will open only with this same passphrase"
    if encrypted is False:
        if plaintext_mode():
            return None  # the passphrase is not used: the map data is written unencrypted, as the library is
        raise HandRunRefused("the library is not encrypted, and the app could not open map data written with a passphrase; unset OO_DB_PASSPHRASE and set OO_DB_PLAINTEXT=1 for this run")
    try:
        connect(corpus, read_only=True).close()
    except StoreHeldError:
        raise HandRunRefused("the library is in use, so the passphrase could not be checked; close the app and run this again") from None
    except WrongPassphraseError:
        raise HandRunRefused("OO_DB_PASSPHRASE does not open the library; nothing was written") from None
    return None
