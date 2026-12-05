import os
import tempfile
import unittest
from unittest.mock import patch

from bs4 import BeautifulSoup

from birddog import help as help_docs

EVERYONE = help_docs.audiences()
CURATOR = help_docs.audiences(curator=True)
ADMIN = help_docs.audiences(site_admin=True, curator=True, watcher=True)

PAGES = {
    "README": (help_docs.EVERYONE,),
    "docs":   (help_docs.CURATOR,),
}

README = """# Home

See [the docs](docs.md#editing) and [Questions](#questions).
Also [GitHub](https://github.com/example/repo).

![Shot](images/shot.png)

![Missing](images/missing.png)

| A | B |
|---|---|
| 1 | 2 |

## Questions
"""

DOCS = "# Curating\n\n## Editing\n\nBack to [home](README.md).\n"


class TestHelpRendering(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        os.mkdir(os.path.join(self.tmp.name, "images"))
        for name, text in (("README", README), ("docs", DOCS)):
            with open(os.path.join(self.tmp.name, name + ".md"), "w", encoding="utf-8") as f:
                f.write(text)
        open(os.path.join(self.tmp.name, "images", "shot.png"), "wb").close()
        for p in (patch.object(help_docs, "HELP_DIR", self.tmp.name),
                  patch.object(help_docs, "PAGES", PAGES)):
            p.start()
            self.addCleanup(p.stop)
        help_docs._render.cache_clear()
        self.addCleanup(help_docs._render.cache_clear)

    def soup(self, name, audiences):
        title, html = help_docs.render_page(name, audiences)
        return title, BeautifulSoup(html, "html.parser")

    def test_title_and_table(self):
        title, soup = self.soup("README", EVERYONE)
        self.assertEqual(title, "Home")
        self.assertIsNotNone(soup.find("table"))

    def test_images_point_at_static_and_missing_ones_are_dropped(self):
        _, soup = self.soup("README", EVERYONE)
        srcs = [img["src"] for img in soup.find_all("img")]
        self.assertEqual(srcs, ["static/help/images/shot.png"])

    def test_visible_page_links_stay_in_the_tab(self):
        _, soup = self.soup("README", CURATOR)
        a = soup.find("a", attrs={"data-help-page": "docs"})
        self.assertIsNotNone(a)
        self.assertEqual(a["href"], "#")
        self.assertEqual(a["data-help-anchor"], "editing")

    def test_links_to_hidden_pages_become_text(self):
        _, soup = self.soup("README", EVERYONE)
        self.assertIsNone(soup.find("a", attrs={"data-help-page": "docs"}))
        self.assertIn("the docs", soup.get_text())

    def test_in_page_anchors_and_heading_ids(self):
        _, soup = self.soup("README", EVERYONE)
        a = soup.find("a", attrs={"data-help-anchor": "questions"})
        self.assertIsNotNone(a)
        self.assertIsNotNone(soup.find(id="help-questions"))

    def test_external_links_open_a_new_tab(self):
        _, soup = self.soup("README", EVERYONE)
        a = soup.find("a", href="https://github.com/example/repo")
        self.assertEqual(a["target"], "_blank")

    def test_hidden_and_unknown_pages_not_found(self):
        with self.assertRaises(help_docs.HelpPageNotFound):
            help_docs.render_page("docs", EVERYONE)
        with self.assertRaises(help_docs.HelpPageNotFound):
            help_docs.render_page("nope", ADMIN)
        with self.assertRaises(help_docs.HelpPageNotFound):
            help_docs.render_page("../README", ADMIN)

    def test_help_response_lists_visible_pages(self):
        body = help_docs.help_response("README", EVERYONE)
        self.assertEqual([p["name"] for p in body["pages"]], ["README"])
        body = help_docs.help_response("docs", CURATOR)
        self.assertEqual([p["name"] for p in body["pages"]], ["README", "docs"])
        self.assertEqual(body["pages"][1]["title"], "Curating")


class TestShippedHelpPages(unittest.TestCase):
    """The real pages in static/help render and link only to real things."""

    def test_every_page_renders_for_admins(self):
        for name in help_docs.PAGES:
            title, html = help_docs.render_page(name, ADMIN)
            self.assertTrue(title, name)
            self.assertNotIn(".md", BeautifulSoup(html, "html.parser").find_all("a").__str__(), name)

    def test_page_links_resolve(self):
        for name in help_docs.PAGES:
            _, html = help_docs.render_page(name, ADMIN)
            soup = BeautifulSoup(html, "html.parser")
            for a in soup.find_all("a", attrs={"data-help-anchor": True, "data-help-page": False}):
                self.assertIsNotNone(soup.find(id="help-" + a["data-help-anchor"]), f"{name} #{a['data-help-anchor']}")
            for a in soup.find_all("a", attrs={"data-help-page": True}):
                target = a["data-help-page"]
                self.assertIn(target, help_docs.PAGES, f"{name} -> {target}")
                anchor = a.get("data-help-anchor")
                if anchor:
                    _, target_html = help_docs.render_page(target, ADMIN)
                    self.assertIn(f'id="help-{anchor}"', target_html, f"{name} -> {target}#{anchor}")


class TestHelpPagesDeploy(unittest.TestCase):
    """.ebignore must not drop help files: an unanchored name in it (no "/")
    matches at any depth, which once left static/help/README.md out of the
    deploy and made the Help tab 404."""

    def test_ebignore_keeps_help_files(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(root, ".ebignore"), encoding="utf-8") as f:
            unanchored = {line.strip() for line in f
                          if line.strip() and not line.startswith("#") and "/" not in line.strip()}
        for dirpath, dirnames, filenames in os.walk(help_docs.HELP_DIR):
            for name in dirnames + filenames:
                if name.startswith("."):
                    continue    # .DS_Store and the like are meant to be left out
                self.assertNotIn(name, unanchored, f".ebignore excludes {os.path.join(dirpath, name)}")
        for part in ("static", "help"):
            self.assertNotIn(part, unanchored)


if __name__ == "__main__":
    unittest.main()
