#!/usr/bin/env python3
"""
Create a directory on the SFTP site.

Connects with the credentials in resources/ftp_config.json (the password comes
from the environment variable that file names - SFTP_PASSWORD), then creates
PATH, which is interpreted relative to the FTP root, so "URD_Database_Test"
and "/URD_Database_Test" both name a top-level directory.

Nothing is removed or overwritten: a path that already exists is reported and
left alone (an existing non-directory is an error). With --parents, missing
intermediate directories are created too; without it, a missing parent is an
error.

birddog's FTPSiteManager only reads the site, so this is the one place that
writes to it. The inventory table picks the new directory up on the next sweep
of the root.

Usage (from the repo root):
    SFTP_PASSWORD=... venv/bin/python utility/ftp_mkdir.py URD_Database_Test
    SFTP_PASSWORD=... venv/bin/python utility/ftp_mkdir.py --parents /A/B/C
"""

import argparse
import os
import stat
import sys
from pathlib import PurePosixPath

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import paramiko                                      # noqa: E402

from birddog.ftp import _load_ftp_config             # noqa: E402

_CONNECT_TIMEOUT = 30


def open_sftp(config):
    """Open an SFTP channel, the way FTPSiteManager._open_client does."""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())

    # stop paramiko scanning ssh-agent / ~/.ssh, which can hang or pick the
    # wrong credential (see birddog/ftp.py).
    old_sock = os.environ.pop("SSH_AUTH_SOCK", None)
    try:
        client.connect(
            config["host"],
            port=int(config["port"]),
            username=config["user"],
            password=config["password"],
            timeout=_CONNECT_TIMEOUT,
            allow_agent=False,
            look_for_keys=False,
        )
    finally:
        if old_sock is not None:
            os.environ["SSH_AUTH_SOCK"] = old_sock

    return client, client.open_sftp()


def existing_kind(sftp, path):
    """"dir", "other" or None - what is at path on the server."""
    try:
        attrs = sftp.stat(path)
    except FileNotFoundError:
        return None
    return "dir" if stat.S_ISDIR(attrs.st_mode) else "other"


def make_dir(sftp, path, parents=False):
    """Create path (and, with parents, its missing ancestors). True if created."""
    target = PurePosixPath("/") / PurePosixPath(path.lstrip("/"))
    if str(target) == "/":
        raise ValueError("refusing to create the FTP root itself")

    chain = [target] if not parents else list(reversed(target.parents[:-1])) + [target]
    created = False
    for step in chain:
        kind = existing_kind(sftp, str(step))
        if kind == "dir":
            print(f"exists: {step}")
            continue
        if kind == "other":
            raise RuntimeError(f"{step} exists and is not a directory")
        sftp.mkdir(str(step))
        print(f"created: {step}")
        created = True
    return created


def main():
    ap = argparse.ArgumentParser(description="Create a directory on the SFTP site.")
    ap.add_argument("path", help="directory to create, relative to the FTP root")
    ap.add_argument(
        "--parents",
        action="store_true",
        help="create missing intermediate directories too",
    )
    args = ap.parse_args()

    config = _load_ftp_config()
    print(f"connecting to {config['host']}:{config['port']} as {config['user']}")
    client, sftp = open_sftp(config)
    try:
        make_dir(sftp, args.path, parents=args.parents)
        parent = str(PurePosixPath("/") / PurePosixPath(args.path.lstrip("/")))
        parent = str(PurePosixPath(parent).parent)
        print(f"\n{parent} now holds:")
        for name in sorted(sftp.listdir(parent)):
            print(f"  {name}")
    finally:
        try:
            sftp.close()
        finally:
            client.close()


if __name__ == "__main__":
    main()
