[Help home](README.md)

# Site Administration

*For site admins.*

Site admins can also do everything a doc admin can: [Curating Documents](documents.md), including the save queue, and [Watchlists and Alerts](watchlists.md).

## Granting access

There is no screen in Birddog for granting access yet. Privileges are set by hand:

- **Document privileges** (`doc_check`, `doc_review`, `doc_escalate`, `doc_admin`) are set in the **privileges** field of the user's row in the NocoDB **Birddog Users** table. Rows are keyed by email; a user's row is created, with no privileges, the first time they log in. Leave the field empty to remove curation access.
- **`site_admin`** is stored in the user's account record, not in NocoDB, so admin pages keep working when the database is down. A site admin does not need `doc_admin` in the table; it is implied.

Each environment (STAGE, PROD) has its own table and account records, so grant access on each one separately.

| Privilege | Gives |
|---|---|
| doc_check | Documents tab: check |
| doc_review | Documents tab: check, review |
| doc_escalate | Documents tab: check, review, escalate, anomalies |
| doc_admin | Documents tab: everything, plus save scheduling; Alerts, Watchlists, Archives |
| site_admin | Everything doc_admin gives, plus archive editing, database upload, diagnostics |

Changes take effect within about a minute.

## Editing archives

On the **Archives** tab, site admins can edit each archive's **Label** and **Description**. The save button in the last column turns on once you change a row.

The tab only changes the archive list. To rename an archive everywhere, including the labels already stored on its pages and documents, use the rename utility instead:

1. Pause birddog (`/bad_dog`).
2. Run `venv/bin/python utility/rename_archive.py --prod OLD-LABEL NEW-LABEL` (or `--local` / `--stage`). It shows what it will change and asks you to type the target name to confirm. OLD-LABEL can also be the archive's wiki title.
3. Redeploy birddog, so the service re-reads the archive list.

Labels can't contain spaces or `/`. Document filenames are not changed.

## Database upload

![Database Upload confirmation](images/database_upload_modal.png)

When a database is configured, ![Upload](images/db_upload.png) **Database Upload** on a Browse Wiki page uploads that page to the database. Tick **Include subordinate pages** to upload everything under it as well. Progress is shown on **DB Status**.

## Diagnostics

These links open in a new tab:

- **Logs** -- recent service log entries. Choose how many in **Show latest** and click **Refresh**; the page does not update on its own.

  ![Birddog Logs](images/logs.png)

- **Usage** -- service usage by resource (translation, database, storage, etc.). Choose a time range; tick **Summarize By Resource** for totals. Long ranges are slow and can time out.

  ![Service usage](images/usage.png)

- **DB Status** -- active database tasks with their kind, description, size, progress, and whether they include subordinate pages.

  ![DB Status](images/db_status.png)

  Each task has a **Cancel** button. **Only cancel a task if you know what you are doing**: cancelling an upload partway through can leave the database inconsistent.
