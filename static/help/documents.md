[Help home](README.md)

# Curating Documents

*For document curators: check, review, escalate and doc admin privileges. Site admins have doc admin access.*

The Documents tab lists the archive documents (scanned files linked from wiki pages) that are ready for curation. You classify each one and move it through the workflow until it is saved, rejected or deferred.

![Documents tab](images/documents_tab.png) <!-- TODO new screenshot -->

## What you see

Your privilege decides which documents appear in your list:

| Privilege | Process codes you see | Anomalies |
|---|---|---|
| Check | check | hidden |
| Review | check, review | hidden |
| Escalate | check, review, escalate | shown |
| Doc admin, site admin | all codes, including new, postpone, reject, defer and save | shown |

Only documents that are linked, have valid lookups and have been checked for duplicates appear. Duplicates never appear.

## Finding documents

- **Label prefix** -- show only documents under an archive, fond, opus or case, e.g. `DACHKO/R-279`. The **Documents** button on a Browse Wiki page fills this in for you.
- **Process code** -- show one stage of the workflow, or **any** to see every stage you can see at once. Picking *any* adds the Process code column the first time, so you can tell the rows apart; drop it again from **Columns** if you would rather not have it. With a mixed list, a toolbar action is active only when it applies to every document you have ticked.
- **Anomalies only** -- show only flagged documents. *(escalate, doc admin)*
- **Columns** -- choose which columns to show. Drag a column edge to resize it; click a heading to sort.
- **Rows** and the arrows at the bottom page through the list.

Your columns, sort, filters and page size are remembered for your account.

## Editing a document

Click a row to open it in the editor on the right. The top of the editor shows the page description, years, page count, size, inferred locations, and links back to the wiki page in Browse Wiki.

![Document editor](images/documents_editor.png) <!-- TODO -->

Click the thumbnail to page through the scanned document. Use the arrow keys or Page Up / Page Down to turn pages and Esc to close.

Under **Curated information**, set:

- **Doc type**, **Structure**, **Scope**, **Language** -- click pills to turn values on or off; several can be on.
- **File name** -- the name the file will have when saved.
- **Comments** -- the team's notes on the document. You can correct, add to or clear what is there.

**Apply changes** and **Revert changes** are at the bottom of the editor, just under the box they act on. Apply shows you every change, old value next to new, before it saves; Revert drops your unsaved edits. The arrows beside them move to the previous or next document. If you try to leave a document with unsaved changes, Birddog asks before discarding them.

Comments are shared, and the last change wins: editing them replaces what was there for everyone. The Apply changes dialog shows the old text beside the new one, so check it before saving if someone else may have added a note.

### Editing several at once

Tick the checkboxes of several rows to edit them together. Changes you make in the editor apply to every ticked document. Actions in the toolbar also apply to all ticked documents.

## Moving a document through the workflow

The toolbar above the editor shows the whole workflow. An action that does not apply to the selected documents is greyed out rather than hidden; hover it to see when it does apply. **Escalate**, for example, is greyed on a document at *check*, because from there the next step is *review*.

Stages your privilege can never reach are left out altogether. A checker only ever sees documents at *check*, so **Escalate**, which applies to documents at *review*, is not shown at all.

When several documents are ticked, an action is active only if it applies to every one of them.

![Workflow](images/documents_workflow.png) <!-- TODO: diagram -->

| From | Actions |
|---|---|
| new (or blank) | Check, Review, Escalate, Reject, Defer, Postpone, Save |
| check | Review, Reject, Defer, Postpone, Save |
| review | Escalate, Reject, Defer, Postpone, Save |
| escalate | Reject, Defer, Postpone, Save |
| reject, defer, postpone | Back to check, Reject, Save |

A *new* document is triage: every forward stage is open at once, so whoever works the new queue can send each document straight to the stage it needs instead of passing everything through *check*. After that the stages run in order, *check* to *review* to *escalate*. Only doc admins see *new*.

What the codes mean:

- **check** -- basic check of the automatic data (type, scope, location, etc.)
- **review** -- needs skilled language or content review
- **escalate** -- needs specialized review
- **postpone** -- check later; still in the workflow, but lower priority (only doc admins see these)
- **reject** -- no Jewish content
- **defer** -- set aside indefinitely
- **save** -- to be saved to the server

Every action opens a confirmation dialog with a suggested comment, such as your name, date and the code change. Edit it or clear it. A comment from an action is always **added** on a new line after the document's existing comments; to change or remove what is already there, edit the **Comments** box in the editor instead. Any unsaved curated edits are saved along with the action.

Choosing **Save** also asks how the document is to be indexed: **Indexed Externally** (default), **Indexed Internally** or **Not Indexed**.

Moving a document out of your stage (for example, a reviewer escalating) removes it from your list.

## Anomalies

**Flag anomaly** marks a document as having a problem that needs attention, with a comment saying what is wrong. The process code does not change. Flagged documents are hidden from check and review curators and shown to escalate and doc admin curators. **Clear anomaly** removes the flag and its comment.

## For doc admins

Doc admins (and site admins) see every process code and manage the save queue.

A **save** document has a **Save status**:

| Save status | Meaning | Actions |
|---|---|---|
| pending | Marked for save, waiting to be scheduled | Schedule for save, Back to check, Reject, Defer, Postpone |
| scheduled | The uploader will save it | Unschedule |
| error | The upload failed | Schedule for save (retry), Reject |
| collision | A file with this name already exists on the server | Schedule for save (you can rename it in the same step), Reject |
| complete | Saved to the server | none |

The indexing choice can be changed while the save is still pending. Use the **Save status** filter (shown when the process code filter is save) to work through each queue.
