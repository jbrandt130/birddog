[Help home](README.md)

# Browsing the Wiki

*For everyone. Some buttons appear only for certain roles; they are marked below.*

![Browse page header](images/browse_header_section.png) <!-- TODO refresh: new button set -->

The Browse Wiki tab shows any archive page Birddog knows about. A page (archive, fond, opus or case) has a header followed by a table with one row per sub-page. Click a row to open that sub-page. Greyed-out rows have no wiki page yet and cannot be opened.

## Moving around

- ![Select archive](images/select_archive.png) **Select Archive** -- pick an archive to browse.
- ![Breadcrumb](images/breadcrumb.png) **Breadcrumb** -- click any parent name to move up the hierarchy.

The browser's **Back** button leaves Birddog; use the breadcrumb instead.

## Page description

![Page description, expanded](images/page_description_expanded.png)

Below the page title, the description box shows the page's description, dates and, when there is one, a link to the source document. The round button next to the title collapses and expands it.

## Comparing with an earlier version

![History dropdown](images/history_select_2.png)

**Last Modified** shows the date of the current version. To see what changed, choose an earlier date from **Compare to**. Birddog then shows only the parts that changed or were added since that version:

- green = added, yellow = changed
- a green link icon = link added, a yellow link icon = link changed
- rows that did not change are hidden

To stop comparing, choose **Stop Comparing** from the same dropdown.

## Header buttons

- ![View Source](images/open.png) **View Source** -- open this page on WikiSource in a new tab.
- ![Translate](images/translate.png) **Translate** -- translate the whole page to English. Large pages take a while; the progress bar and the TRANSLATING badge show progress. You can keep working, even on other pages, while it runs.
- ![Documents](images/browse_documents.png) <!-- TODO --> **Documents** *(document curators)* -- open the Documents tab listing the documents under this page.
- ![Download](images/download.png) **Download Spreadsheet** *(doc admin, site admin)* -- export this page to Excel. See [Exporting a spreadsheet](watchlists.md#exporting-a-spreadsheet).
- ![Resolve](images/check_button.png) **Mark Resolved** *(doc admin, site admin)* -- resolve the change on this page and everything under it. See [Watchlists and Alerts](watchlists.md).
- ![Next Unresolved](images/next_unresolved_button.png) **Next Unresolved** *(doc admin, site admin)* -- jump to the next page with an unresolved change.
- ![Database upload](images/db_upload.png) **Database Upload** *(site admin)* -- see [Site Administration](admin.md#database-upload).

## Badges

Badges in the header describe the current page:

| Badge | Meaning |
|---|---|
| ![New Page](images/new_page_badge.png) | The page has no earlier versions to compare with. |
| ![Translating](images/translate_badge.png) | The page is being translated. Translation continues if you leave the page. |
| ![Resolve Pending](images/resolve_pending_badge.png) | This page or a page under it has an unresolved change *(watchers only)*. |
| ![No Sub-Pages](images/no_children_badge.png) | The page has no sub-pages, so its table is empty (it may still show a header). |
| ![Comparing](images/comparing_badge.png) | You are comparing with an earlier version. |
| ![No Differences](images/no_differences_badge.png) | Nothing Birddog tracks changed between the two versions (the edit was elsewhere on the page, such as metadata). |
