"""
R809, run on import by src/api/main.py BEFORE anything there opens the data folder: ``open-omniscience panic`` with the
marked data drive not there (or another drive at its place) is a FAILURE said as one, with exit status 2. Without it, the
database import in main.py (src/database/session.py reads the data folder at import) raises DataVolumeMissing and the erase
ends in a traceback.

Row 388 (R813 follow-up): the erase still runs, here, without the database module, on what the app keeps OUTSIDE the drive (a
columnar store or a database that an override puts elsewhere, with their key files); its erase leaves out every store on the
drive (src/safety/crypto_erase.py, R809). Asked first unless ``--yes``, like the erase in main.py. The exit status stays 2: the
drive's own data was not erased. A drive plugged in while the question waits is left whole (``off_drive_only``: the operator
agreed to erase only what is outside it), and another program holding a store outside the drive is said, as in main.py.
Any import of this module with ``panic`` as the first argument runs it, as before; the program name is not checked, since a
packaged launcher may name itself otherwise and must still reach the erase.

Row 1392: a temporary session (``--ephemeral``) is started here too, for the same reason: the imports that follow would make the person's own data folder and log file.
Only where this process IS the app's program (:func:`_is_the_program`); any other start of one reaches ``main()``, which starts it the same way, later.

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

#: The CLI's own words (English, like the rest of the CLI). The sentences after "ERASE FAILED: " are the panic page's, as Plan
#: passed them: S1 for a drive not there, S5 (R812 (a)) for one that is there and cannot be identified.
ON_THE_DRIVE = ("The stores and keys the app keeps on the data drive were not erased: connect the right drive and run the erase "
                "again.")
NOTHING_OUTSIDE = "Nothing the app keeps outside the data drive was found to erase."
ASK = ("The data drive is not there or could not be identified, so only what the app keeps outside it can be erased now. "
       "Erase that, with the app's log files outside the data drive? It cannot be undone. Type 'wipe' to confirm: ")


def drive_failure_for_panic(argv: list[str]) -> str | None:
    """``argv`` (without the program name) asks for the panic erase and the marked data drive is not there or cannot be
    identified: the sentence to print, else None. The erase's own rule (src/safety/crypto_erase.py _drive_state)."""
    if argv[:1] != ["panic"]:
        return None
    try:
        from src.safety import crypto_erase, data_volume

        folder = data_volume.configured_folder()
        state = crypto_erase._drive_state(folder) if folder is not None else "unwatched"
    except Exception:  # noqa: BLE001 - not knowing whether the drive is there is a drive that cannot be identified
        state = "unidentified"
    if state == "absent":
        return crypto_erase._DRIVE_ABSENT_SENTENCE
    if state == "unidentified":
        return "The data drive could not be identified. Nothing on it was checked or erased. The data on that drive still exists."
    return None


def drive_absent_for_panic(argv: list[str]) -> bool:
    return drive_failure_for_panic(argv) is not None


HELD = ("THE ERASE MAY BE INCOMPLETE: another program had a store outside the data drive open during the erase, and it may have "
        "written that store's key material back to the disk. Close that program or restart the computer.")
UNKNOWN = ("The erase could not check whether another program had a store outside the data drive open. If one did, the erase "
           "may be incomplete: close such a program or restart the computer.")
RETURNED = ("The data drive is there now, so nothing on it was erased: you agreed only to erase what is outside it. Run the "
            "erase again to erase the drive.")
PLAINTEXT = ("If a store outside the data drive was not encrypted, no key was destroyed: old pages of it may remain on that disk "
             "after the overwrite and delete. Full-disk encryption is the remedy.")


BOTH = "--both"
#: Handed to each erase :func:`_erase_of_two` starts: the other folder is said by the one that asked.
ONE_OF_BOTH = "--one-of-both"


