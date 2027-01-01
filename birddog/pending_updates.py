"""Page titles whose database update has been queued but not yet confirmed.

PageUpdateManager adds a title when it hands that title to
DatabaseUpdateManager, and re-issues whatever is still here on every
heartbeat.  DatabaseUpdateManager removes a title only once its subtask has
actually completed.

Without this, an update lost to a database outage was dropped silently: the
task queue gives up after TaskManager's retry cap and acks the subtask, while
PageUpdateManager had already retired the title from its own pending list on
an unrelated success criterion (the child-link work).  Nothing re-detected the
page afterwards, so it stayed stale until someone edited it again.

A title that keeps failing is given up on after _MAX_REQUEUES rounds, so a
genuinely bad page cannot spin forever.
"""

import json

from datetime import datetime, timezone

from birddog.store import KeyValueStore
from birddog.wiki import canonicalize_title
from birddog.log import get_logger

_logger = get_logger()

_NAMESPACE = "pending_db_updates"
# titles we have stopped retrying, kept so that giving up is recoverable
STALE_NAMESPACE = "stale_db_updates"


def _key(title):
    """The canonical store key for a page title.

    DatabaseUpdateManager.start_update() strips the namespace from every title
    before building a task's batches, so the titles that come back to clear()
    and record_failure() have lost it while the tracker hands add() titles that
    still carry it: "\u0410\u0440\u0445\u0456\u0432:DAZHO/90/1" against "DAZHO/90/1".
    Keying both on the stripped form is what lets a confirmed update retire its
    title at all.

    Before this, clear() never matched a stored key, so nothing was ever
    removed: every title the tracker had seen since pending_db_updates was
    introduced on 2026-12-16 stayed pending for ever -- 3,630 of them by
    2026-12-29, each re-issued as a fresh task on every heartbeat -- and
    record_failure() could not find them either, so _MAX_REQUEUES never counted
    and the give-up path was unreachable.
    """
    return canonicalize_title(title, include_namespace=False) or title

# Each round is a full trip through the task queue's own retry budget
# (TaskManager._DEFAULT_MAX_ATTEMPTS), so a handful of rounds is already a lot
# of real attempts.  Keep it small.
_MAX_REQUEUES = 3


