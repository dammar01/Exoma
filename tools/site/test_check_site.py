"""Tests for check_site.py. Run: python tools/site/test_check_site.py

Kept out of tests/run.py: these guard the project site, so a stale page never fails a
change to the runtime.
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))

from tools.site.check_site import (  # noqa: E402
    SITE_URL,
    Cite,
    Page,
    check_canonical,
    check_cites,
    check_css,
    check_labels,
    check_links,
    check_shown,
    expected_href,
    git_line,
    parse_page,
)

TAG = "v1.4.4"


def cite(path="docs/a.md", line=3, quote="kept", href=None):
    return Cite(path, line, quote, href or expected_href(path, line, TAG))


def page(**fields):
    base = dict(lang="en", sections=[], cites=[], links=[], assets=[], canonical=None)
    return Page(**{**base, **fields})


class Parsing(unittest.TestCase):
    def test_reads_every_field(self):
        parsed = parse_page(
            '<html lang="id"><head><link rel="canonical" href="https://x/id/">'
            '<link rel="stylesheet" href="../style.css"></head><body><main>'
            '<section id="top"><a data-cite="docs/a.md:3" data-quote="say &quot;so&quot;" href="h">s</a>'
            '<a href="#top">t</a><img src="a.png" srcset="b.png 1x, c.png 2x"></section></main></body></html>'
        )
        self.assertEqual(parsed.lang, "id")
        self.assertEqual(parsed.sections, ["top"])
        self.assertEqual(parsed.cites, [Cite("docs/a.md", 3, 'say "so"', "h")])
        self.assertEqual(parsed.links, ["h", "#top"])
        self.assertEqual(parsed.assets, ["../style.css", "a.png", "b.png", "c.png"])
        self.assertEqual(parsed.canonical, "https://x/id/")


class Cites(unittest.TestCase):
    def test_matching_quote_passes(self):
        self.assertEqual(check_cites(page(cites=[cite()]), TAG, lambda p, n: "is kept here"), [])

    def test_changed_line_fails(self):
        self.assertIn("docs/a.md:3", check_cites(page(cites=[cite()]), TAG, lambda p, n: "other")[0])

    def test_missing_line_fails(self):
        self.assertEqual(len(check_cites(page(cites=[cite()]), TAG, lambda p, n: None)), 1)

    def test_empty_quote_fails(self):
        self.assertEqual(len(check_cites(page(cites=[cite(quote="")]), TAG, lambda p, n: "x")), 1)

    def test_page_without_cites_fails(self):
        self.assertEqual(len(check_cites(page(), TAG, lambda p, n: "x")), 1)

    def test_href_must_match_cite(self):
        bad = cite(href="https://github.com/dammar01/Exoma/blob/main/docs/a.md#L3")
        self.assertEqual(len(check_cites(page(cites=[bad]), TAG, lambda p, n: "kept")), 1)

    def test_label_must_name_the_cited_line(self):
        html = '<a class="ref" data-cite="docs/a.md:3" data-quote="kept" href="h"><span>a.md:{}</span></a>'
        self.assertEqual(check_labels(parse_page(html.format(3))), [])
        self.assertEqual(len(check_labels(parse_page(html.format(13)))), 1)
        self.assertEqual(len(check_labels(parse_page(html.format("")))), 1)

    def test_markdown_href_uses_plain(self):
        # GitHub ignores #L3 on a rendered Markdown page.
        self.assertTrue(expected_href("docs/a.md", 3, TAG).endswith("/v1.4.4/docs/a.md?plain=1#L3"))
        self.assertTrue(expected_href("a.py", 3, TAG).endswith("/v1.4.4/a.py#L3"))


class ShownLines(unittest.TestCase):
    """The text under "Show the line" is what a visitor reads, so it is checked too."""

    HTML = ('<a data-cite="a.py:3" data-quote="kept" href="h">a.py:3</a>'
            '<pre class="quote">x = &quot;kept&quot;<wbr> # &lt;b&gt;</pre>')

    def test_shown_text_belongs_to_the_cite_before_it(self):
        self.assertEqual(parse_page(self.HTML).shown, [("a.py", 3, 'x = "kept" # <b>')])

    def test_matching_text_passes(self):
        self.assertEqual(check_shown(parse_page(self.HTML), TAG, lambda p, n: '  x = "kept" # <b>'), [])

    def test_changed_text_fails(self):
        problems = check_shown(parse_page(self.HTML), TAG, lambda p, n: 'y = "kept"')
        self.assertEqual(len(problems), 1)
        self.assertIn("a.py:3", problems[0])

    def test_empty_or_uncited_text_fails(self):
        self.assertEqual(len(check_shown(page(shown=[("a.py", 3, "")]), TAG, lambda p, n: "x")), 1)
        uncited = parse_page('<pre class="quote">x</pre>')
        self.assertEqual(len(check_shown(uncited, TAG, lambda p, n: None)), 1)


class GitLine(unittest.TestCase):
    def test_reads_the_tagged_line(self):
        self.assertIn("2 of 135 cited anchors", git_line(TAG, "README.md", 37))

    def test_line_past_the_end_is_none(self):
        self.assertIsNone(git_line(TAG, "README.md", 100000))

    def test_missing_file_is_none(self):
        self.assertIsNone(git_line(TAG, "no/such/file.md", 1))

    def test_missing_tag_stops(self):
        with self.assertRaises(SystemExit) as caught:
            git_line("v0.0.0-none", "README.md", 1)
        self.assertIn("v0.0.0-none not found; fetch tags first", str(caught.exception))


class Structure(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.site = Path(self._dir.name)
        (self.site / "index.html").write_text("", encoding="utf-8")
        (self.site / "id").mkdir()
        (self.site / "id" / "index.html").write_text("", encoding="utf-8")

    def test_folder_link_resolves_to_its_index(self):
        self.assertEqual(check_links(self.site, "index.html", page(links=["id/", "./"])), [])
        self.assertEqual(check_links(self.site, "id/index.html", page(links=["../"])), [])

    def test_root_absolute_link_fails(self):  # breaks under /Exoma/
        self.assertEqual(len(check_links(self.site, "index.html", page(links=["/id/"]))), 1)

    def test_external_link_passes_but_external_asset_fails(self):
        self.assertEqual(check_links(self.site, "index.html", page(links=["https://github.com/x"])), [])
        self.assertEqual(len(check_links(self.site, "index.html", page(assets=["https://cdn.x/a.js"]))), 1)
        self.assertEqual(len(check_links(self.site, "index.html", page(assets=["//cdn.x/a.js"]))), 1)

    def test_missing_relative_file_fails(self):
        self.assertEqual(len(check_links(self.site, "index.html", page(links=["nope/"]))), 1)

    def test_unknown_fragment_fails(self):
        self.assertEqual(check_links(self.site, "index.html", page(sections=["top"], links=["#top"])), [])
        self.assertEqual(len(check_links(self.site, "index.html", page(sections=["top"], links=["#gone"]))), 1)

    def test_fragment_on_another_page_must_exist(self):
        (self.site / "index.html").write_text('<section id="install"></section>', encoding="utf-8")
        self.assertEqual(check_links(self.site, "id/index.html", page(links=["../#install"])), [])
        self.assertEqual(check_links(self.site, "id/index.html", page(links=["../#gone"])),
                         ["link to unknown section ../#gone"])

    def test_canonical_must_be_the_address_of_this_page(self):
        home = "https://dammar01.github.io/Exoma/"
        self.assertEqual(check_canonical(page(canonical=home), "index.html"), [])
        self.assertEqual(check_canonical(page(canonical=home + "safety/"), "safety/index.html"), [])
        self.assertEqual(len(check_canonical(page(canonical=home), "safety/index.html")), 1)
        self.assertEqual(len(check_canonical(page(), "index.html")), 1)

    def test_css_external_url_and_import_fail(self):
        self.assertEqual(len(check_css('@import "https://x/y.css"; a{background:url(https://x/z.png)}', self.site)), 2)

    def test_css_local_url_passes(self):
        (self.site / "a.woff2").write_text("", encoding="utf-8")
        self.assertEqual(check_css("@font-face{src:url(a.woff2)}", self.site), [])

    def test_css_missing_or_root_absolute_file_fails(self):
        self.assertEqual(len(check_css("@font-face{src:url(gone.woff2)}", self.site)), 1)
        self.assertEqual(len(check_css("a{background:url(/index.html)}", self.site)), 1)

    def test_inline_styles_and_preconnect_are_assets(self):
        parsed = parse_page('<link rel="preconnect" href="https://x"><style>@import "https://x/y.css"</style>'
                            '<p style="background:url(https://x/z.png)">')
        self.assertEqual(parsed.assets, ["https://x"])
        self.assertEqual(len(check_css(parsed.css, self.site)), 2)

    def test_social_image_must_exist(self):
        self.assertEqual(check_links(self.site, "index.html", page(images=[SITE_URL + "index.html"])), [])
        self.assertEqual(len(check_links(self.site, "index.html", page(images=[SITE_URL + "gone.png"]))), 1)


class CommandLine(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(HERE / "check_site.py"), *args],
                              capture_output=True, text=True, encoding="utf-8")

    def test_missing_page_exits_1(self):
        with tempfile.TemporaryDirectory() as empty:
            done = self.run_cli("--site", empty)
        self.assertEqual(done.returncode, 1)
        self.assertIn("index.html: missing", done.stdout)
        self.assertIn("evidence/index.html: missing", done.stdout)
        self.assertIn("safety/index.html: missing", done.stdout)

    def test_wrong_lang_attribute_fails(self):
        with tempfile.TemporaryDirectory() as site:
            (Path(site) / "index.html").write_text('<html lang="id"></html>', encoding="utf-8")
            done = self.run_cli("--site", site)
        self.assertIn('index.html: lang is "id", expected "en"', done.stdout)

    def test_shown_text_is_checked_from_the_command_line(self):
        with tempfile.TemporaryDirectory() as site:
            (Path(site) / "index.html").write_text(
                '<html lang="en"><a data-cite="README.md:37" data-quote="2 of 135" href="h"></a>'
                '<pre class="quote">3 of 135</pre></html>', encoding="utf-8")
            done = self.run_cli("--site", site)
        self.assertIn("README.md:37 is shown as '3 of 135'", done.stdout)


if __name__ == "__main__":
    unittest.main()
