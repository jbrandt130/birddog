# Plan: a job to save documents to the FTP site

Status: first version built (PDF copy only). On 2026-12-17 one PDF was uploaded from a local database to `/URD_Database_Test` on the real SFTP site, verified against the wiki's SHA-1, and then deleted. Not yet run against staging or production. Code: `birddog/ftp_save.py`, `utility/ftp_save.py`, `test/test_ftp_save.py`.

The existing `FTPSiteManager` (`birddog/ftp.py`) already syncs in one direction: it lists the SFTP site into the **FTP Site** table and links each PDF to the matching row in **Documents**. This job covers the other direction: copying documents that have been scheduled for saving up to the SFTP site.

## Rules from JewishGen

- **Decision to save:** a person sets `process_code = "save"` and `index_process_type` to one of `internally_indexed`, `externally_indexed` or `not_indexed`. This is only a decision; it does not transfer the file.
- **Folder:** a top-level folder named after the archive, taken from the document's `root_label` field (e.g. `DACHKO`, `DAVO`).
- **File name:** the document's `filename` field plus `.pdf`. Its default is the romanized document label with `/` replaced by `-`. The workflow may override it, e.g. for several tomes of one case or several versions of the same file.
- **Example:** label `DACHKO/R-5899/4/422` → `/DACHKO/DACHKO-R-5899-4-422.pdf`.
- **Format:** everything is saved as PDF. Non-PDF sources (djvu, jpg pages) are converted, and cases split across several PDFs are combined into one (mostly in DAHEO archives). **The first version only copies PDF files; conversion comes later.**
- **Status:** the field `save_status` on Documents:

| Value | Meaning | Set by |
|---|---|---|
| (blank) | not marked for save, or imported as already saved under the old process | importer |
| `pending` | marked for save, waiting for the go-ahead | Documents tab ("save" action, "unschedule") |
| `scheduled` | go-ahead given; the job should save it | Documents tab ("schedule", doc_admin only) |
| `error` | something went wrong; not saved | this job |
| `collision` | a file already exists at the target location; not saved | this job |
| `complete` | saved successfully | this job |

## What already exists in the code

- `root_label`, `process_code` and `filename` are filled in by the spreadsheet importer (`birddog/database_importer.py`) and by `refresh_doc_lookups` (`birddog/database_updater.py`).
- `save_status` and `index_process_type` are defined in `utility/specs/` (`documents_save_status.json`, `documents_index_process_type.json`) and created by `utility/initialize_db.py`.
- The **Documents tab** (`birddog/documents.py`) owns the workflow up to `scheduled`: the "save" action sets `pending` with an `index_process_type`; a doc_admin's "schedule" / "unschedule" moves a document between `pending` and `scheduled`; `error` and `collision` can be rescheduled (after a filename change, for a collision) or rejected.

## 1. Which documents to save

The job only takes Documents with **`save_status = scheduled`**, filtered directly (no NocoDB view is needed). It never sets `pending` or `scheduled`, and never touches a "save" document whose `save_status` is blank.

Each row leaves the queue as soon as its status changes, so the job never needs to remember what it has done. Rows marked `error` or `collision` stay out of the queue until a doc_admin reschedules them.

## 2. Target path

`target_path()` in `birddog/ftp_save.py`:

```
target_path(doc) = "/" + doc.root_label + "/" + (doc.filename or default_filename(doc.label)) + ".pdf"
default_filename(label) = label.replace("/", "-")
```

Checks before saving; any failure sets `save_status = error`:

- `root_label` and the filename are present.
- Neither contains `/`, `\`, `:`, `*`, `?`, `"`, `<`, `>`, `|` or control characters.
- Both are romanized (ASCII). A Cyrillic label is an error rather than being transliterated.
- A filename that already ends in `.pdf` isn't given a second one.

## 3. The save job

`FTPSaveManager` in `birddog/ftp_save.py`, using the shared SFTP connection code. Each batch (20 documents by default) it:

1. Takes the next scheduled Documents.
2. For each one:
   1. Works out the target path (section 2).
   2. **Non-PDF sources:** sets `error` ("not a PDF; conversion not yet supported").
   3. **File gone from the wiki:** sets `error`.
   4. **A file already exists at the target path:**
      - the same file (same size and content fingerprint as the wiki's), e.g. saved by hand earlier or by a run that stopped before recording it: sets **`complete`** ("already on server") and links it;
      - a different file: sets **`collision`**. It never overwrites.
   5. **Checks there's room** in the scratch folder for the file plus a safety margin (5 GB by default). If not, sets `error` ("not enough scratch space … save this file by hand") without downloading anything.
   6. Downloads the file from the wiki into the scratch folder, checking size and SHA-1 against what the wiki reports, so nothing reaches the server until the whole file has been verified. The download is deleted afterwards, and on any failure.
   7. Creates the archive folder on the server if it's missing.
   8. Uploads as `<target>.part`, then renames it to the target name, so a half-finished upload never appears under the real name.
   9. Writes the FTP Site row and links it to the Document straight away (the fingerprint is already known), then sets **`complete`**.
   10. Any other failure sets **`error`**.
3. A temporary problem (the wiki not answering, a dropped SFTP connection) leaves the document `scheduled` for the next run.

**Scratch folder:** downloads go to a dedicated folder, not `/tmp`, because the AWS instance's `/tmp` is small. It's set by `"scratch_dir"` in `resources/ftp_config.json`: `var/ftp_scratch`, inside the repo and ignored by git, so it works wherever the app is installed. A relative path is taken from the repo root; an absolute path also works. The job creates the folder if it's missing, for example after a deploy replaces the app's folder, and won't start if it can't create it or write to it. `"scratch_min_free_gb"` (default 5) is the space always left free, so a large file can't fill the volume the app runs on. The job only touches its own files (`bd_ftp_save_*`), and removes any of them older than 6 hours, left by a run that crashed, so the folder can be shared with other jobs such as format conversion later.

**Error reasons** are written to the job's log only: Documents has no field for them, and status writes contain just `url` and `save_status`. If doc_admins need to see reasons in the Documents tab, the reason could be appended to `comments`; check with the Documents tab's author first, since that tab manages `comments` too.

**Running it:** `utility/ftp_save.py`, a standalone script (not part of the web app):

```
.venv/bin/python utility/ftp_save.py --stage --dry-run --once   # log what would happen; change nothing
.venv/bin/python utility/ftp_save.py --local --once             # one cycle, into the test folder
.venv/bin/python utility/ftp_save.py --prod --once              # LIVE folders, one cycle (for cron / launchd)
.venv/bin/python utility/ftp_save.py --prod                     # LIVE folders, every hour, forever
```

Options: `--interval` (seconds between cycles, default 3600), `--max` (documents per cycle, default 200), `--batch` (default 20).

**Test folder:** this is the default. `--local` and `--stage` always save under `/URD_Database_Test` instead of the top level, and only `--prod` can save to the live archive folders. Files go to e.g. `/URD_Database_Test/DAHMO/<filename>.pdf`. Archive folders are created inside it, collisions are checked there, and the FTP Site row records the test path. `--root` can pick a folder inside the test folder; with `--local` and `--stage`, anything outside it is refused. `--root` with `--prod` is refused unless `--allow-root-on-prod` is also given, so test uploads can't be recorded in the production database by accident.

**The sweep must skip the test folder first.** The inventory sweep (`FTPSiteManager`) in the staging and production apps walks the whole site. A test upload is a real Commons file, so the sweep would link it to the real Document, and the link policy could mark that Document `complete` or flag an anomaly. `resources/ftp_config.json` therefore has `"exclude_paths": ["/URD_Database_Test"]` (commit d409076): the sweep never lists, records or links anything in an excluded folder, and removes rows recorded there before the folder was excluded. Deploy this setting to staging and production **before** the first test upload.

```
.venv/bin/python utility/ftp_save.py --local --dry-run --once
.venv/bin/python utility/ftp_save.py --local --once
```

## 4. Safety measures

- **Dry-run mode** (`--dry-run`) logs what would be saved and the target paths, and writes nothing to the database or the server. Run it first and have someone check the paths.
- **Never overwrite:** a different existing file is always a `collision`. The upload is also re-checked just before the rename.
- **Request throttling:** every request to the SFTP server (each stat, mkdir, upload, rename, remove or file open, and each new connection) waits its turn in the app's shared throttle, `birddog.fetch.THROTTLE`, under a new `sftp.jewishgen.org:sftp` profile: one request at a time, about 1 per second (at most 2), and slower after errors, with longer cooldowns when errors come in a burst. "Not found" answers count as normal. Downloads from the wiki now use the existing `upload.wikimedia.org:api` profile too; before, they bypassed it. The throttle's periodic report in the log shows both.
- **Limits:** documents per batch and per cycle, and a 2-second pause between files, which now also applies between batches.
- **One connection per cycle**, rather than one per batch, because the server resets rapid reconnects.
- The throttle works within one process. Two copies of the job running at once (say `--stage` and `--prod`) would each keep to the limit separately.
- **A summary after each batch** (complete, error, collision, retry) in the log. Email isn't built.

## 5. Tests

`test/test_ftp_save.py`, unit tests against a fake SFTP server, database and wiki: the path rule (the DACHKO example, overridden filenames, `.pdf.pdf`, bad characters, Cyrillic), saving and linking, large-file fingerprints, `pending` and blank documents left alone, status writes containing only `save_status`, collisions, identical existing files, non-PDF sources, files gone from the wiki, a wiki outage, a dropped connection, two documents with the same target, dry-run, the scratch folder (required; created when missing, also after a deploy; a folder that can't be created or written to; absolute and relative paths, the free-space check and its margin, disk full during a download, leftover cleanup that spares recent and other jobs' files), downloads checked against the real download code with the network blocked, request throttling (every SFTP call and each connection takes a turn, "not found" isn't counted as a failure, the wiki download uses its profile, the pause between batches, and the real throttle spacing calls out), a missing archive folder, the test folder default (only `--prod` reaches the live folders), and the download checks.

## 6. Related fix (not done)

Close the same-size gap in the existing matching: wipe an FTP file's saved fingerprint (`content_fp`) when its `mtime` changes during the inventory sweep. Otherwise a file replaced on the server by a different file of exactly the same size keeps its old fingerprint.

## 7. Changes to existing code

- **`birddog/ftp.py`:** the SFTP connection methods (`_connect`, `_open_client`, `_ensure_connection`, `_close_connection`, `_connection_alive`, `_is_transport_error`) moved unchanged from `FTPSiteManager` into a shared `_SFTPConnectionMixin`, used by both jobs. The existing `test/test_ftp.py` passes unchanged.
- **`birddog/fetch.py`:** one new throttle profile, `sftp.jewishgen.org:sftp`. Nothing else in that file changes.
- Nothing else. The job calls existing code as is: the database layer (`scan`, `write`, `get_links`, `create_links`) and, from `birddog/ftp.py`, `_load_ftp_config`, `_wiki_file_info`, `_fp_ftp`, `_fp_wiki` and `_content_fp`.

**Interactions that need no change**

- The inventory sweep later finds the uploaded file and updates the same FTP Site row (rows are keyed by `path`), so nothing is duplicated.
- If the database updater later rewrites the Document, `on_documents_changed` re-checks the link; the file is identical, so the link stays.

**Documents saved under the old process** have `process_code = save` and a blank `save_status`, so the job never picks them up. If one is scheduled anyway and its file is already on the server, it's marked `complete` rather than `collision`.

## 8. Before the first real run

1. Check that the job can create and write `var/ftp_scratch` in the app's folder on the AWS instance's root volume (about 26 GB free), or change `scratch_dir` to a folder it can.
2. An SFTP account with permission to write files. `resources/ftp_config.json` currently has the account used for the inventory sweep, which may not be allowed to write.
3. A dry run against staging, with the target paths checked by someone who knows the folder layout.
4. A decision on where the job runs (cron / launchd on a server, or by hand).

## 9. Later: format conversion

Convert djvu and image sources to PDF, and combine cases split over several PDFs into one. That needs a way to record which Documents make up one saved file. `birddog/download_convert_to_pdf.py` already turns a set of images into one PDF and could be a starting point.

## Remaining questions for JewishGen

1. Does the BirdDog SFTP account have permission to write files, or would they need to set that up?
2. Can labels contain Cyrillic? The job currently treats that as an error rather than transliterating.
3. When a wiki document changes after it was saved, what should happen? Under these rules the new version would be a `collision` unless someone gives it a new `filename`.
4. Can `process_code` be changed away from "save" after saving, and if so, should the FTP file be removed? (The job never deletes anything.)
5. Should error reasons be visible in the Documents tab (e.g. appended to `comments`)?