def _identity(folder: Path) -> tuple[int, int] | None:
    """The folder a name leads to now; None when there is none."""
    try:
        st = folder.stat()
    except OSError:
        return None
    return st.st_dev, st.st_ino


def _erase_of_two(argv: list[str], settled) -> int:
    """This install has two data folders, the one it records and its default one: ask which to erase, or erase both when ``--both``
    says so. Only these two are ever offered. Returns the exit status: 0 only when both were erased."""
    import os
    import subprocess

    from src.launch_env import inside
    from src.safety.crypto_erase import first_page_only_notice
    from src.safety.data_scope import in_use_not_there, named_places, named_places_left

    folders = {"1": settled.recorded, "2": settled.default}
    print("This install has two data folders:")
    print(f"  1  {folders['1']}  (recorded in {settled.file})")
    print(f"  2  {folders['2']}  (the default folder)")
    # One inside the other: an erase of the outer one takes the inner one with it, so the outer one is never offered alone.
    outer = "2" if inside(folders["1"], folders["2"]) else "1" if inside(folders["2"], folders["1"]) else None
    inner = {"1": "2", "2": "1", None: None}[outer]
    if outer:
        print(f"Folder {inner} is inside folder {outer}, so folder {outer} is not offered alone.")
    named = named_places()
    were = {which: _identity(folder) for which, folder in folders.items()}
    chosen = ["1", "2"]
    if BOTH not in argv:
        answer = ""
        if sys.stdin is not None and sys.stdin.isatty():
            if (rest := first_page_only_notice()):
                print(rest)  # row 610: before the question
            offered = f"{inner} or 'both'" if outer else "1, 2 or 'both'"
            try:
                answer = input(f"Which one should be erased, with the app's log files? It cannot be undone. Type {offered}: ")
            except (EOFError, KeyboardInterrupt, UnicodeDecodeError):
                answer = ""
        answer = answer.strip().lower()
        if answer == "both":
            pass
        elif answer in folders and answer != outer:
            chosen = [answer]
        else:
            print("ERASE FAILED: nothing was erased, because no folder was chosen. Run this in a terminal and choose, or add "
                  f"{BOTH} to erase both without a question.")
            return 2
    if outer and inner and len(chosen) == 2:
        chosen = [inner, outer]
    # One process for each folder: an erase closes its folder to the process that ran it.
    base_env = {k: v for k, v in os.environ.items() if k not in settled.taken}  # read again by each, with its own folder
    base_env.pop("OO_DATA_VOLUME_ID", None)
    not_there = in_use_not_there([folders[which] for which in chosen])  # once, before the first erase takes what is there
    # They run where this one runs, so a relative place in the environment is the same file for them; -P keeps that folder off their
    # import path, where the app's own is put instead.
    base_env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(Path(__file__).resolve().parents[2]), base_env.get("PYTHONPATH"))))
    worst = 0
    for done, which in enumerate(chosen):
        folder = folders[which]
        if _identity(folder) != were[which] and not (done and outer):
            print(f"ERASE FAILED: {folder} is not the folder it was when this erase started, so nothing in it was erased.")
            worst = max(worst, 2)
            continue
        print(f"Erasing {folder}", flush=True)
        args = [sys.executable, "-P", "-m", "src.api.main", "panic", "--yes", ONE_OF_BOTH]
        try:
            code = abs(subprocess.run(args, env={**base_env, "OO_DATA_DIR": str(folder)}).returncode)
        except KeyboardInterrupt:
            print(f"ERASE FAILED: stopped during the erase of {folder}: it may be partly erased.")
            for later in chosen[done + 1:]:
                print(f"Nothing in {folders[later]} was erased.")
            return 2
        except OSError as exc:
            print(f"ERASE FAILED: the erase of {folder} could not be started ({type(exc).__name__}).")
            code = 2
        if code:
            print(f"THE ERASE IS NOT COMPLETE: {folder} was not fully erased (see above).")
        worst = max(worst, code)
    if len(chosen) == 1:
        kept = folders["2" if chosen[0] == "1" else "1"]
        print(f"THE ERASE IS NOT COMPLETE: you chose one folder. The library of this install in the other one was left: {kept}")
        worst = max(worst, 3)
    for line in not_there:
        print("THE ERASE IS NOT COMPLETE: " + line)
        worst = max(worst, 3)
    if (others := named_places_left(named, [folders[which] for which in chosen])):
        print(f"THE ERASE IS NOT COMPLETE: {settled.file} also names {', '.join(others)}, and this erase did not reach it.")
        worst = max(worst, 3)
    return worst


