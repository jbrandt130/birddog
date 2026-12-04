# Plan: a job to save documents to the FTP site

Status: proposal only, not built.

The existing `FTPSiteManager` (`birddog/ftp.py`) already syncs in one direction: it lists the SFTP site into the **FTP Site** table and links each PDF to the matching row in **Documents**. This plan covers the other direction: copying documents that have been chosen for saving up to the SFTP site.

## Rules from JewishGen

- **Decision to save:** a person sets `process_code = "save"` and `index_process_type` to one of `internally_indexed`, `externally_indexed` or `not_indexed`. This is only a decision; it does not transfer the file.
- **Folder:** a top-level folder named after the archive, taken from the document's `root_label` field (e.g. `DACHKO`, `DAVO`).
- **File name:** the document's `filename` field plus `.pdf`. Its default is the romanized document label with `/` replaced by `-`. The workflow may override it, e.g. for several tomes of one case or several versions of the same file.
- **Example:** label `DACHKO/R-5899/4/422` → `/DACHKO/DACHKO-R-5899-4-422.pdf`.
- **Format:** everything is saved as PDF. Non-PDF sources (djvu, jpg pages) are converted, and cases split across several PDFs are combined into one (mostly in DAHEO archives). **The first version only copies PDF files; conversion comes later.**
- **Status:** a new, internally managed field `save_status`:

| Value | Meaning |
|---|---|
| `pending` | marked for save, waiting for the go-ahead |
| `scheduled` | go-ahead given; the job should save it |
| `error` | something went wrong; not saved |
| `collision` | a file already exists at the target location; not saved |
| `complete` | saved successfully |

## What already exists in the code

- `root_label`, `process_code` and `filename` are already filled in when spreadsheets are imported (`birddog/database_importer.py`, around lines 1265 and 1671–1705).
- `index_process_type` and `save_status` don't appear anywhere in the code yet. `save_status` needs adding to the Documents table in NocoDB (as a single-select with the five values above).

## 1. Which documents to save

Two NocoDB views on Documents:

- **"BD:Save Pending"**: `process_code = save`, `index_process_type` is one of the three values, and `save_status` is empty. The job sets these to `pending`.
- **"BD:Save Scheduled"**: `save_status = scheduled`. This is the job's work queue.

Each row leaves the queue view as soon as its status changes, so the job never needs to remember what it has done. Rows marked `error` or `collision` stay out of the queue until a person looks at them and sets them back to `scheduled`.

**Open question:** who or what moves a row from `pending` to `scheduled`? A person in NocoDB, a button in BirdDog, or automatically (for example, all pending rows once a day)?

## 2. Target path

One small function, with its own tests:

```
target_path(doc) = "/" + doc.root_label + "/" + (doc.filename or default_filename(doc.label)) + ".pdf"
default_filename(label) = label.replace("/", "-")
```

Checks before saving; any failure sets `save_status = error` with a reason:

- `root_label` is present and is a known archive.
- The filename contains no `/` and no characters the server rejects.
- The label is already romanized (Latin characters). If labels can still contain Cyrillic, decide whether the job should transliterate or treat it as an error.
- The filename doesn't already end in `.pdf`, so the result is never `….pdf.pdf`.

## 3. The save job

A new `FTPSaveManager(HeartbeatManager)` in `birddog/ftp.py`, built on the existing SFTP connection code. On each run it would:

1. Move newly decided rows to `pending` (the "BD:Save Pending" view).
2. Take a small batch, around 20 rows, from "BD:Save Scheduled".
3. For each row:
   1. Work out the target path (section 2).
   2. **Skip non-PDF sources for now:** set `error` with the reason "conversion not yet supported".
   3. If a file already exists at the target path, set **`collision`** and move on. It never overwrites.
   4. Download the file from the wiki into a temporary file, and check its size and SHA-1 against what the wiki reports.
   5. Create the archive folder on the server if it's missing.
   6. Upload under a temporary name, then rename it to the target name. A half-finished upload never appears under the real name.
   7. Write the FTP Site row and link it to the Document straight away (the fingerprint is already known), then set **`complete`**.
   8. Any other failure sets **`error`**, with the reason kept in a note field so a person can see what happened.

It could run in the app behind a new `_ENABLE_FTP_SAVE` setting that's off by default, or as a step in `utility/ftp_sync.py` after each sweep. The script is preferred, because it's easier to watch and stop.

