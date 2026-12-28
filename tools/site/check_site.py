"""Check the project site against the repository it describes.

Claims on the site link to source lines. This script fails when a quoted line is not in
the tagged source, or when a link or asset would break once published.

    python tools/site/check_site.py [--site site] [--tag v1.4.4]

To move the site to a new release, replace the old tag here and in site/, then fix every
citation this script reports.
"""

from __future__ import annotations

import argparse
import functools
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
REPO_BLOB = "https://github.com/dammar01/Exoma/blob"
SITE_URL = "https://dammar01.github.io/Exoma/"
TAG = "v1.4.4"
LANG = "en"
PAGES = ("index.html", "evidence/index.html", "safety/index.html")
_ASSET_RELS = {"stylesheet", "icon", "preload", "apple-touch-icon", "manifest",
               "preconnect", "dns-prefetch", "modulepreload"}


@dataclass(frozen=True)
class Cite:
    path: str
    line: int
    quote: str
    href: str


@dataclass
class Page:
    lang: str = ""
    sections: list[str] = field(default_factory=list)
    cites: list[Cite] = field(default_factory=list)
    shown: list[tuple[str, int, str]] = field(default_factory=list)  # text under "Show the line"
    labels: list[tuple[str, int, str]] = field(default_factory=list)  # link text of each cite
    links: list[str] = field(default_factory=list)
    assets: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)  # og:image, an absolute address
    css: str = ""  # <style> blocks and style attributes
    canonical: str | None = None


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.page = Page()
        self._quote: list[str] | None = None
        self._label: list[str] | None = None
        self._style = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        at = {name: value or "" for name, value in attrs}
        page = self.page
        if tag == "html":
            page.lang = at.get("lang", "")
        elif tag == "section" and "id" in at:
            page.sections.append(at["id"])
        elif tag == "a" and "href" in at:
            page.links.append(at["href"])
            if "data-cite" in at:
                path, _, line = at["data-cite"].rpartition(":")
                page.cites.append(Cite(path, int(line) if line.isdigit() else 0,
                                       at.get("data-quote", ""), at["href"]))
                self._label = []
        elif tag == "pre" and "quote" in at.get("class", "").split():
            self._quote = []
        elif tag == "style":
            self._style = True
        elif tag == "meta" and at.get("property") == "og:image":
            page.images.append(at.get("content", ""))
        elif tag == "link":
            rels = set(at.get("rel", "").split())
            if "canonical" in rels:
                page.canonical = at.get("href")
            elif rels & _ASSET_RELS:
                page.assets.append(at.get("href", ""))
        if "style" in at:
            page.css += at["style"] + "\n"
        for name in ("src", "poster"):
            if name in at:
                page.assets.append(at[name])
        if "srcset" in at:
            page.assets += [part.split()[0] for part in at["srcset"].split(",") if part.strip()]

    def handle_data(self, data: str) -> None:
        if self._quote is not None:
            self._quote.append(data)
        if self._label is not None:
            self._label.append(data)
        if self._style:
            self.page.css += data + "\n"

    def handle_endtag(self, tag: str) -> None:
        if tag == "style":
            self._style = False
        if tag == "a" and self._label is not None:
            cite = self.page.cites[-1]
            self.page.labels.append((cite.path, cite.line, "".join(self._label).strip()))
            self._label = None
        if tag == "pre" and self._quote is not None:
            cite = self.page.cites[-1] if self.page.cites else Cite("(no cite before it)", 0, "", "")
            self.page.shown.append((cite.path, cite.line, "".join(self._quote).strip()))
            self._quote = None


def parse_page(html: str) -> Page:
    reader = _Reader()
    reader.feed(html)
    reader.close()
    return reader.page


def _git(*args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True)


@functools.lru_cache(maxsize=None)
def _tagged_lines(tag: str, path: str) -> tuple[str, ...]:
    # A shallow CI checkout has no tags. Stop there: every quote would look "missing".
    if _git("rev-parse", "--verify", "--quiet", f"refs/tags/{tag}").returncode:
        raise SystemExit(f"tag {tag} not found; fetch tags first")
    shown = _git("show", f"{tag}:{path}")
    # Not splitlines(): it also breaks at form feeds and U+2028, which GitHub does not count.
    return tuple(shown.stdout.decode("utf-8").split("\n")) if shown.returncode == 0 else ()


def git_line(tag: str, path: str, line: int) -> str | None:
    lines = _tagged_lines(tag, path)
    return lines[line - 1] if 1 <= line <= len(lines) else None