def _refuse_unknown_folder(argv: list[str]) -> None:
    """The terminal's erase, or a start of the app, on an install whose data folder is not known: said and stopped here, before
    anything opens a folder. An erase never picks one of two by itself: it asks, or is told with ``--both``."""
    import os

    from src import launch_env, paths
    from src.safety.data_scope import owned_names

    settled = paths.LAUNCH
    if argv[:1] == ["panic"] and BOTH in argv and settled.recorded and settled.default and owned_names(settled.default) != [] \
            and not launch_env.same_folder(settled.recorded, settled.default):
        named = os.environ.get("OO_DATA_DIR")
        if named and not any(launch_env.same_folder(named, f) for f in (settled.recorded, settled.default)):
            print(f"ERASE FAILED: nothing was erased. OO_DATA_DIR names {named}, which is neither of the two data folders of this "
                  f"install ({settled.recorded} and {settled.default}). Unset it, or run this without {BOTH}.")
            sys.exit(2)
        sys.exit(_erase_of_two(argv, settled))
    why = launch_env.refusal(settled)
    if why is None:
        return
    if argv[:1] == ["panic"] and settled.state == "two-libraries":
        sys.exit(_erase_of_two(argv, settled))
    if argv[:1] == ["panic"]:
        print("ERASE FAILED: nothing was erased. " + why)
        sys.exit(2)
    prog = Path(sys.argv[0]).name if sys.argv else ""
    own = prog.startswith("open-omniscience") or "src.api.main" in getattr(sys, "orig_argv", [])
    if own and settled.state == "unreadable":
        print(why, file=sys.stderr)
        sys.exit(2)


#: Whether the data folder was there before anything here opened it: main.py's own import makes a missing one.
target_was_there = True


