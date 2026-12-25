"""Every surface that destroys, stops or overrides stored state is either guarded or accounted for, found by what it DOES (audit 0.5.0 follow-on to the gesture gate; coordinator ruling 2026-10-26).

Open Omniscience - Global Intelligence Platform for Investigative Journalism
Copyright (C) 2026 Ideotion. GPL-3.0-or-later.

``test_oo_on_helper_allowlist.py`` finds a destructive ALLOWLISTED name by the verbs inside it. That net has
three holes, and this file closes them the same way (by reading, not by trusting a name):

* the UI's functions are found by the REQUEST they make (a DELETE, or a POST/PUT to a route with a verb in it),
  so ``toggleAiCoordinator`` and ``mbRun`` (a press cancels a running job; no verb in either name) and
  ``deleteCustomPrompt`` (a one-click delete reached from a plain ``onclick``, never from an allowlisted
  binding) cannot hide behind a harmless-sounding name;
* the SERVER's routes are found from the source of every router file, by method and by the verbs in the path or
  the handler's name, and each either takes a ``confirm`` field or sits in a table that says why not;
* the ORM relationships that cascade a delete are listed, because a plain ``DELETE /api/sources/7`` erased every
  article the source had collected and carried no confirmation of its own.

A new destructive route, a new destructive function or a new cascade fails here and is named; the way out is to
guard it or to add a line to a table below with the reason, which a reviewer then reads.

What none of this sees (stated limits): a cascade made by the DATABASE (``ForeignKey(..., ondelete="CASCADE")``, live
because the session turns ``foreign_keys`` on) rather than by an ORM relationship; a ``confirm`` parameter that exists
but is not enforced (the two new routes have behavioural refusal tests, the older ones were read by hand); a request
made through a helper with a variable URL under a name with no verb; and a trusted click that is not intent.

Row 748 adds a second reading for ONE removal the verb finder cannot see: a route with no verb in its name or path that
can start a folder restore, whose sweep removes old temporary files (R950). Such a route is found by the restore entry
point its handler names, and listed in ``_REACHES_RESTORE`` with what it can remove. Stated limit: only the restore is
read this way; a route with no verb that reaches another removal through other code is still not seen.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from tests.js_source_helper import _function_span
from tests.trusted_click_table import TRUSTED_CLICK_ONLY

_ROOT = Path(__file__).resolve().parent.parent
_STATIC = _ROOT / "src" / "static"
_API = _ROOT / "src" / "api"

# The words that destroy, stop, hide or override something, plus the words a ROUTE adds (a restore or a merge is
# additive today, and listed so the day it stops being additive it is read again).
_VERBS = frozenset(
    {
        "delete", "remove", "reset", "disable", "cancel", "exclude", "clear", "erase", "wipe", "purge", "uninstall", "shutdown",
        "panic", "secure", "pause", "stop", "hide", "revert", "discard", "dismiss", "decline", "restore", "prune", "vacuum",
        "merge", "split", "quarantine", "encrypt", "drop", "forget", "undo",
    }
)


def _words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", text)}


# --------------------------------------------------------------------------------------------------------------- #
# The server: every non-GET route with a destructive verb (or any DELETE), read from the routers' own source.
# --------------------------------------------------------------------------------------------------------------- #

def _refuses_by_default(node: ast.expr | None) -> bool:
    """``confirm: bool = False``, ``Query(False, ...)`` or ``Field(default=False, ...)``; a missing default counts as required."""
    if node is None:
        return True  # no default: the caller has to send it
    if isinstance(node, ast.Call) and node.args:
        return _refuses_by_default(node.args[0])
    if isinstance(node, ast.Call):
        return any(k.arg == "default" and _refuses_by_default(k.value) for k in node.keywords)
    return isinstance(node, ast.Constant) and node.value is False


def _destructive_routes() -> dict[str, tuple[str, str, bool]]:
    """``{module.handler: (METHOD, path, takes_confirm)}`` for every destructive route in ``src/api``."""
    found: dict[str, tuple[str, str, bool]] = {}
    for path in sorted(_API.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        classes = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)}
        module = path.stem if path.parent == _API else f"{path.parent.name}.{path.stem}"
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for dec in fn.decorator_list:
                if not (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr in {"post", "put", "patch", "delete", "api_route"}
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id in {"router", "app"}
                ):
                    continue
                method = dec.func.attr.upper()
                if method == "API_ROUTE":  # @router.api_route(path, methods=[...]): any non-GET method counts
                    listed = next((k.value for k in dec.keywords if k.arg == "methods"), None)
                    names = {str(getattr(e, "value", "")).upper() for e in getattr(listed, "elts", [])}
                    if not names - {"GET", "HEAD", "OPTIONS"}:
                        continue
                    method = "DELETE" if "DELETE" in names else "POST"
                route = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else "?"
                if method != "DELETE" and not (_VERBS & (_words(fn.name) | _words(str(route)))):
                    continue
                positional = fn.args.args
                defaults = [None] * (len(positional) - len(fn.args.defaults)) + list(fn.args.defaults)
                params = list(zip(positional, defaults, strict=True)) + list(
                    zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True)
                )
                # a guard is a parameter named confirm whose default REFUSES: False, Query(False) or Field(default=False)
                confirm = any(a.arg == "confirm" and _refuses_by_default(d) for a, d in params)
                for a, _ in params:  # a request body model with such a field
                    model = classes.get(ast.unparse(a.annotation)) if a.annotation else None
                    if model and any(
                        isinstance(x, ast.AnnAssign)
                        and ast.unparse(x.target) == "confirm"
                        and _refuses_by_default(x.value)
                        for x in model.body
                    ):
                        confirm = True
                found[f"{module}.{fn.name}"] = (method, str(route), confirm)
    return found


_JOB_CONTROL = (
    "stops, pauses or cancels running work: nothing the person stored is removed (a cancelled job may discard its OWN "
    "partial output), and the work can be started again"
)
_REVERSIBLE = "a reversible edit: the paired route puts it back (named in the entry), and nothing is erased"
_ADDITIVE = "adds or merges only: it never overwrites or removes a stored row"
_ADDITIVE_OWN_TEMPS = (
    "adds files only: it never overwrites or removes a stored row or a file that is there. Since row 731 (R950) it is no "
    "longer purely additive: it removes old temporary files with the app's own .oopart ending (regular files, older than "
    "24 hours) in the folders it copies into, under the restore lock; read src/backup/folder_backup.py's rule block "
    "before widening that"
)
_DECISION = (
    "records the person's decision on ONE machine-made suggestion: the row stays with its new status, nothing is "
    "removed, and the suggestion is simply not offered again"
)
_DERIVED = "removes or rewrites DERIVED data that is rebuilt from what is stored (an index, a finished run's status list, unreferenced rows)"
_FILES = (
    "deletes a public file the app fetched (a dump, a map extract, a model) that can be fetched again, though a newer copy "
    "is not always byte-identical; the UI asks first"
)
_OWN_LISTS = (
    "empties a whole list the person built or decided (pinned cards, search history, imported annotations, dismissals, "
    "one restore's pending alternates); the UI asks first; a server-side confirm for this class is the proposal in "
    "audit-0.5.0/inputs/open-items.md (A-023/A-024 addendum 3)"
)
_ONE_RECORD = (
    "deletes ONE record of the person's own making (no cascade into collected data); the UI asks first; a server-side "
    "confirm for this class is the proposal in audit-0.5.0/inputs/open-items.md (A-023/A-024 addendum 3)"
)

_CONFIRMED_BY_ADDRESS = (
    "the emergency wipe under an address of its own, which IS the confirmation: the page asks both questions before it calls it, and it takes no body so that a press "
    "still counts when its page closes at once (row 1491); same Origin and action-token checks as the wipe that takes confirm"
)

_EXEMPT_GROUPS: dict[str, tuple[str, ...]] = {
    _CONFIRMED_BY_ADDRESS: ("safety.panic_confirmed_route",),
    _JOB_CONTROL: (
        "ai.ai_detect_language_cancel", "backup_v2.import_queue_stop", "backup_v2.reindex_backlog_resume_cancel",
        "backup_v2.volume_backup_cancel", "backup_v2.volume_backup_pause", "bulletin.narration_stop",
        "backup_v2.export_job_cancel", "backup_v2.export_job_pause",  # R701: the one export job (the dialog confirms its cancel)
        "diagnostics.ai_check.ai_check_cancel", "diagnostics.ai_coordinator.ai_coordinator_cancel",
        "diagnostics.corpus.card_audit_cancel", "diagnostics.discovery.discover_world_cancel",
        "diagnostics.keyword_triage.keyword_triage_cancel", "diagnostics.model_bench.model_bench_cancel",
        "diagnostics.p0.p0_validation_cancel", "diagnostics.perception.perception_extract_cancel",
        "diagnostics.release_run.release_run_cancel", "diagnostics.source_tags.source_tags_cancel",
        "geo.osm_download_pause", "jobs.cancel_job_route", "llm.bulk_queue_cancel", "llm.llm_pull_cancel", "llm.ollama_stop", "llm.vllm_install_cancel",
        "llm.vllm_stop", "quarantine.quarantine_action", "scheduler.scheduler_stop_route",
        "source_management.qualify_sources_bulk_cancel", "system.unattended_stop", "wiki.dumps_index_cancel",
        "wiki.dumps_pause",
    ),
    _ADDITIVE: (
        "backup_v2.legacy_restore", "backup_v2.volume_backup_restore",
        "briefing.restore_card", "diagnostics.qualification_merge.source_qualification_merge",
        "signals.signals_record_dismiss_reason",
    ),
    _ADDITIVE_OWN_TEMPS: ("backup_v2.folder_backup_restore",),
    _DECISION: (
        "source_management.dismiss_feed_proposal",  # R852: a dismissed feed proposal is kept, never re-proposed
        "source_management.dismiss_pending_deletion",  # R856 (2): only the prompt goes; the intent, the articles and the counts stay
        "system.floor_cleared_dismiss",  # R1034: marks the one-time notice read; the record and its CSV stay
        "system.adopted_settings_dismiss",  # R1188: marks the one-time notice read; no setting is touched
        "database.earlier_copies_dismiss",  # R1042: marks the "removed at this start" notice read; no file or record is touched
        "database.sample_checks_stop",  # row 1085 (R1055): stops a background confirmation after its chunk; every mark not confirmed stays
    ),
    _REVERSIBLE: (
        "article_dates.reset",  # puts one date tag back to candidate; confirm and reject set it again (the Agenda's Undo)
        "briefing.dismiss_card",  # briefing.restore_card
        "insights.exclude_term",  # the exclusion list is editable and a hidden keyword keeps its mentions
        "insights.family_merge", "insights.family_split", "insights.family_override_clear",  # each other
        "insights.remove_keyword_tag",  # POST /keyword-tags
        "insights.remove_supergroup_member",  # POST /supergroups/{id}/members
        "ingestion.newsletter_attach_undo",  # it IS the paired route of the automatic attach; only rows that attach marked move
        "integrity.revert_all", "integrity.revert_collapse",  # POST /collapse/apply
        "law.remove_law_document",  # only stops tracking (watched=False); POST /documents re-activates it
        "quarantine.quarantine_host_pair_confirm", "quarantine.quarantine_host_pair_unconfirm",  # each other
        "source_management.batch_disable_groups", "source_management.batch_disable_sources",  # /batch/enable
        "source_management.batch_remove_tags",  # /batch/tags/add
        "source_management.admission_undo",  # reverses one automatic admission; the audit row stays
        "source_management.disable_unmanaged_language_sources",  # sources stay and can be re-enabled
        "source_management.dismiss_source_candidate",  # the row stays with status "dismissed"
        "source_management.overlay_revert",  # POST /overlay/adopt
        "source_management.remove_source_from_groups", "source_management.remove_sources_from_group",  # /groups/{id}/sources
        # row 1021 (R1062): asking writes a marker only ({"v":1}, consent required); its own ``cancel`` withdraws it, and nothing is
        # encrypted until the next start asks for the passphrase twice
        "unlock.encrypt_at_next_start",
        "unlock.keep_what_the_wipe_left",  # row 1358: removes only the file that asks "finish the wipe?"; what is left stays, and a wipe can be started again
        "unlock.encrypt_at_start_skip",  # row 1021: removes only that request; the library is unchanged and Settings can ask again
    ),
    _DERIVED: (
        "backup_v2.import_queue_clear", "database.vacuum", "llm.bulk_queue_clear_finished", "insights.insights_prune_keywords", "wiki.dumps_index_clear",
    ),
    _FILES: ("geo.osm_download_delete", "llm.llm_remove", "wiki.dumps_delete"),
    _OWN_LISTS: (
        "annotations.remove_author", "backup_v2.alternates_discard_batch", "briefing.clear_dismissed", "briefing.draft_clear",
        "search_advanced.clear_history",
    ),
    _ONE_RECORD: (
        "ai.delete_custom_prompt", "annotations.remove_mine", "briefing.draft_remove", "bulletin.remove_edition",
        "events.feed_remove_user", "insights.delete_supergroup", "markets.delete_rule", "source_management.delete_group",
        "source_management.delete_metadata", "stats.delete_stat_subscription", "watches.delete_watch",
    ),
}
_EXEMPT = {name: reason for reason, names in _EXEMPT_GROUPS.items() for name in names}

#: The routes that take a ``confirm`` field TODAY are found, not listed. These are pinned by name because each
#: cascades into collected data (an ORM ``delete-orphan``) or hides it in bulk, which is what makes a bare request dangerous.
_CASCADE_DELETERS = {"source_management.delete_source", "wiki.delete_page", "quarantine.quarantine_start"}


def test_every_destructive_route_confirms_or_says_why_not() -> None:
    routes = _destructive_routes()
    assert len(routes) >= 91, f"the route finder saw only {len(routes)} destructive routes: it has stopped finding them"
    unaccounted = sorted(n for n, (_, _, confirm) in routes.items() if not confirm and n not in _EXEMPT)
    assert not unaccounted, (
        "destructive routes with neither a confirm field nor an entry in _EXEMPT_GROUPS (guard them, or say why not): "
        + ", ".join(f"{n} [{routes[n][0]} {routes[n][1]}]" for n in unaccounted)
    )


def test_the_exemption_table_has_no_dead_or_contradicted_entries() -> None:
    routes = _destructive_routes()
    dead = sorted(set(_EXEMPT) - set(routes))
    assert not dead, f"_EXEMPT names routes that are not destructive routes any more: {dead}"
    now_guarded = sorted(n for n in _EXEMPT if routes.get(n, ("", "", False))[2])
    assert not now_guarded, f"_EXEMPT lists routes that now take confirm (remove the entry): {now_guarded}"
    listed_twice = [n for n in _EXEMPT if sum(n in names for names in _EXEMPT_GROUPS.values()) > 1]
    assert not listed_twice, f"listed under two reasons: {listed_twice}"


def test_the_routes_that_cascade_into_collected_data_refuse_without_confirm() -> None:
    routes = _destructive_routes()
    for name in sorted(_CASCADE_DELETERS):
        assert name in routes, f"{name} is no longer a destructive route"
        assert routes[name][2], f"{name} cascades into collected data and must take confirm"
        assert name not in _EXEMPT


# --------------------------------------------------------------------------------------------------------------- #
# Row 748: routes with NO verb in their name or path that reach the restore, whose sweep removes files (R950).
# The verb finder above cannot see them (``/import-queue/start`` runs a folder restore and reads as a plain start).
# This finder is a second, separate reading: it changes nothing in ``_destructive_routes`` or in the tests above.
# --------------------------------------------------------------------------------------------------------------- #

#: The two managers a route has to go through to run a folder restore (``FolderBackupManager.start(mode="restore")``
#: and ``.resume()``; the import queue's ``_run_blobs`` calls the first).
_RESTORE_ENTRY_POINTS = frozenset({"get_folder_manager", "get_import_queue"})

_SWEEP = (
    "old temporary files with the app's own .oopart ending (regular files, older than 24 hours, one name) in the "
    "folders the restore copies into, under the restore lock (R950; the rule block in src/backup/folder_backup.py)"
)
#: ``{module.handler: what it can remove}`` for every non-GET route that names a restore entry point and that the verb
#: finder does not see. The test below holds this table EQUAL to what the finder sees, so a new such route fails until
#: it is read and listed, and an entry cannot outlive its route.
_REACHES_RESTORE: dict[str, str] = {
    "backup_v2.import_queue_start": (
        "REACHES THE SWEEP: a 'blobs' item runs the folder restore (ImportQueueManager._run_blobs), which removes "
        + _SWEEP + ". It removes no stored row and no file the person has: its other items are the additive imports "
        "listed under _ADDITIVE (backup_v2.volume_backup_restore, backup_v2.legacy_restore) and the newsletter import"
    ),
    "backup_v2.folder_backup_action": (
        "REACHES THE SWEEP by its resume: resuming a paused or stopped folder RESTORE starts it again, which removes "
        + _SWEEP + ". Its pause and cancel are job control (the path is /folder/{action}, so no verb is read). It "
        "removes no stored row"
    ),
    "jobs.resume_job": (
        "REACHES THE SWEEP for the job 'folder-backup' when the paused job is a restore: it starts again, which "
        "removes " + _SWEEP + ". For every other job it continues a download or a run. It removes no stored row"
    ),
    "backup_v2.folder_backup_start": (
        "does NOT reach the sweep (mode 'backup' never runs the restore): it writes a backup into the folder the person "
        "names, where it replaces the backup's own earlier copy of a file. It removes no stored row and nothing in the "
        "live folders"
    ),
    "backup_v2.folder_backup_verify": (
        "does NOT reach the sweep (mode 'verify' never runs the restore): it reads a backup and compares it with its "
        "manifest. It writes and removes nothing"
    ),
}


def _routes_naming(entry_points: frozenset[str]) -> dict[str, tuple[str, str]]:
    """``{module.handler: (METHOD, path)}`` for every non-GET route in ``src/api`` whose handler names one of
    ``entry_points`` (a call, an import or a reference anywhere in its body), whatever the route is called.

    Stated limit: a handler that reaches an entry point only through a helper function is not seen."""
    found: dict[str, tuple[str, str]] = {}
    for path in sorted(_API.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module = path.stem if path.parent == _API else f"{path.parent.name}.{path.stem}"
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            named = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
            named |= {n.attr for n in ast.walk(fn) if isinstance(n, ast.Attribute)}
            named |= {a.name for n in ast.walk(fn) if isinstance(n, ast.ImportFrom) for a in n.names}
            if not named & entry_points:
                continue
            for dec in fn.decorator_list:
                if not (
                    isinstance(dec, ast.Call)
                    and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr in {"post", "put", "patch", "delete", "api_route"}
                    and isinstance(dec.func.value, ast.Name)
                    and dec.func.value.id in {"router", "app"}
                ):
                    continue
                if dec.func.attr == "api_route":
                    listed = next((k.value for k in dec.keywords if k.arg == "methods"), None)
                    names = {str(getattr(e, "value", "")).upper() for e in getattr(listed, "elts", [])}
                    if not names - {"GET", "HEAD", "OPTIONS"}:
                        continue
                route = dec.args[0].value if dec.args and isinstance(dec.args[0], ast.Constant) else "?"
                found[f"{module}.{fn.name}"] = (dec.func.attr.upper(), str(route))
    return found


def test_every_route_that_can_start_a_restore_says_what_it_can_remove() -> None:
    naming = _routes_naming(_RESTORE_ENTRY_POINTS)
    by_verb = _destructive_routes()
    # the finder still finds: the routes the verb finder also sees, which are classified by the tables above
    # (not jobs.cancel_job_route: since row 1337 it hands the import queue's stop to cancel_job, the finder's stated limit)
    for known in ("backup_v2.folder_backup_restore", "backup_v2.import_queue_stop"):
        assert known in naming and known in by_verb, f"{known}: the restore-reach finder has stopped finding routes"
    assert by_verb["backup_v2.folder_backup_restore"][2] or _EXEMPT["backup_v2.folder_backup_restore"] == _ADDITIVE_OWN_TEMPS
    unseen_by_verb = {n: v for n, v in naming.items() if n not in by_verb}
    unlisted = sorted(set(unseen_by_verb) - set(_REACHES_RESTORE))
    assert not unlisted, (
        "routes that name a restore entry point, carry no verb the guard reads and are not in _REACHES_RESTORE "
        "(read what they reach, then list them with what they can remove): "
        + ", ".join(f"{n} [{unseen_by_verb[n][0]} {unseen_by_verb[n][1]}]" for n in unlisted)
    )
    dead = sorted(set(_REACHES_RESTORE) - set(unseen_by_verb))
    assert not dead, f"_REACHES_RESTORE lists routes that are gone, renamed, or now seen by the verb finder: {dead}"
    assert unseen_by_verb["backup_v2.import_queue_start"] == ("POST", "/import-queue/start")
    for name, what in _REACHES_RESTORE.items():
        assert "stored row" in what or "removes nothing" in what, f"{name}: say whether a stored row can be removed"
        assert ("REACHES THE SWEEP" in what) != ("does NOT reach the sweep" in what), f"{name}: say whether it reaches the sweep"


def _function_source(path: Path, name: str) -> str:
    src = path.read_text(encoding="utf-8")
    (fn,) = [n for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef) and n.name == name]
    return ast.get_source_segment(src, fn) or ""


def test_the_chain_from_the_queue_to_the_sweep_is_the_one_the_table_describes() -> None:
    """What ``_REACHES_RESTORE`` says, read from the source: the day a link of this chain moves, the table is read again."""
    backup = _ROOT / "src" / "backup"
    blobs = _function_source(backup / "import_queue.py", "_run_blobs")
    assert "get_folder_manager()" in blobs and 'mode="restore"' in blobs
    assert "restore_folder_backup(" in _function_source(backup / "folder_backup.py", "_run_restore")
    assert "_sweep_leftover_temps(" in _function_source(backup / "folder_backup.py", "restore_folder_backup")
    # the resume starts the SAME mode again (a paused restore is a restore)
    assert "self.start(dest, cats, mode=mode)" in _function_source(backup / "folder_backup.py", "resume")
    # the sweep's removal is one call, by name relative to the folder's handle; the other modes never call the restore
    assert _function_source(backup / "folder_backup.py", "_sweep_folder_by_handle").count("os.unlink(name, dir_fd=fd)") == 1
    for other in ("_run_backup", "_run_verify"):
        assert "restore_folder_backup(" not in _function_source(backup / "folder_backup.py", other)


def test_every_orm_cascade_that_deletes_children_is_accounted_for() -> None:
    """A parent row whose deletion takes children with it: each one says which route can delete it and what guards that."""
    accounted = {
        "Source": "DELETE /api/sources/{id}: takes confirm (it erases the source's articles)",
        "Article": "no route deletes one directly; POST /api/newsletters/remove-imported takes confirm",
        "WikiPage": "DELETE /api/wiki/pages/{id}: takes confirm (it erases the captured revisions)",
        "Watch": "DELETE /api/watches/{id}: a user record; the UI asks 'and its history'; server confirm is the A-023/A-024 proposal",
        "KeywordSuperGroup": "DELETE /api/insights/supergroups/{id}: memberships only, keyword data untouched",
        "LawDocument": "no route deletes it: DELETE /api/law/documents/{id} only stops tracking",
        "KeywordCategory": "no route deletes it",
        "ExternalSource": "no route deletes it",
        "SourceArticle": "no route deletes it directly",
        "MergeBatch": "no route deletes it",
    }
    tree = ast.parse((_ROOT / "src" / "database" / "models.py").read_text(encoding="utf-8"))
    parents: set[str] = set()

    def cascades(call: object) -> bool:
        return (
            isinstance(call, ast.Call)
            and getattr(call.func, "id", "") == "relationship"
            and any(k.arg == "cascade" and "delete" in ast.unparse(k.value) for k in call.keywords)
        )

    for cls in (n for n in tree.body if isinstance(n, ast.ClassDef)):
        parents |= {cls.name for node in cls.body if cascades(getattr(node, "value", None))}
    for node in tree.body:  # ``Article.links = relationship(...)`` sits at module level, outside any class body
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else None
        if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and cascades(node.value):
            parents.add(target.value.id)
    assert len(parents) >= 10, f"the cascade finder saw only {len(parents)} parents: it has stopped finding them"
    assert parents == set(accounted), (
        f"cascade parents not accounted for: {sorted(parents - set(accounted))}; "
        f"accounted but gone: {sorted(set(accounted) - parents)}"
    )


# --------------------------------------------------------------------------------------------------------------- #
# The UI: every named function that makes a destructive request confirms, is on the trusted-click table, or is listed.
# --------------------------------------------------------------------------------------------------------------- #

_NOT_SCANNED = {"i18n.js", "sw.js", "oo-on.js"}

#: Functions that make a destructive-shaped request without confirming and without a row on the trusted-click table, each
#: with the reason it is safe as it is. The test checks every entry still makes that request, still does not confirm and is
#: not on that table, so an entry cannot outlive the reason for it.
_REQUEST_EXEMPT = {
    "_renderAtStartRequest": "row 1021: withdraws the request to encrypt at the next start (POST cancel to "
    "/api/system/encrypt-at-next-start); the request itself is made in _offerAtNextStart after a confirm() with consent; "
    "nothing is encrypted or removed until the next start asks for the passphrase twice",
    "dismissEarlierCopies": "marks the earlier-copies notice read (/api/database/earlier-copies/dismiss); no file or record is touched",
    "_dismissCardNow": "files a dismissed card with its reason; the briefing's Restore puts it back (/api/briefing/restore)",
    "maintPairAct": "confirms or withdraws ONE host pair (/api/quarantine/host-pairs): each undoes the other, only the next "
    "dry run's count changes, and no article or source is marked or removed",
    "_leadDismissWith": "records the reason a lead was dismissed; additive, nothing is removed",
    "_stopServerRun": "the bulk/extractor Cancel's helper: the task manager's own Stop of a detached AI run (job control; finished "
    "articles stay stored, the run is started again from the same panel)",
    "dismissRetiredMode": "clears one informational 'retired mode' notice flag in the scheduler config",
    "dismissDeletion": "R856 (2): sets aside the prompt for a deletion this copy did not start; nothing is deleted or restored, "
    "the intent stays, and the source reads 'partly deleted' until the person's own Delete (which confirms) finishes it",
    "adoptedSettingsDismiss": "R1188: marks the one-time notice about settings from a backup read; no setting is touched",
    "floorClearedDismiss": "R1034: marks the one-time cleared-values notice read; the kept record and its CSV download stay "
    "(Settings, Import / export source list)",
    "dismissSettingsRepair": "clears one informational 'settings were repaired' notice in the scheduler config (row 94)",
    "ooKeywordUndoButton": "the UNDO of a hidden keyword (R685): it shows the keyword again (/api/insights/include); Hide hides it again",
    "ooPaintBriefDismissed": "brings every dismissed Lead BACK (R685, /api/briefing/dismissed/clear): it removes nothing, it un-hides",
    "ooRestoreCard": "brings one dismissed Lead BACK from the Undo left in its place (R685, /api/briefing/restore); Dismiss hides it again",
    "overlayMerge": "posts the picked export files and reads back a merged REPORT; it writes no corpus row",
    "stopMentionPlaces": "stops the missing-countries fill (job control, bound by addEventListener): what is filled in is kept and the "
    "button goes on from there",
    "rebuildStop": "stops a running rebuild at its next safe point (job control, bound by addEventListener): the library stays "
    "exactly as it was, the unfinished copy is removed, and the rebuild can be started again from the same panel",
    "stopWikiLane": "switches the wiki lane off in the scheduler config (job control; the toggle switches it on again)",
    "undoAdmission": "reverses ONE automatic admission from the audit list; the audit row stays",
}


def _js_files() -> list[Path]:
    """Every first-party script under src/static, vendored libraries and the service worker excluded."""
    return [
        p for p in sorted(_STATIC.rglob("*.js")) if p.name not in _NOT_SCANNED and "vendor" not in p.relative_to(_STATIC).parts
    ]


def _confirms(body: str) -> bool:
    """A confirm()/prompt() that runs on EVERY path to the request: one behind ``&&`` guards only a branch.

    ``runAiCheck`` has ``if (deep && !confirm(...)) return;`` and ``deep`` is false on the cancel half, so a confirm
    counted anywhere in the body vouched for a request it never gates."""
    return any(
        not re.search(r"&&\s*!?\s*$", body[max(0, m.start() - 12) : m.start()])
        for m in re.finditer(r"\b(?:confirm|prompt|_confirmVacuum)\(", body)
    )


def _request_sites() -> dict[str, tuple[str, bool, str]]:
    """``{function: (file, confirms, first destructive request)}`` for every named function with such a request."""
    found: dict[str, tuple[str, bool, str]] = {}
    for path in _js_files():
        js = path.read_text(encoding="utf-8")
        for m in re.finditer(r"(?:async\s+)?function\s+([\w$]+)\s*\(", js):
            name = m.group(1)
            try:
                _, body_at, body_end = _function_span(js, name)
            except AssertionError:
                continue
            body = js[body_at:body_end]
            why = ""
            for req in re.finditer(r"""["']?method["']?\s*:\s*([^,}]*)""", body):
                verbs = set(re.findall(r"\b(DELETE|POST|PUT|PATCH)\b", req.group(1)))
                if not verbs:
                    continue
                url = (re.findall(r"/api/[A-Za-z0-9_/\-.]*", body[max(0, req.start() - 250) : req.start()]) or ["?"])[-1]
                if "DELETE" in verbs or _VERBS & (_words(name) | _words(url)):
                    why = f"{'/'.join(sorted(verbs))} {url}"
                    break
            if why:
                found[name] = (path.name, _confirms(body), why)
    return found


def test_every_function_that_makes_a_destructive_request_confirms_or_is_accounted_for() -> None:
    sites = _request_sites()
    assert len(sites) >= 65, f"the request finder saw only {len(sites)} functions: it has stopped finding them"
    gated = set(TRUSTED_CLICK_ONLY)
    bare = sorted(n for n, (_, confirms, _) in sites.items() if not confirms and n not in gated and n not in _REQUEST_EXEMPT)
    assert not bare, "functions that make a destructive request and neither confirm, nor are on tests/trusted_click_table.py, nor are listed: " + ", ".join(
        f"{n} ({sites[n][0]}: {sites[n][2]})" for n in bare
    )


def test_the_keyword_prune_runs_only_behind_the_clean_up_confirm() -> None:
    """Row 357 re-anchor of the deleted ``_pruneCore`` exemption.

    ``_pruneCore`` posted ``/api/insights/prune-keywords`` without a confirm, exempt because it only collects keywords
    with ZERO mentions. It had no caller and was deleted. The live prune is the re-index job's ``prune_after``, whose
    URL the request finder cannot see (``/api/insights/reindex-job`` names no verb; the flag is in the query), so this
    pins it directly: no UI file posts to the prune route any more, and the one function that starts the job WITH
    prune_after is ``cleanupKeywords``, which confirms on every path before it does."""
    starts: dict[str, str] = {}
    for path in _js_files():
        js = path.read_text(encoding="utf-8")
        assert "/api/insights/prune-keywords" not in js, (
            f"{path.name} calls the prune route directly again"
        )
        for m in re.finditer(r"(?:async\s+)?function\s+([\w$]+)\s*\(", js):
            try:
                _, body_at, body_end = _function_span(js, m.group(1))
            except AssertionError:
                continue
            if "_startReindexJob(true" in js[body_at:body_end]:
                starts[m.group(1)] = js[body_at:body_end]
    assert set(starts) == {"cleanupKeywords"}, (
        f"the prune-after job is started from: {sorted(starts)}"
    )
    body = starts["cleanupKeywords"]
    assert _confirms(body), "cleanupKeywords must confirm before it starts the prune-after job"
    assert body.index("confirm(") < body.index("_startReindexJob(true"), (
        "the confirm must come before the start"
    )


def test_the_request_exemptions_are_real_and_not_also_guarded() -> None:
    sites = _request_sites()
    gated = set(TRUSTED_CLICK_ONLY)
    dead = sorted(set(_REQUEST_EXEMPT) - set(sites))
    assert not dead, f"_REQUEST_EXEMPT names functions that make no destructive request any more: {dead}"
    guarded = sorted(n for n in _REQUEST_EXEMPT if sites[n][1] or n in gated)
    assert not guarded, f"_REQUEST_EXEMPT lists functions that are now guarded (remove the entry): {guarded}"


def test_the_functions_the_request_finder_added_to_the_trusted_click_table_stay_there() -> None:
    gated = set(TRUSTED_CLICK_ONLY)
    for name in ("toggleAiCoordinator", "mbRun", "runAiCheck", "familySplit", "maintAction"):
        assert name in gated, f"{name} makes a destructive request on an allowlisted binding and must be on the trusted-click table with its reason"
    sites = _request_sites()
    assert "deleteCustomPrompt" in sites and sites["deleteCustomPrompt"][1], "deleteCustomPrompt must ask before it deletes"


def test_request_sites_outside_any_named_function_are_the_known_delegated_click_handlers() -> None:
    """Eight requests sit in anonymous callbacks, all inside a delegated ``click`` listener (a person's own click):
    the reader's curation buttons and the task manager's job controls (the fifth: the low-memory pause's Resume, a retry the
    guard takes back if memory is still low; the sixth: R768's "Resume the queue", which starts held downloads again and
    stops nothing). A new one has to be looked at. The ninth is not a request but a table row:
    the Field data button's FIELD_DATA_EXPORTS lists the cards export as a POST (R694, it reads article text; it writes
    nothing), sent only by downloadFieldData on the operator's click (2026-11-14, Lane X). The tenth, the same table's
    candidate-sources export, is a POST for the same reason (R694: it groups the article table) and writes nothing."""
    outside: dict[str, int] = {}
    for path in _js_files():
        js = path.read_text(encoding="utf-8")
        spans = []
        for m in re.finditer(r"(?:async\s+)?function\s+([\w$]+)\s*\(", js):
            try:
                _, body_at, body_end = _function_span(js, m.group(1))
            except AssertionError:
                continue
            spans.append((body_at, body_end))
        for req in re.finditer(r"""["']?method["']?\s*:\s*[^,}]*\b(?:DELETE|POST|PUT|PATCH)\b""", js):
            if not any(a <= req.start() < b for a, b in spans):
                outside[path.name] = outside.get(path.name, 0) + 1
    assert outside == {"app-diagnostics.js": 2, "reader.js": 3, "taskmanager.js": 6}, outside