def expected_href(path: str, line: int, tag: str) -> str:
    plain = "?plain=1" if path.endswith(".md") else ""
    return f"{REPO_BLOB}/{tag}/{path}{plain}#L{line}"


def check_cites(page: Page, tag: str, read_line: Callable[[str, int], str | None]) -> list[str]:
    if not page.cites:
        return ["no cited source lines"]
    problems = []
    for cite in page.cites:
        where = f"{cite.path}:{cite.line}"
        text = read_line(cite.path, cite.line)
        if not cite.quote:
            problems.append(f"{where} has no quote")
        elif text is None:
            problems.append(f"{where} does not exist at {tag}")
        elif cite.quote not in text:
            problems.append(f"{where} does not say {cite.quote!r} at {tag}")
        if cite.href != expected_href(cite.path, cite.line, tag):
            problems.append(f"{where} links to {cite.href}")
    return problems


def check_labels(page: Page) -> list[str]:
    return [f"{path}:{line} is labelled {text!r}" for path, line, text in page.labels
            if re.split(r"\D", text)[-1] != str(line)]


def check_shown(page: Page, tag: str, read_line: Callable[[str, int], str | None]) -> list[str]:
    return [f"{path}:{line} is shown as {text!r}, which is not its text at {tag}"
            for path, line, text in page.shown
            if not text or text not in (read_line(path, line) or "")]


def check_canonical(page: Page, rel: str) -> list[str]:
    address = SITE_URL + rel.removesuffix("index.html")
    return [] if page.canonical == address else [f"canonical is {page.canonical}, expected {address}"]


def _is_external(url: str) -> bool:
    return url.startswith("//") or re.match(r"[a-z][a-z0-9+.-]*:", url, re.I) is not None


def check_links(site: Path, rel: str, page: Page) -> list[str]:
    problems = [f"social image is missing: {url}" for url in page.images
                if not (site / url.removeprefix(SITE_URL)).is_file()]
    for kind, urls in (("link", page.links), ("asset", page.assets)):
        for url in urls:
            if _is_external(url):
                if kind == "asset":
                    problems.append(f"asset loads from another server: {url}")
                continue
            target, _, fragment = url.partition("#")
            if not target:
                if fragment not in page.sections:
                    problems.append(f"link to unknown section #{fragment}")
            elif target.startswith("/"):
                problems.append(f"{kind} starts at the domain root and breaks under /Exoma/: {url}")
            else:
                path = (site / rel).parent / target
                if target.endswith("/"):
                    path /= "index.html"
                if not path.is_file():
                    problems.append(f"{kind} target is missing: {url}")
                elif fragment and fragment not in parse_page(path.read_text(encoding="utf-8")).sections:
                    problems.append(f"link to unknown section {url}")
    return problems


def check_css(css: str, folder: Path) -> list[str]:
    """folder is where the relative addresses in this CSS start."""
    urls = re.findall(r"""@import\s+(?:url\()?\s*["']?([^"')\s;]+)|url\(\s*["']?([^"')\s]+)""", css)
    problems = []
    for url in (a or b for a, b in urls):
        if url.startswith("data:"):
            continue
        if _is_external(url):
            problems.append(f"style loads from another server: {url}")
        elif url.startswith("/") or not (folder / url.partition("#")[0]).is_file():
            problems.append(f"style loads a missing file: {url}")
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check the project site.")
    parser.add_argument("--site", type=Path, default=REPO / "site")
    parser.add_argument("--tag", default=TAG)
    args = parser.parse_args(argv)
    problems, cited = [], 0
    read_line = functools.partial(git_line, args.tag)
    for rel in PAGES:
        path = args.site / rel
        if not path.is_file():
            problems.append(f"{rel}: missing")
            continue
        page = parse_page(path.read_text(encoding="utf-8"))
        found = check_cites(page, args.tag, read_line) + check_shown(page, args.tag, read_line)
        found += check_labels(page) + check_css(page.css, path.parent)
        found += check_links(args.site, rel, page) + check_canonical(page, rel)
        if page.lang != LANG:
            found.append(f'lang is "{page.lang}", expected "{LANG}"')
        problems += [f"{rel}: {message}" for message in found]
        cited += len(page.cites)
    for css in sorted(args.site.rglob("*.css")):
        problems += [f"{css.relative_to(args.site).as_posix()}: {m}"
                     for m in check_css(css.read_text(encoding="utf-8"), css.parent)]

    for problem in problems:
        print(problem)
    if not problems:
        print(f"ok: {len(PAGES)} pages, {cited} citations match {args.tag}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
