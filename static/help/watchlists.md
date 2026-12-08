[Help home](README.md)

# Watchlists and Alerts

*For doc admins and site admins.*

Birddog can watch archives for edits on WikiSource and alert you to pages that changed, so you can review each change and mark it resolved.

## Adding an archive to your watchlist

![Add archive](images/add_archive_2.png)

On the **Watchlists** tab, click ![Add](images/plus_button.png) **Add**, choose an archive and a cutoff date, then click **Add**. Birddog reports changes on or after the cutoff date. Collecting the first set of changes takes a few seconds.

Each watched archive shows when it was last checked and its cutoff date, with two buttons:

- ![Reload](images/reload_button.png) **Check Updates** -- check this archive for new changes now.
- ![Delete](images/delete_button.png) **Remove** -- stop watching it. Your resolve history for that archive is lost.

## Reviewing alerts

![Alerts](images/alerts.png) <!-- TODO new screenshot: flat table with checkboxes -->

The **Alerts** tab lists your unresolved page changes, grouped by watched archive (click an archive's name to collapse or expand it). Each row shows the page, when it changed, the wiki user who changed it, when you last resolved it ("never" if you haven't), and the cutoff. A NEW badge marks a newly created page; MINOR marks a change that does not affect anything Birddog tracks. Birddog checks all your archives when you log in; ![Reload](images/reload_button.png) checks again.

For each change:

- Click the row to open the page in Browse Wiki, showing what changed.
- Click a parent name in the label (archive, fond or opus) to open that page in Browse Wiki.
- ![Documents](images/alert_documents_icon.png) <!-- TODO --> opens the Documents tab for that page *(if you curate documents)*.
- ![Resolve](images/check_button.png) **Mark Resolved** resolves it, along with any unresolved changes on pages under it.

To resolve several at once, tick them and click **Resolve Selected**. Shortcuts: the header checkbox selects everything, the button on an archive's group row selects all of that archive, and the button beside a row selects it and everything else under the same parent.

A row saying the archive was moved means the watched archive itself was renamed on the wiki. Resolving it removes it from your watchlist; add the new archive to keep watching.

**Hide minor changes** hides the MINOR rows. A note shows how many are hidden.

### Undoing a resolve

Resolves you make in this session appear under **Recently Resolved**. Click **Undo** to bring those changes back. This list is cleared when you log out or reload.

## Resolving from Browse Wiki

When you open a changed page, the RESOLVE PENDING badge shows it still has an unresolved change. ![Resolve](images/check_button.png) **Mark Resolved** resolves it and everything under it, and ![Next Unresolved](images/next_unresolved_button.png) **Next Unresolved** jumps to the next change in the same order as the Alerts list.

## Archives

![Archives tab](images/archives_tab.png)

The **Archives** tab lists every archive Birddog knows about. Click a row to open it in Browse Wiki, or **View Source** to open it on WikiSource. Site admins can edit the label and description here; see [Site Administration](admin.md).

An archive page that now just redirects to another page is listed greyed out with a **redirect** badge and its target. Clicking it opens the target. Redirects are left out of the archive lists in Browse Wiki and the watchlist **Add** dialog, since watching a redirect would only cover the redirect page itself; watch its target instead. Birddog rechecks for redirects about once an hour.

## Exporting a spreadsheet

![Export dialog](images/export_modal.png)

On any Browse Wiki page, ![Download](images/download.png) **Download Spreadsheet** opens the export dialog. Choose a page type template, map each export column (ID, Description, Date, etc.) to a source field, and download. Translate the page first if you want an English sheet. If you are comparing with an earlier version, the sheet highlights the changes.
