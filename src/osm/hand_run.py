"""Row 1382: what the map scripts run by hand settle before they open anything: which data folder, and whether the passphrase is right.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

THE FOLDER. ``src/paths.py`` settles it, for the app and for these scripts alike, from the environment or from what ``oo.env`` records
(``src/launch_env.py`` holds the rules). A script that writes goes on only where that answer is certain: a record nobody can read, two
libraries, or a recorded folder that is not there end the run.

THE PASSPHRASE. ``osm.db`` is encrypted with the library's passphrase. A first read creates the file, so nothing used to notice a mistyped
one, and the app could then not open the file. The library itself is opened first, read-only, and a passphrase it refuses ends the run.
"""

from __future__ import annotations

import os
from pathlib import Path


class HandRunRefused(RuntimeError):
    """The run did not start; the message says what to do."""


def use_the_apps_folder() -> str:
    """The folder the app uses, as text. Raises when the app itself would not know it, or would open another library than the recorded one.
    Call before anything opens a store."""
    from src import launch_env, paths
    from src.monitoring.secret_scrub import record_text

    settled = paths.LAUNCH
    why = launch_env.refusal(settled) if not os.environ.get("OO_DATA_DIR") else None
    if why:
        raise HandRunRefused(why)
    if settled.state == "inherited":
        raise HandRunRefused("this run was started by another program of the app, which does not say which data folder it uses; set OO_DATA_DIR for this run")
    if settled.state == "recorded" and settled.recorded is not None and not settled.recorded.is_dir():
        raise HandRunRefused(f"the data folder recorded in oo.env is not there now: {settled.recorded}")
    url = os.environ.get("DATABASE_URL", "")
    file = url.removeprefix("sqlite:///")
    if file != url and file and not file.startswith(":") and not Path(file).is_absolute():
        # The launcher goes to the install folder before it starts the app, so that is where a relative path leads from.
        os.environ["DATABASE_URL"] = f"sqlite:///{paths.repo_root() / file}"
    try:
        return str(paths.data_dir())
    except OSError as exc:
        raise HandRunRefused(record_text(exc)) from None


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
