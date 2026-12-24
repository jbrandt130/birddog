# (c) 2026 Jonathan Brandt
# Licensed under the MIT License. See LICENSE file in the project root.

"""
FTPSaveManager - copies Documents chosen for saving onto the JewishGen SFTP site.

See docs/ftp_upload_plan.md for the full plan and the rules from JewishGen.

Selection: the job only takes Documents with save_status == "scheduled"
(filtered directly, so no NocoDB view is needed). The Documents tab
(birddog/documents.py) owns the rest of the workflow: the "save" action sets
"pending", and a doc_admin's "schedule" / "unschedule" moves a document between
"pending" and "scheduled". This job never sets "pending" or "scheduled", and
never touches a "save" document whose save_status is blank (imported, already
saved under the old process).

Everything is saved under a root folder: the test folder (TEST_ROOT) by default,
or "/" for the live site, which utility/ftp_save.py only uses with --prod.

Target: <root>/<root_label>/<filename>.pdf, where filename defaults to the label with
"/" replaced by "-" (e.g. DACHKO/R-5899/4/422 -> /DACHKO/DACHKO-R-5899-4-422.pdf).

For each scheduled Document the job:
  - resolves the target path; a bad root_label/filename sets save_status=error
  - only copies PDF files for now; anything else sets error
  - if a file already exists at the target: sets "complete" when it is the same
    file (same size and content fingerprint - e.g. saved by hand earlier, or a
    previous run that died before recording its result), otherwise "collision".
    It never overwrites.
  - checks the scratch folder has room for the file (plus a safety margin);
    if not, sets error so the team can save it by hand
  - downloads the file from the wiki into the scratch folder, checking size
    and SHA-1, so nothing reaches the server until the whole file is verified
  - creates the archive folder if needed, uploads to "<target>.part", then
    renames to the target, so a partial upload never appears under the real name
  - writes the FTP Site row, links it to the Document, sets "complete"
Any other failure sets "error"; the reason is logged (Documents has no field
for it). A transient failure (wiki or SFTP connection) leaves the row
"scheduled" for the next run.

Dry-run mode logs what would happen and changes nothing.

Throttling: every request to the SFTP server (each stat, mkdir, upload,
rename, remove or open, and each new connection) and every download from the
wiki waits its turn in the app's shared throttle (birddog.fetch.THROTTLE,
profiles "sftp.jewishgen.org:sftp" and "upload.wikimedia.org:api"), which
also slows down when the server starts failing. On top of that: a pause
between files (also across batches), batch and per-cycle limits, and one
connection per cycle.

Scratch folder: downloads go to a dedicated folder, not /tmp (the AWS host's
/tmp is small): "scratch_dir" in resources/ftp_config.json. A relative path
is taken from the repo root. The folder is created if it's missing (a deploy
may replace the repo folder, and var/ with it). Leftover downloads from a run
that crashed are removed on later runs; only this job's own files
(bd_ftp_save_*) are ever touched, so the folder can be shared with other jobs
such as format conversion.
"""

import errno
import hashlib
import os
import shutil
import tempfile
import time
from pathlib import PurePosixPath

import paramiko
import requests

from birddog.ftp import (
    _SFTPConnectionMixin,
    _load_ftp_config,
    _FTP_CONFIG_PATH,
    _FTP_TABLE,
    _FTP_LINK_FIELD,
    _FP_CHUNK,
    _WIKI_GONE,
    _FingerprintUnavailable,
    _content_fp,
    _depth,
    _fp_ftp,
    _fp_wiki,
    _parent,
    _parse_wiki_page_url,
    _utc_mtime,
    _wiki_file_info,
)
from birddog.abstract_database import ConfigError
from birddog.fetch import THROTTLE
from birddog.utility import HeartbeatManager
from birddog.log import get_logger

_logger = get_logger()

# Uploads go here unless the live site ("/") is asked for explicitly.
TEST_ROOT            = "/URD_Database_Test"

_DOC_TABLE           = "Documents"
_STATUS_FIELD        = "save_status"

STATUS_PENDING   = "pending"
STATUS_SCHEDULED = "scheduled"
STATUS_ERROR     = "error"
STATUS_COLLISION = "collision"
STATUS_COMPLETE  = "complete"

_DEFAULT_BATCH       = 20       # documents saved per heartbeat
_DEFAULT_PAUSE       = 2.0      # seconds between files
_DOWNLOAD_TIMEOUT    = 60       # seconds, per read on the wiki download
_DOWNLOAD_CHUNK      = 1 << 20

