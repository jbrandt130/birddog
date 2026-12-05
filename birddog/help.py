"""
In-app help: renders the Markdown pages in static/help for the Help tab.

The pages stay plain Markdown with relative links (README.md, images/x.png)
so they also read correctly on GitHub. Each page is shown only to the
audiences listed for it in PAGES; links to pages the user can't see are
turned into plain text, and images whose file doesn't exist yet (screenshots
still to be taken) are left out rather than shown broken.
"""

import os
import re
from functools import lru_cache

import markdown
from bs4 import BeautifulSoup

HELP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static", "help")
IMAGE_URL = "static/help/images/"

# audiences (see audiences()): who the Help tab shows each page to
EVERYONE = "everyone"
CURATOR = "curator"         # has the Documents tab
WATCHER = "watcher"         # has Alerts / Watchlists / Archives
SITE_ADMIN = "site_admin"

# page name (file name without .md) -> audiences that see it, in nav order
PAGES = {
    "README":          (EVERYONE,),
    "getting-started": (EVERYONE,),
    "browse":          (EVERYONE,),
    "documents":       (CURATOR,),
    "watchlists":      (WATCHER,),
    "admin":           (SITE_ADMIN,),
}
DEFAULT_PAGE = "README"

_MD_LINK = re.compile(r"^(?:\./)?([A-Za-z0-9_-]+)\.md(?:#(.*))?$")

class HelpPageNotFound(LookupError):
    """No such page, or not one this user may see."""

def audiences(site_admin=False, curator=False, watcher=False):
    result = {EVERYONE}
    if site_admin:
        result.add(SITE_ADMIN)
    if curator:
        result.add(CURATOR)
    if watcher:
        result.add(WATCHER)
    return frozenset(result)

def can_see(name, user_audiences):
    return any(a in user_audiences for a in PAGES.get(name, ()))

def visible_pages(user_audiences):
    return [n for n in PAGES if can_see(n, user_audiences)]

def _path(name):
    return os.path.join(HELP_DIR, name + ".md")

@lru_cache(maxsize=64)
def _render(name, mtime, user_audiences):
    # mtime is part of the key so an edited page is re-rendered
    with open(_path(name), encoding="utf-8") as f:
        text = f.read()
    html = markdown.markdown(text, extensions=["tables", "toc"])
    soup = BeautifulSoup(html, "html.parser")

    title = soup.find("h1")
    title = title.get_text(" ", strip=True) if title else name

    for img in soup.find_all("img"):
        src = img.get("src", "")
        if src.startswith("images/"):
            if not os.path.isfile(os.path.join(HELP_DIR, src)):
                img.decompose()
                continue
            img["src"] = IMAGE_URL + src[len("images/"):]
        img["loading"] = "lazy"

    for a in soup.find_all("a"):
        href = a.get("href", "")
        m = _MD_LINK.match(href)
        if m:
            target, anchor = m.group(1), m.group(2) or ""
            if target in PAGES and can_see(target, user_audiences):
                a["href"] = "#"
                a["data-help-page"] = target
                if anchor:
                    a["data-help-anchor"] = anchor
            else:
                a.unwrap()      # keep the text, drop a link the user can't follow
        elif href.startswith("#"):
            a["data-help-anchor"] = href[1:]
            a["href"] = "#"
        elif href.startswith(("http://", "https://")):
            a["target"] = "_blank"
            a["rel"] = "noopener"

    # headings and their links point into the help pane, not the page URL
    for h in soup.find_all(re.compile(r"^h[1-6]$")):
        if h.get("id"):
            h["id"] = "help-" + h["id"]

    return title, str(soup)

def page_title(name):
    title, _ = render_page(name, frozenset(PAGES[name]))
    return title

def render_page(name, user_audiences):
    """(title, html) for a help page the user may see."""
    if name not in PAGES or not can_see(name, user_audiences):
        raise HelpPageNotFound(name)
    try:
        mtime = os.path.getmtime(_path(name))
    except OSError:
        raise HelpPageNotFound(name)
    return _render(name, mtime, frozenset(user_audiences))

def help_response(name, user_audiences):
    """JSON body for GET /help/<name>: the page plus the pages for the nav."""
    title, html = render_page(name, user_audiences)
    return {
        "name": name,
        "title": title,
        "html": html,
        "pages": [{"name": n, "title": page_title(n)} for n in visible_pages(user_audiences)],
    }
