#!/usr/bin/env python3
# (c) 2026 Jonathan Brandt
# Licensed under the MIT License. See LICENSE file in the project root.

"""
Save Documents chosen for saving onto the JewishGen SFTP site, at a fixed
interval (default: hourly). See birddog/ftp_save.py and docs/ftp_upload_plan.md.

Each cycle saves Documents whose save_status is "scheduled" (set by a doc_admin
in the Documents tab) in batches until the queue is empty (or the per-cycle
limit is reached), and sleeps until the next cycle.

Where files go depends on the target: --local and --stage always save under the
test folder /URD_Database_Test; only --prod saves to the live archive folders.

Run with --dry-run first.

Usage (from anywhere; exactly one target is required):
    venv/bin/python utility/ftp_save.py --local --dry-run --once
    venv/bin/python utility/ftp_save.py --local --once           # saves to the test folder
    venv/bin/python utility/ftp_save.py --prod --once            # LIVE folders, one cycle (cron / launchd)
    venv/bin/python utility/ftp_save.py --prod                   # LIVE folders, every hour, forever
"""

import argparse
import logging
import os
import signal
import sys
import threading
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_INTERVAL = 3600       # seconds between the starts of two cycles
DEFAULT_MAX_PER_CYCLE = 200   # documents saved per cycle, at most
# same as birddog.ftp_save.TEST_ROOT, which can't be imported until connect()
# has chosen the database environment
TEST_ROOT = "/URD_Database_Test"

_stop = threading.Event()


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Save scheduled Documents to the JewishGen SFTP site.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--local", dest="env", action="store_const", const="LOCAL",
                        help="local dev base")
    target.add_argument("--stage", dest="env", action="store_const", const="CLOUD_STAGE",
                        help="NocoDB Cloud staging base")
    target.add_argument("--prod", dest="env", action="store_const", const="CLOUD_PROD",
                        help="NocoDB Cloud production base")
    parser.add_argument("--dry-run", action="store_true",
                        help="log what would be saved; change nothing")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--interval", type=int, default=DEFAULT_INTERVAL,
                        help=f"seconds between cycles (default {DEFAULT_INTERVAL})")
    parser.add_argument("--max", type=int, default=DEFAULT_MAX_PER_CYCLE,
                        help=f"most documents to save per cycle (default {DEFAULT_MAX_PER_CYCLE})")
    parser.add_argument("--batch", type=int, default=20,
                        help="documents per batch (default 20)")
    parser.add_argument("--root", default=None,
                        help=f"folder to save under (default: {TEST_ROOT}, or the "
                             f"site's top level with --prod). With --local and --stage "
                             f"it must be {TEST_ROOT} or a folder inside it")
    parser.add_argument("--allow-root-on-prod", action="store_true",
                        help="permit --root together with --prod (off by default so "
                             "test runs can't mix with the production database)")
    args = parser.parse_args(argv)
    prod = args.env == "CLOUD_PROD"
    if args.root is None:
        args.root = "/" if prod else TEST_ROOT
    args.root = "/" + "/".join(p for p in args.root.strip().split("/") if p)
    if prod:
        if args.root != "/" and not args.allow_root_on_prod:
            parser.error("--root with --prod needs --allow-root-on-prod")
    elif args.root != TEST_ROOT and not args.root.startswith(TEST_ROOT + "/"):
        parser.error(f"--root must be {TEST_ROOT} or a folder inside it; "
                     "only --prod can save to the live folders")
    return args


def connect(env_name):
    """Open the Database for env_name. The environment is chosen when
    birddog.nocodb_database is first imported, and config paths are relative to
    the repo root, so both are set up before importing."""
    os.environ["BIRDDOG_NOCODB_ENV"] = env_name
    os.chdir(REPO_ROOT)
    sys.path.insert(0, REPO_ROOT)
    from birddog.database import Database
    return Database()


def run_cycle(mgr, max_docs, log):
    """Run batches until the scheduled queue is empty, max_docs have been
    handled, or a batch makes no progress (everything left needs a retry)."""
    handled = 0
    try:
        # one connection for the whole cycle (the server resets rapid
        # reconnects); batches follow each other closely, so it doesn't idle
        while not _stop.is_set() and handled < max_docs:
            try:
                counts = mgr.run_batch()
            except Exception:
                log.exception("ftp_save: batch failed")
                break
            done = sum(v for k, v in counts.items() if k != "retry")
            handled += done
            # a dry run leaves the queue unchanged, so the next batch would repeat this one
            if done == 0 or mgr.dry_run:
                break
    finally:
        mgr._close_connection()
    return handled


def main(argv=None):
    args = parse_args(argv)

    def request_stop(signum, _frame):
        logging.getLogger("ftp_save").info(f"ftp_save: signal {signum}, stopping")
        _stop.set()
    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    db = connect(args.env)
    from birddog.abstract_database import ConfigError
    from birddog.ftp_save import FTPSaveManager
    from birddog.log import get_logger
    log = get_logger()

    try:
        mgr = FTPSaveManager(db, dry_run=args.dry_run, batch=args.batch, root=args.root)
    except (ConfigError, ValueError) as err:
        print(f"Configuration error: {err}", file=sys.stderr)
        return 1

    log.info(f"ftp_save: target={args.env} root={mgr.root} dry_run={args.dry_run} "
             f"interval={args.interval}s max={args.max} once={args.once}")
    try:
        while not _stop.is_set():
            cycle_start = time.monotonic()
            handled = run_cycle(mgr, args.max, log)
            log.info(f"ftp_save: cycle done, {handled} document(s) handled")
            if args.once or args.dry_run:
                # a dry run changes nothing, so a second cycle would repeat the first
                break
            remaining = args.interval - (time.monotonic() - cycle_start)
            if remaining > 0:
                _stop.wait(remaining)
    finally:
        mgr.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