def precheck(argv: list[str]) -> None:
    global target_was_there
    _refuse_unknown_folder(argv)
    if argv[:1] == ["panic"]:
        from src.paths import data_dir_path

        target_was_there = data_dir_path().is_dir()
    sentence = drive_failure_for_panic(argv)
    if sentence is None:
        return
    print("ERASE FAILED: " + sentence)
    if "--yes" not in argv and "-y" not in argv:
        from src.safety.crypto_erase import first_page_only_notice

        notice = first_page_only_notice()  # row 610: the stores outside the drive, said before the question
        if notice:
            print(notice)
        try:
            answer = input(ASK)
        except (EOFError, KeyboardInterrupt, UnicodeDecodeError):
            answer = ""
        if answer.strip().lower() != "wipe":
            print("Aborted. Nothing was erased.")
            print(ON_THE_DRIVE)
            sys.exit(2)
    try:
        from src.safety import crypto_erase, panic_wipe

        # off_drive_only: a drive plugged in while the question waited is left whole (the operator agreed to the rest only).
        crypto_erase.plain_rewrite_notice = lambda: print(crypto_erase.plain_notice_now, flush=True)  # R818 (a)
        report = panic_wipe(confirm=True, off_drive_only=True)
    except (Exception, KeyboardInterrupt) as exc:  # noqa: BLE001 - said, never a traceback (a Ctrl-C during the erase too)
        print(f"The erase of what the app keeps outside the data drive did not finish ({type(exc).__name__}): it may be partly "
              "erased.")
        print(ON_THE_DRIVE)
        sys.exit(2)
    returned = bool(report.get("drive_returned"))
    if returned:
        print(RETURNED)
    else:
        found = crypto_erase._drive_failure_sentence(report)
        if found and found != sentence:  # the erase read the drive again and found it otherwise: its reading is the one said
            print("ERASE FAILED: " + found)
    # row 1238: the log folder is said when it held anything (it is outside the data drive); an empty one is "nothing outside"
    logs_line = crypto_erase.audit_logs_sentence(report)
    if report.get("files_seen") or report.get("plaintext_store") or report.get("separate_stores"):
        print(f"Files erased outside the data drive: {report['files_wiped']} of {report['files_seen']}.")
    elif not logs_line:
        print(NOTHING_OUTSIDE)
    if logs_line:
        print(logs_line)  # row 1238: the log folder has its own line, outside the counts above
    if report.get("corpus_encryption") in crypto_erase.CORPUS_ENCRYPTION:
        print(crypto_erase.CORPUS_ENCRYPTION[report["corpus_encryption"]])  # R819 (4): only for a main database it reached
    for line in crypto_erase.plaintext_store_sentences(report):  # R815 (2): apart from the count above, never in it
        print(line)
    for line in crypto_erase.separate_store_sentences(report):  # row 1610
        print(line)
    if report.get("plaintext_store"):
        print(crypto_erase._plain_sentence(report.get("encrypted_corpus")))  # R815 (3) / R819: plaintext, or not determined
    elif report.get("files_seen") and report.get("encrypted_corpus") is not True:
        print(PLAINTEXT)  # the store's salt is the guarantee only when it is encrypted; otherwise its pages outlive the delete
    holder = report.get("other_holder", "unknown")
    if holder == "held":
        print(HELD)
    elif holder != "none":
        print(UNKNOWN)
    if report.get("unlisted_folders"):
        print(f"THE ERASE MAY BE INCOMPLETE: it could not list {report['unlisted_folders']} of the folders it was to erase, so it "
              "could not check the files in them.")
    if report.get("mounts_left"):
        # Row 1326: mounted inside the data folder from another place: not removed, and named.
        print("THE ERASE MAY BE INCOMPLETE: these are mounted inside the data folder from another place, so they were not "
              "removed, and only files known by the app's own names were erased in them: " + ", ".join(ascii(p) for p in report["mounts_left"][:20])
              + (f" and {len(report['mounts_left']) - 20} more" if len(report["mounts_left"]) > 20 else ""))
    if report.get("after_erase_failures"):
        print("The erase completed; these steps after it failed: " + ", ".join(report["after_erase_failures"]))
    if not returned:
        print(ON_THE_DRIVE)
    sys.exit(2)


def _is_the_program() -> bool:
    """``python -m src.api.main`` or the installed command, and not a test, a tool or a server that imports the app."""
    spec = getattr(sys.modules.get("__main__"), "__spec__", None)
    name = os.path.basename(sys.argv[0] if sys.argv else "").lower()
    return getattr(spec, "name", None) == "src.api.main" or name in ("open-omniscience", "open-omniscience.exe", "open-omniscience-script.py")


def temporary_session(argv: list[str]) -> None:
    rest = [a for a in argv if a != "--ephemeral"]
    if rest not in ([], ["serve"]) or not ("--ephemeral" in argv or os.environ.get("OO_EPHEMERAL") == "1") or not _is_the_program():
        return
    from src.safety import ephemeral

    ephemeral.run(rest)
    sys.exit(0)


def server_of_a_temporary_session() -> None:
    """The server such a session started, before anything here makes a folder: it holds the session's folder, or ends when that is gone."""
    if os.environ.get("OO_EPHEMERAL_ROOT") and _is_the_program():
        from src.safety import ephemeral

        ephemeral.hold_the_session()


precheck(sys.argv[1:])
temporary_session(sys.argv[1:])
server_of_a_temporary_session()
