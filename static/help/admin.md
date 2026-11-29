[Help home](README.md)

# Site Administration

*For site admins.*

Site admins also have everything in [Watchlists and Alerts](watchlists.md).

## Granting access

<!-- TODO: describe how privileges are granted (Birddog Users table in NocoDB for doc_*; site_admin in the account record) -->

| Privilege | Gives |
|---|---|
| doc_check | Documents tab: check |
| doc_review | Documents tab: check, review |
| doc_escalate | Documents tab: check, review, escalate, anomalies |
| doc_admin | Documents tab: everything, plus save scheduling; Alerts, Watchlists, Archives |
| site_admin | Alerts, Watchlists, Archives editing, database upload, diagnostics |

Changes take effect within about a minute.

## Editing archives

On the **Archives** tab, site admins can edit each archive's **Label** and **Description**. The save button in the last column turns on once you change a row.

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