_SCRATCH_PREFIX      = "bd_ftp_save_"
_DEFAULT_MIN_FREE_GB = 5        # scratch space always left free, beyond the file itself
_STALE_SCRATCH_AGE   = 6 * 3600 # seconds; older bd_ftp_save_* files are leftovers
_REPO_ROOT           = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_USER_AGENT          = "BirddogBot/1.0 (non-commercial research, contact: birddogpound@gmail.com)"

# characters not allowed in a target folder or file name
_BAD_NAME_CHARS = set('/\\:*?"<>|') | {chr(c) for c in range(32)}


def _sftp_not_found(e):
    """True for the "nothing there" answers, which say nothing about load."""
    if isinstance(e, FileNotFoundError) or getattr(e, "errno", None) == 2:
        return True
    return (isinstance(e, OSError) and getattr(e, "errno", None) is None
            and str(e).lower().startswith("folder not found"))


class _ThrottledSFTP:
    """
    An SFTP client whose every call waits for the shared throttle first, so a
    run can never fire requests at the server faster than its profile allows.
    "Not found" answers count as normal; other errors are reported, which
    makes the throttle back off. Attributes that aren't methods pass through.
    """
    def __init__(self, sftp, key):
        self._sftp = sftp
        self._key = key

    def __getattr__(self, name):
        attr = getattr(self._sftp, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            with THROTTLE.acquire(self._key):
                try:
                    result = attr(*args, **kwargs)
                except Exception as e:
                    if _sftp_not_found(e):
                        THROTTLE.report_http(self._key, 200)
                    elif isinstance(e, PermissionError):
                        THROTTLE.report_http(self._key, 403)
                    else:
                        THROTTLE.report_exception(self._key)
                    raise
            THROTTLE.report_http(self._key, 200)
            return result
        return call


class SavePathError(ValueError):
    """The Document's fields don't give a usable target path."""


class _Transient(Exception):
    """A failure worth retrying next run; the row stays "scheduled"."""


def scratch_dir_from(config):
    """
    The scratch folder for downloads: the config's "scratch_dir"; a relative
    path is taken from the repo root.
    The folder (and any missing parents) is created if it doesn't exist, since
    a deploy may replace the repo folder. Raises ConfigError when it isn't
    set, can't be created, or can't be written to.
    """
    path = (config.get("scratch_dir") or "").strip()
    if not path:
        raise ConfigError(
            'ftp_config: set "scratch_dir" to a folder for downloads')
    path = os.path.abspath(os.path.join(_REPO_ROOT, os.path.expanduser(path)))
    if not os.path.isdir(path):
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            raise ConfigError(f"scratch folder {path} can't be created: {e}") from e
        _logger.info(f"FTPSaveManager: created scratch folder {path}")
    if not os.access(path, os.W_OK | os.X_OK):
        raise ConfigError(f"scratch folder {path} isn't writable")
    return path


# ---------------------------------------------------------------------------
# Target path

def default_filename(label):
    """'DACHKO/R-5899/4/422' -> 'DACHKO-R-5899-4-422' (same rule as the importer)."""
    return (label or "").strip().lstrip("/").replace("/", "-")


def _check_name(kind, value):
    if not value:
        raise SavePathError(f"missing {kind}")
    if value in (".", "..") or any(ch in _BAD_NAME_CHARS for ch in value):
        raise SavePathError(f"invalid character in {kind}: {value!r}")
    if not value.isascii():
        raise SavePathError(f"{kind} is not romanized: {value!r}")


def target_path(doc):
    """
    The SFTP path a Document is saved to: /<root_label>/<filename>.pdf.

    Raises SavePathError when root_label or the filename is missing or unusable.
    """
    root = (doc.get("root_label") or "").strip()
    _check_name("root_label", root)
    name = (doc.get("filename") or "").strip() or default_filename(doc.get("label"))
    if name.lower().endswith(".pdf"):
        name = name[:-4]
    _check_name("filename", name)
    return f"/{root}/{name}.pdf"


def normalize_root(root):
    """
    The folder that target paths are placed under: "/" (the site's top level)
    or "/A/B" for a test folder such as "/URD_Database_Test". Raises
    SavePathError for a root that isn't a plain absolute folder path.
    """
    root = (root or "/").strip()
    if not root.startswith("/"):
        root = "/" + root
    parts = [p for p in root.split("/") if p]
    for part in parts:
        _check_name("root folder", part)
    return "/" + "/".join(parts)


def _under_root(root, path):
    return path if root == "/" else root + path


# ---------------------------------------------------------------------------
# Manager

class FTPSaveManager(_SFTPConnectionMixin, HeartbeatManager):
    def __init__(self, db, config_path=_FTP_CONFIG_PATH, dry_run=False,
                 batch=_DEFAULT_BATCH, pause=_DEFAULT_PAUSE, root=TEST_ROOT):
        self._db = db
        self._root = normalize_root(root)
        self._config = _load_ftp_config(config_path)
        self._scratch = scratch_dir_from(self._config)
        self._min_free = int(float(self._config.get("scratch_min_free_gb", _DEFAULT_MIN_FREE_GB))
                             * (1 << 30))
        self._dry_run = dry_run
        self._batch = int(batch)
        self._pause = float(pause)
        self._throttle_key = f"{self._config['host']}:sftp"
        self._last_file_at = None   # monotonic time the last file finished
        self._client = None
        self._sftp = None
        self._connected_at = 0.0
        _logger.info(
            f"FTPSaveManager: host={self._config['host']} batch={self._batch} "
            f"dry_run={self._dry_run} root={self._root} scratch={self._scratch}"
        )
        super().__init__(interval=float(self._config["heartbeat_interval"]))

    @property
    def root(self):
        return self._root

    @property
    def dry_run(self):
        return self._dry_run

    def _connect(self):
        # a new connection counts as a request too: the server resets rapid
        # reconnects (the mixin also retries with its own backoff)
        with THROTTLE.acquire(self._throttle_key):
            try:
                super()._connect()
            except Exception:
                THROTTLE.report_exception(self._throttle_key)
                raise
        THROTTLE.report_http(self._throttle_key, 200)

    def _wait_between_files(self):
        """The pause between two files, also across batches and runs."""
        if self._pause and self._last_file_at is not None:
            wait = self._pause - (time.monotonic() - self._last_file_at)
            if wait > 0:
                time.sleep(wait)

    def stop(self):
        super().stop()
        self._close_connection()

    # -- heartbeat --------------------------------------------------------

    def heartbeat(self):
        # like FTPSiteManager: never keep a connection between heartbeats,
        # jewishgen drops idle connections within a minute or two.
        try:
            self.run_batch()
        finally:
            self._close_connection()

    def run_batch(self):
        """
        One pass: save up to `batch` scheduled Documents. Returns a dict of
        counts by outcome; "retry" counts rows left "scheduled" after a
        transient failure.
        """
        counts = {STATUS_COMPLETE: 0, STATUS_COLLISION: 0, STATUS_ERROR: 0,
                  "retry": 0, "dry_run": 0}
        if self._db is None:
            return counts
        self._remove_stale_scratch()

        try:
            docs, _ = self._db.scan(
                _DOC_TABLE, where=(_STATUS_FIELD, "eq", STATUS_SCHEDULED), limit=self._batch,
                fields=["Id", "url", "label", "root_label", "filename"],
            )
        except Exception as e:
            _logger.warning(f"FTPSaveManager: scheduled scan failed: {e}")
            return counts
        if not docs:
            return counts

        try:
            sftp = _ThrottledSFTP(self._ensure_connection(), self._throttle_key)
        except Exception as e:
            _logger.warning(f"FTPSaveManager: SFTP connect failed: {e}")
            counts["retry"] += len(docs)
            return counts

        for i, doc in enumerate(docs):
            self._wait_between_files()
            try:
                outcome = self._save_one(sftp, doc)
            except (OSError, paramiko.SSHException, EOFError) as e:
                if self._is_transport_error(e):
                    _logger.warning(
                        f"FTPSaveManager: connection lost at {doc.get('url')}: {e}; "
                        "resuming next run"
                    )
                    self._close_connection()
                    counts["retry"] += len(docs) - i
                    break
                outcome = self._finish(doc, STATUS_ERROR, f"SFTP error: {e}")
            finally:
                self._last_file_at = time.monotonic()
            counts[outcome] += 1

        _logger.info(
            "FTPSaveManager: run - "
            + ", ".join(f"{k}={v}" for k, v in counts.items() if v)
        )
        return counts

    # -- one document -----------------------------------------------------

    def _finish(self, doc, status, message=None):
        """Record the outcome on the Document (unless dry run) and log the
        reason; returns status."""
        log = f"FTPSaveManager: {doc.get('url')} -> {status}" + (f" ({message})" if message else "")
        if self._dry_run:
            _logger.info(f"[dry run] {log}")
            return "dry_run"
        _logger.info(log)
        # update(), never write(): a status change must not create a Document
        self._db.update(_DOC_TABLE, [
            {"url": doc["url"], _STATUS_FIELD: status}
        ])
        return status

    def _save_one(self, sftp, doc):
        url = doc.get("url")
        try:
            path = _under_root(self._root, target_path(doc))
        except SavePathError as e:
            return self._finish(doc, STATUS_ERROR, str(e))

        host, title = _parse_wiki_page_url(url)
        if not host:
            return self._finish(doc, STATUS_ERROR, "not a wiki file URL")
        if not title.lower().endswith(".pdf"):
            return self._finish(doc, STATUS_ERROR, "not a PDF; conversion not yet supported")

        try:
            info = _wiki_file_info(host, title)
        except _FingerprintUnavailable as e:
            _logger.warning(f"FTPSaveManager: wiki lookup failed for {url}: {e}; retrying next run")
            return "retry"
        if info is _WIKI_GONE:
            return self._finish(doc, STATUS_ERROR, "file no longer exists on the wiki")
        direct_url, size, sha1 = info

        existing = self._stat(sftp, path)
        if existing is not None:
            return self._handle_existing(sftp, doc, path, existing)

        free = shutil.disk_usage(self._scratch).free
        if size + self._min_free > free:
            return self._finish(
                doc, STATUS_ERROR,
                f"not enough scratch space for {_gb(size)} (free {_gb(free)}, keeping "
                f"{_gb(self._min_free)} spare); save this file by hand")

        if self._dry_run:
            _logger.info(f"[dry run] FTPSaveManager: would save {url} ({size} bytes) to {path}")
            return "dry_run"

        tmp = None
        try:
            try:
                tmp, fp = self._download(direct_url, size, sha1)
            except _Transient as e:
                _logger.warning(f"FTPSaveManager: download failed for {url}: {e}; retrying next run")
                return "retry"
            except ValueError as e:
                return self._finish(doc, STATUS_ERROR, str(e))

            self._ensure_folder(sftp, _parent(path))
            part = path + ".part"
            sftp.put(tmp, part)
            if self._stat(sftp, path) is not None:
                # someone else saved to the same path while we were uploading
                self._remove_quietly(sftp, part)
                return self._finish(doc, STATUS_COLLISION, f"file appeared at {path} during upload")
            sftp.rename(part, path)
            st = sftp.stat(path)
            if st.st_size != size:
                return self._finish(
                    doc, STATUS_ERROR,
                    f"uploaded size {st.st_size} != expected {size}; check {path}")
        finally:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

        self._record_ftp_row(doc, path, size, st.st_mtime, fp)
        return self._finish(doc, STATUS_COMPLETE, path)

    def _handle_existing(self, sftp, doc, path, st):
        """A file is already at the target path: complete if identical, else collision."""
        try:
            remote_fp = _fp_ftp(sftp, path, st.st_size)
            wiki_fp = _fp_wiki(doc["url"])
        except _FingerprintUnavailable as e:
            _logger.warning(f"FTPSaveManager: fingerprint unavailable for {doc['url']}: {e}; retrying next run")
            return "retry"
        if wiki_fp is not None and remote_fp == wiki_fp:
            if not self._dry_run:
                self._record_ftp_row(doc, path, st.st_size, st.st_mtime, remote_fp)
            return self._finish(doc, STATUS_COMPLETE, f"{path} (already on server)")
        return self._finish(doc, STATUS_COLLISION, f"a different file exists at {path}")

    # -- helpers ------------------------------------------------------------

    @staticmethod
    def _stat(sftp, path):
        """sftp.stat, or None when nothing exists at path."""
        try:
            return sftp.stat(path)
        except FileNotFoundError:
            return None
        except IOError as e:
            if e.errno == 2:
                return None
            # when the parent folder is missing too, the jewishgen server sends
            # a generic failure with no errno: "Folder not found: <path>"
            if e.errno is None and str(e).lower().startswith("folder not found"):
                return None
            raise

    def _ensure_folder(self, sftp, folder):
        if folder in ("", "/") or self._stat(sftp, folder) is not None:
            return
        self._ensure_folder(sftp, _parent(folder))
        sftp.mkdir(folder)
        _logger.info(f"FTPSaveManager: created folder {folder}")

    @staticmethod
    def _remove_quietly(sftp, path):
        try:
            sftp.remove(path)
        except Exception:
            pass

    def _download(self, direct_url, size, sha1):
        """
        Stream the wiki file to a file in the scratch folder. Returns
        (tmp_path, content_fp). Raises _Transient for network failures,
        ValueError if the file doesn't match the size / SHA-1 the wiki reported
        or the scratch folder fills up. The file is removed on any failure.
        """
        fd, tmp = tempfile.mkstemp(prefix=_SCRATCH_PREFIX, suffix=".pdf", dir=self._scratch)
        digest = hashlib.sha1()
        written = 0
        ok = False
        try:
            try:
                # the shared throttle's upload.wikimedia.org profile, held for
                # the whole download so files come down one or two at a time
                with THROTTLE.acquire(direct_url), \
                     requests.get(direct_url, stream=True, timeout=_DOWNLOAD_TIMEOUT,
                                  headers={"User-Agent": _USER_AGENT}) as resp:
                    THROTTLE.report_http(direct_url, resp.status_code,
                                         getattr(resp, "headers", None))
                    if resp.status_code in (429,) or resp.status_code >= 500:
                        raise _Transient(f"HTTP {resp.status_code}")
                    if resp.status_code != 200:
                        raise ValueError(f"download failed: HTTP {resp.status_code}")
                    with os.fdopen(fd, "wb") as out:
                        fd = None
                        for chunk in resp.iter_content(_DOWNLOAD_CHUNK):
                            out.write(chunk)
                            digest.update(chunk)
                            written += len(chunk)
            except requests.exceptions.RequestException as e:
                THROTTLE.report_exception(direct_url)
                raise _Transient(str(e)) from e
            except OSError as e:
                if e.errno == errno.ENOSPC:
                    raise ValueError("scratch folder ran out of space during the download") from e
                raise
            if written != size:
                raise ValueError(f"downloaded {written} bytes, wiki reports {size}")
            if sha1 and digest.hexdigest() != sha1:
                raise ValueError("downloaded file does not match the wiki's SHA-1")
            fp = _local_fp(tmp, size)
            ok = True
            return tmp, fp
        finally:
            if fd is not None:
                os.close(fd)
            if not ok:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    def _remove_stale_scratch(self):
        """Delete this job's downloads left behind by a run that crashed. Only
        old files are removed, so a second copy of the job running at the same
        time (e.g. --stage and --prod) keeps its file."""
        cutoff = time.time() - _STALE_SCRATCH_AGE
        try:
            names = os.listdir(self._scratch)
        except OSError as e:
            _logger.warning(f"FTPSaveManager: can't list scratch folder {self._scratch}: {e}")
            return
        for name in names:
            if not name.startswith(_SCRATCH_PREFIX):
                continue
            full = os.path.join(self._scratch, name)
            try:
                if os.path.isfile(full) and os.path.getmtime(full) < cutoff:
                    os.unlink(full)
                    _logger.info(f"FTPSaveManager: removed leftover download {full}")
            except OSError as e:
                _logger.warning(f"FTPSaveManager: can't remove {full}: {e}")

    def _record_ftp_row(self, doc, path, size, mtime, fp):
        """Write the FTP Site row for a saved file and link it to the Document."""
        p = PurePosixPath(path)
        row_id = self._db.write(_FTP_TABLE, {
            "path": path,
            "filename": p.name,
            "folder": _parent(path),
            "suffix": "pdf",
            "type": "file",
            "size": int(size),
            "mtime": _utc_mtime(mtime),
            "depth": _depth(path),
            "content_fp": fp,
            "match_checked": True,
        })
        if row_id and doc.get("Id"):
            current = set(self._db.get_links(_FTP_TABLE, _FTP_LINK_FIELD, row_id))
            if doc["Id"] not in current:
                self._db.create_links(_FTP_TABLE, _FTP_LINK_FIELD, row_id, [doc["Id"]])


def _gb(n):
    return f"{n / (1 << 30):.1f} GB"


def _local_fp(path, size):
    """Content fingerprint of a local file, built the same way as _fp_ftp."""
    with open(path, "rb") as f:
        if size <= 2 * _FP_CHUNK:
            blob = f.read()
            return _content_fp(size, blob, blob)
        head = f.read(_FP_CHUNK)
        f.seek(size - _FP_CHUNK)
        tail = f.read(_FP_CHUNK)
    return _content_fp(size, head, tail)