class PendingPageUpdates:
    """The set of page titles waiting for a confirmed database update.

    Backed by the shared key-value store, so the heartbeat thread that queues
    the work and the worker thread that finishes it see the same set -- and so
    the set survives a restart, which is the case that matters during a long
    outage.
    """

    def __init__(self, key_value_store=None):
        self._kv = key_value_store if key_value_store is not None else KeyValueStore()

    # ------------------------------------------------------------------
    # internals

    def _entry(self, title):
        """The stored record for title, or None when it is not pending."""
        title = _key(title)
        try:
            return json.loads(self._kv.get(_NAMESPACE, title))
        except KeyError:
            return None
        except (ValueError, TypeError):
            # corrupt payload: treat as untracked rather than wedging the
            # heartbeat, and let it be re-added cleanly
            _logger.warning(f"PendingPageUpdates: discarding corrupt entry for {title}")
            self._kv.remove_if_exists(_NAMESPACE, title)
            return None

    @staticmethod
    def _decode(title, value):
        """The parsed record for one stored value, or None when it is unusable.

        Same tolerance as _entry(): a corrupt payload is reported and treated
        as untracked rather than wedging the caller.
        """
        try:
            entry = json.loads(value)
        except (ValueError, TypeError):
            entry = None
        if not isinstance(entry, dict):
            _logger.warning(f"PendingPageUpdates: discarding corrupt entry for {title}")
            return None
        return entry

    def _stored(self, titles):
        """The usable records among titles, as {title: entry}.

        One batched read: this runs over the whole pending set on every
        heartbeat, so a per-title round trip here is thousands of calls a
        minute (3,630 titles x 12 heartbeats an hour, found 2026-12-29).

        Corrupt entries are dropped from the store, as _entry() does, so a
        bad payload cannot keep a title pending forever.
        """
        usable = {}
        corrupt = []
        for title, value in self._kv.get_many(_NAMESPACE, titles).items():
            entry = self._decode(title, value)
            if entry is None:
                corrupt.append(title)
            else:
                usable[title] = entry
        if corrupt:
            self._kv.remove_many(_NAMESPACE, corrupt)
        return usable

    # ------------------------------------------------------------------
    # api

    def add(self, titles):
        """Mark titles as queued for a database update.

        A title that is already pending keeps its requeue count, so repeated
        wiki edits to a page that cannot be written cannot reset its budget.
        """
        keys = list(dict.fromkeys(_key(title) for title in titles))
        if not keys:
            return
        tracked = self._stored(keys)
        # a corrupt entry is not in tracked, so it is rewritten clean below
        fresh = {key: json.dumps({"requeues": 0})
                 for key in keys if key not in tracked}
        if fresh:
            self._kv.insert_many(_NAMESPACE, fresh)

    def _rows(self):
        """Every stored row as (key, value), in canonical key form.

        A key still in the pre-fix form (namespace attached) is migrated here
        rather than by hand, because it would never be matched by clear() and so
        would be re-issued as a task on every heartbeat for ever. One pass: once
        the store is canonical this writes nothing.
        """
        rows = self._kv.get_all(_NAMESPACE)
        stale = {key: (_key(key), value) for key, value in rows
                 if _key(key) != key}
        if stale:
            _logger.warning(
                f"PendingPageUpdates: migrating {len(stale)} key(s) to canonical form")
            present = {key for key, _ in rows}
            # where both forms are stored, the canonical one already holds the
            # live count -- just drop the stale key
            fresh = {canonical: value for canonical, value in stale.values()
                     if canonical not in present}
            if fresh:
                self._kv.insert_many(_NAMESPACE, fresh)
            self._kv.remove_many(_NAMESPACE, list(stale))
            rows = self._kv.get_all(_NAMESPACE)
        return rows

    def titles(self):
        """Every title still waiting for a confirmed update, as canonical keys."""
        return [key for key, _ in self._rows()]

    def unissued(self, live_task_names):
        """The pending titles that no live task is already working on.

        The heartbeat re-issues its whole pending set, so without this a title
        waiting behind a long task collects a fresh copy of that task every
        five minutes: on 2026-12-29 one batch of ~1,440 titles had 42 live
        DBU_ tasks against it, 2,841 subtasks of identical work. That is what
        starved the queue until each copy stalled, and three stalled copies
        spent _MAX_REQUEUES within minutes and discarded 1,372 titles.

        A title is issuable when its entry carries no task stamp, or when the
        task named is no longer live. Liveness rather than a flag, so a stamp
        whose task died self-heals instead of stranding the title for ever.
        """
        live = set(live_task_names or ())
        return [key for key, value in self._rows()
                if (self._decode(key, value) or {}).get("task") not in live]

    def mark_issued(self, titles, task_name):
        """Record that task_name is the live task for titles.

        Keeps each title's requeue count: the stamp says who is working on a
        title, not that it has been retried. Only titles still tracked here
        are stamped, so one that was confirmed and cleared between being
        issued and being stamped stays gone.
        """
        if not task_name:
            return
        keys = list(dict.fromkeys(_key(title) for title in titles))
        if not keys:
            return
        stamped = {}
        for key, entry in self._stored(keys).items():
            try:
                requeues = int(entry.get("requeues", 0))
            except (TypeError, ValueError):
                requeues = 0
            stamped[key] = json.dumps({"requeues": requeues, "task": task_name})
        if stamped:
            self._kv.insert_many(_NAMESPACE, stamped)

    def clear(self, titles):
        """Forget titles whose update is confirmed done, or was cancelled.

        Titles that are not tracked here are ignored, as before: removing a
        key that does not exist is a no-op in both key-value stores.
        """
        keys = list(dict.fromkeys(_key(title) for title in titles))
        if keys:
            self._kv.remove_many(_NAMESPACE, keys)

    def stale(self):
        """Titles we stopped retrying, as {title: record}.

        A record, not live state: a later success does not erase it, so this
        is the history of what went stale and when. Clear it deliberately
        with clear_stale() once the pages have been dealt with.
        """
        return {key: (self._decode(key, value) or {})
                for key, value in self._kv.get_all(STALE_NAMESPACE)}

    def clear_stale(self, titles):
        """Forget the stale records for titles that have been dealt with."""
        keys = list(dict.fromkeys(_key(title) for title in titles))
        if keys:
            self._kv.remove_many(STALE_NAMESPACE, keys)

    def _remember_stale(self, keys, reason):
        """Keep a durable record of each title whose budget is spent.

        Giving up used to be a plain delete, with the titles named only in one
        ERROR line -- and that line dumps every title, so on 2027-01-01, when
        1,372 of them went at once, it truncated at ~6 KB mid-character and
        lost four fifths of the only record of what had gone stale. Recovery
        then depended on guessing the scope from the survivors.
        """
        stamp = datetime.now(timezone.utc).isoformat()
        self._kv.insert_many(STALE_NAMESPACE, {
            key: json.dumps({"at": stamp, "reason": str(reason) if reason else None})
            for key in keys})

    def record_failure(self, titles, reason=None):
        """Count one failed round against each title.

        Returns (still_pending, given_up).  Titles that are not tracked here
        at all -- a manual /database_update, say -- are ignored: nobody asked
        for them to be retried.

        Only call this for work that actually ran and failed. A subtask the
        stall expiry failed never reached the database, so it is no evidence
        about the page and must not spend its budget -- see
        DatabaseUpdateManager._settle_pending_page_updates.
        """
        if not titles:
            return [], []
        # canonical key -> the title as the caller wrote it, so the returned
        # lists (which the caller logs) read the way it knows them
        as_given = {}
        for title in titles:
            as_given.setdefault(_key(title), title)
        tracked = self._stored(list(as_given))
        still_pending = []
        given_up = []
        bumped = {}
        spent = []
        for key, title in as_given.items():
            entry = tracked.get(key)
            if entry is None:
                # untracked, or corrupt: nobody asked for this one to be retried
                continue
            try:
                requeues = int(entry.get("requeues", 0)) + 1
            except (TypeError, ValueError):
                requeues = 1
            if requeues >= _MAX_REQUEUES:
                given_up.append(title)
                spent.append(key)
            else:
                bumped[key] = json.dumps({"requeues": requeues})
                still_pending.append(title)
        if bumped:
            self._kv.insert_many(_NAMESPACE, bumped)
        if spent:
            self._kv.remove_many(_NAMESPACE, spent)
            self._remember_stale(spent, reason)
        return still_pending, given_up
