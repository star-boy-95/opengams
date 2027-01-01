"""Accessibility, CSP, and offline-privacy regression tests for OpenGAMS Offline Web Runner."""

from __future__ import annotations

import json
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

WEB_DIR = Path(__file__).resolve().parent.parent / "web"

VOID_ELEMENTS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class _DOMNode:
    def __init__(self, tag: str, attrs: dict[str, str], parent: _DOMNode | None = None) -> None:
        self.tag = tag
        self.attrs = attrs
        self.parent = parent
        self.children: list[_DOMNode] = []
        self.text_parts: list[str] = []

    def text_content(self) -> str:
        parts: list[str] = list(self.text_parts)
        for child in self.children:
            if child.attrs.get("aria-hidden") == "true":
                continue
            parts.append(child.text_content())
        return "".join(parts).strip()

    def iter_all(self):
        yield self
        for child in self.children:
            yield from child.iter_all()

    def has_ancestor(self, predicate) -> bool:
        node = self.parent
        while node is not None:
            if predicate(node):
                return True
            node = node.parent
        return False


class _WebHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _DOMNode("#document", {})
        self.stack: list[_DOMNode] = [self.root]
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = _DOMNode(tag.lower(), attr_map, parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.lower() not in VOID_ELEMENTS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = _DOMNode(tag.lower(), attr_map, parent=self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in VOID_ELEMENTS:
            return
        if len(self.stack) <= 1 or self.stack[-1].tag != tag_l:
            self.errors.append(f"Mismatched closing tag </{tag_l}> (open: {self.stack[-1].tag})")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        self.stack[-1].text_parts.append(data)

    def all_nodes(self) -> list[_DOMNode]:
        return list(self.root.iter_all())[1:]


class TestOfflineWebRunnerAccessibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        cls.css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
        cls.app_js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
        cls.worker_js = (WEB_DIR / "worker.js").read_text(encoding="utf-8")
        cls.headers = json.loads((WEB_DIR / "headers.json").read_text(encoding="utf-8"))
        cls.manifest = json.loads((WEB_DIR / "manifest.webmanifest").read_text(encoding="utf-8"))

        parser = _WebHTMLParser()
        parser.feed(cls.html)
        parser.close()
        cls.parsed = parser
        cls.nodes = parser.all_nodes()
        cls.by_id = {n.attrs["id"]: n for n in cls.nodes if "id" in n.attrs}

    def test_valid_html_csp_and_zero_external_urls(self) -> None:
        self.assertEqual(self.parsed.errors, [], f"HTML parse errors: {self.parsed.errors}")
        self.assertEqual(
            len(self.parsed.stack),
            1,
            f"Unclosed tags remain: {[n.tag for n in self.parsed.stack[1:]]}",
        )
        ids = [n.attrs["id"] for n in self.nodes if "id" in n.attrs]
        self.assertEqual(len(ids), len(set(ids)), f"Duplicate HTML IDs: {ids}")

        for node in self.nodes:
            for attr in ("src", "href"):
                val = node.attrs.get(attr, "")
                self.assertFalse(
                    val.startswith(("http://", "https://", "//")),
                    f"Unexpected external {attr} on <{node.tag}>: {val}",
                )
            self.assertNotIn("style", node.attrs, f"Inline style violates strict CSP on <{node.tag}>")

        self.assertNotRegex(self.css, r"@import\s+|url\(\s*['\"]?https?://")
        self.assertNotRegex(self.app_js, r"https?://")
        self.assertNotRegex(self.worker_js, r"https?://")

        csp = self.headers["Content-Security-Policy"]
        for directive in (
            "default-src 'none'",
            "script-src 'self' 'wasm-unsafe-eval'",
            "worker-src 'self'",
            "style-src 'self'",
            "manifest-src 'self'",
            "connect-src 'self'",
            "frame-ancestors 'none'",
        ):
            self.assertIn(directive, csp)

    def test_pwa_manifest_is_valid_and_local(self) -> None:
        self.assertEqual(self.manifest.get("display"), "standalone")
        self.assertEqual(self.manifest.get("start_url"), "./")
        icons = self.manifest.get("icons", [])
        self.assertTrue(icons, "Manifest should include at least one local icon")
        for icon in icons:
            self.assertFalse(icon["src"].startswith(("http://", "https://", "//")))
            self.assertTrue((WEB_DIR / icon["src"]).is_file(), f"Missing icon file {icon['src']}")

    def test_landmarks_skip_link_and_controls(self) -> None:
        tags = {n.tag for n in self.nodes}
        for landmark in ("header", "main", "footer", "section", "h1"):
            self.assertIn(landmark, tags, f"Missing semantic <{landmark}>")

        html_nodes = [n for n in self.nodes if n.tag == "html"]
        self.assertEqual(len(html_nodes), 1)
        self.assertEqual(html_nodes[0].attrs.get("lang"), "en")

        skip_links = [n for n in self.nodes if n.tag == "a" and n.attrs.get("href", "").startswith("#")]
        self.assertTrue(skip_links, "Expected skip link")
        self.assertIn(skip_links[0].attrs["href"][1:], self.by_id)

        labels_for = {
            n.attrs["for"]: n.text_content()
            for n in self.nodes
            if n.tag == "label" and n.attrs.get("for")
        }
        for node in self.nodes:
            if node.tag not in ("select", "textarea", "input", "button"):
                continue
            ctrl_id = node.attrs.get("id", "")
            has_label_for = bool(ctrl_id and labels_for.get(ctrl_id))
            has_wrapping_label = node.has_ancestor(lambda anc: anc.tag == "label" and bool(anc.text_content()))
            has_aria_label = bool(node.attrs.get("aria-label", "").strip())
            has_text = node.tag == "button" and bool(node.text_content())
            self.assertTrue(
                has_label_for or has_wrapping_label or has_aria_label or has_text,
                f"Control <{node.tag} id='{ctrl_id}'> lacks an accessible name",
            )
            if node.tag == "button":
                self.assertEqual(node.attrs.get("type"), "button")

    def test_wai_aria_tabs_focus_and_xss_safety(self) -> None:
        tablists = [n for n in self.nodes if n.attrs.get("role") == "tablist"]
        self.assertEqual(len(tablists), 1)
        tabs = [n for n in self.nodes if n.attrs.get("role") == "tab"]
        panels = [n for n in self.nodes if n.attrs.get("role") == "tabpanel"]
        self.assertEqual(len(tabs), 3)
        self.assertEqual(len(panels), 3)

        for tab in tabs:
            self.assertEqual(tab.tag, "button")
            self.assertEqual(tab.attrs.get("type"), "button")
            controls = tab.attrs.get("aria-controls")
            self.assertIn(controls, self.by_id)
            panel = self.by_id[controls]
            self.assertEqual(panel.attrs.get("role"), "tabpanel")
            self.assertEqual(panel.attrs.get("aria-labelledby"), tab.attrs.get("id"))
            self.assertEqual(panel.attrs.get("tabindex"), "0")

        for key in ("ArrowLeft", "ArrowRight", "Home", "End", "Escape"):
            self.assertIn(f"'{key}'", self.app_js)
        self.assertNotIn("innerHTML", self.app_js, "app.js must use safe DOM APIs rather than innerHTML")
        self.assertIn(":focus-visible", self.css)
        self.assertIn(".sr-only", self.css)
        self.assertNotRegex(self.css, r"outline\s*:\s*(none|0)\b")


if __name__ == "__main__":
    unittest.main()