## 4. Safety measures

- **Dry-run mode** that only logs what it would save, and the target paths it would use. Run that first and have someone check the paths.
- **Never overwrite:** an existing file is always a `collision`, never replaced.
- **Limits** on saves per run and per day, and a pause between files.
- **A summary after each run** (complete, error, collision), written to the logs and optionally emailed.

## 5. Tests

Add upload, folder-creation and rename support to the fake SFTP server in `test/test_ftp.py`. Then test: the path rule (including the DACHKO example and overridden filenames), each status transition, collisions, non-PDF sources, partial failures and dry-run, all without touching the real server.

## 6. Related fix

Close the same-size gap in the existing matching: wipe an FTP file's saved fingerprint (`content_fp`) when its `mtime` changes during the inventory sweep. Otherwise a file replaced on the server by a different file of exactly the same size keeps its old fingerprint.

## 7. Changes to existing code

The job can be almost entirely standalone. Existing code needs at most a couple of small changes, and none of them is strictly required for a first version.

**New code (the bulk of the work)**

- **The save job:** `birddog/ftp_save.py` with `FTPSaveManager` and `target_path()`, run from `utility/ftp_sync.py` or a script of its own such as `utility/ftp_save.py`.
- **Tests:** `test/test_ftp_save.py`.
- **NocoDB setup (not code):** the `save_status` field, a note field for error reasons, and the views "BD:Save Pending" and "BD:Save Scheduled".

**Existing code it calls unchanged**

- **Database layer:** `Database().scan`, `write` and `create_links` to read the queues, set statuses and link the new FTP Site row.
- **From `birddog/ftp.py`:** `_load_ftp_config`, `_wiki_file_info` (direct download link, size and SHA-1) and `_content_fp`. These are module-level functions and can be imported directly, although the leading `_` marks them as internal by convention.
- **Romanization:** `transliterate` in `birddog/utility.py`, if Cyrillic labels need it.

**Small changes that may be needed**

1. **Share the SFTP connection code** (`birddog/ftp.py`). The connect, retry and reconnect logic lives in private methods on `FTPSiteManager` (`_connect`, `_open_client`, `_ensure_connection`). Options: copy it (no change, but two copies to keep in step), subclass `FTPSiteManager` (no change, but awkward), or move it into a small shared class both use: a mechanical refactor of about 100 lines, covered by the existing `test/test_ftp.py`. **Recommended: the shared class.**
2. **Run inside the web app** (`birddog/runtime.py`), only if chosen over a standalone script: an `_ENABLE_FTP_SAVE` setting plus start, hold and release calls, about 15 lines, copying the pattern used for `FTPSiteManager`.
3. **SFTP account** (`resources/ftp_config.json`, configuration). If JewishGen issues a separate account with write permission, add its credentials as a second set of keys or in a separate file.

**Interactions that need no change**

- The inventory sweep later finds the uploaded file and updates the same FTP Site row (rows are keyed by `path`), so nothing is duplicated.
- If the database updater later rewrites the Document, `on_documents_changed` re-checks the link; the file is identical, so the link stays.

**Decision needed: documents saved under the old process**

Spreadsheet imports already set `process_code = save` on documents that were probably uploaded by hand long ago. When the job starts, these would all become `pending`, and if scheduled, most would end up as `collision`. Two options:

- A **one-time script** that sets `save_status = complete` on documents with `process_code = save` that are already linked to an FTP file. Standalone, but the matching job must have caught up first.
- A **small importer change** (`birddog/database_importer.py`) to set `save_status` during imports. Only needed if spreadsheets are still being imported; the October 2026 slides plan a "final import and freeze", so the one-time script is probably enough.

## 8. Later: format conversion

Once basic saving works: convert djvu and image sources to PDF, and combine cases split over several PDFs into one. That needs a way to record which Documents make up one saved file. `birddog/download_convert_to_pdf.py` already turns a set of images into one PDF and could be a starting point.

## Remaining questions for JewishGen

1. Does the BirdDog SFTP account have permission to write files, or would they need to set that up?
2. Who or what changes `pending` to `scheduled`?
3. Are labels always romanized, or can the job meet Cyrillic labels?
4. When a wiki document changes after it was saved, what should happen? Under these rules the new version would be a `collision` unless someone gives it a new `filename`.
5. Can `process_code` be changed away from "save" after saving, and if so, should the FTP file be removed? (This plan never deletes anything.)
