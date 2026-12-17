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

from birddog.store import KeyValueStore
from birddog.log import get_logger

_logger = get_logger()

_NAMESPACE = "pending_db_updates"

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

    def _put(self, title, requeues):
        self._kv.insert(_NAMESPACE, title, json.dumps({"requeues": requeues}))

    # ------------------------------------------------------------------
    # api

    def add(self, titles):
        """Mark titles as queued for a database update.

        A title that is already pending keeps its requeue count, so repeated
        wiki edits to a page that cannot be written cannot reset its budget.
        """
        for title in titles:
            if self._entry(title) is None:
                self._put(title, 0)

    def titles(self):
        """Every title still waiting for a confirmed update."""
        return [key for key, _ in self._kv.get_all(_NAMESPACE)]

    def clear(self, titles):
        """Forget titles whose update is confirmed done, or was cancelled."""
        for title in titles:
            self._kv.remove_if_exists(_NAMESPACE, title)

    def record_failure(self, titles):
        """Count one failed round against each title.

        Returns (still_pending, given_up).  Titles that are not tracked here
        at all -- a manual /database_update, say -- are ignored: nobody asked
        for them to be retried.
        """
        still_pending = []
        given_up = []
        for title in titles:
            entry = self._entry(title)
            if entry is None:
                continue
            requeues = int(entry.get("requeues", 0)) + 1
            if requeues >= _MAX_REQUEUES:
                self._kv.remove_if_exists(_NAMESPACE, title)
                given_up.append(title)
            else:
                self._put(title, requeues)
                still_pending.append(title)
        return still_pending, given_up
