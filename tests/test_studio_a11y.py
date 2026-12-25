"""Accessibility and security regression tests for OpenGAMS Web Studio."""

from __future__ import annotations

import re
import threading
import unittest
from html.parser import HTMLParser
from pathlib import Path
from urllib.request import urlopen

from opengams.studio.server import SESSION_TOKEN_PLACEHOLDER, create_studio_server

STUDIO_INDEX_PATH = (
    Path(__file__).resolve().parent.parent
    / "opengams"
    / "studio"
    / "static"
    / "index.html"
)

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


class _StudioHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _DOMNode("#document", {})
        self.stack: list[_DOMNode] = [self.root]
        self.errors: list[str] = []
        self.scripts: list[str] = []
        self.styles: list[str] = []
        self._in_raw_tag: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = _DOMNode(tag.lower(), attr_map, parent=self.stack[-1])
        self.stack[-1].children.append(node)
        if tag.lower() not in VOID_ELEMENTS:
            self.stack.append(node)
        if tag.lower() in ("script", "style"):
            self._in_raw_tag = tag.lower()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        node = _DOMNode(tag.lower(), attr_map, parent=self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l == self._in_raw_tag:
            self._in_raw_tag = None
        if tag_l in VOID_ELEMENTS:
            return
        if len(self.stack) <= 1 or self.stack[-1].tag != tag_l:
            self.errors.append(f"Mismatched closing tag </{tag_l}> (open: {self.stack[-1].tag})")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if self._in_raw_tag == "script":
            self.scripts.append(data)
        elif self._in_raw_tag == "style":
            self.styles.append(data)
        else:
            self.stack[-1].text_parts.append(data)

    def all_nodes(self) -> list[_DOMNode]:
        return list(self.root.iter_all())[1:]


def _parse_studio_html(html_text: str) -> _StudioHTMLParser:
    parser = _StudioHTMLParser()
    parser.feed(html_text)
    parser.close()
    return parser


class TestStudioAccessibility(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.html = STUDIO_INDEX_PATH.read_text(encoding="utf-8")
        cls.parsed = _parse_studio_html(cls.html)
        cls.nodes = cls.parsed.all_nodes()
        cls.by_id = {n.attrs["id"]: n for n in cls.nodes if "id" in n.attrs}
        cls.css = "\n".join(cls.parsed.styles)
        cls.js = "\n".join(cls.parsed.scripts)

    def test_valid_html_and_zero_external_dependencies(self) -> None:
        self.assertEqual(self.parsed.errors, [], f"HTML parse errors: {self.parsed.errors}")
        self.assertEqual(len(self.parsed.stack), 1, f"Unclosed tags remain: {[n.tag for n in self.parsed.stack[1:]]}")

        ids = [n.attrs["id"] for n in self.nodes if "id" in n.attrs]
        self.assertEqual(len(ids), len(set(ids)), f"Duplicate HTML IDs found: {ids}")

        for node in self.nodes:
            for attr in ("src", "href"):
                val = node.attrs.get(attr, "")
                self.assertFalse(
                    val.startswith(("http://", "https://", "//")),
                    f"Unexpected external {attr} on <{node.tag}>: {val}",
                )
            if node.tag == "link":
                rel = node.attrs.get("rel", "").lower()
                self.assertNotIn("stylesheet", rel, f"Unexpected external stylesheet link: {node.attrs}")

        self.assertNotRegex(self.css, r"@import\s+|url\(\s*['\"]?https?://")
        self.assertNotRegex(self.js, r"https?://")

    def test_landmarks_heading_and_skip_link(self) -> None:
        tags = {n.tag for n in self.nodes}
        for required_landmark in ("header", "main", "aside", "section", "h1"):
            self.assertIn(required_landmark, tags, f"Missing semantic <{required_landmark}> element")

        html_nodes = [n for n in self.nodes if n.tag == "html"]
        self.assertEqual(len(html_nodes), 1)
        self.assertTrue(html_nodes[0].attrs.get("lang"), "<html> must declare a non-empty lang attribute")

        skip_links = [
            n
            for n in self.nodes
            if n.tag == "a" and n.attrs.get("href", "").startswith("#")
        ]
        self.assertTrue(skip_links, "Expected a skip-to-content / skip-to-editor link")
        skip_target = skip_links[0].attrs["href"][1:]
        self.assertIn(skip_target, self.by_id, f"Skip link target #{skip_target} does not exist")
        self.assertTrue(skip_links[0].text_content(), "Skip link must have accessible text")

        # Decorative brand logo should be hidden from screen readers.
        logos = [n for n in self.nodes if "logo" in n.attrs.get("class", "").split()]
        self.assertTrue(logos)
        for logo in logos:
            self.assertEqual(logo.attrs.get("aria-hidden"), "true")

    def test_wai_aria_tabs_pattern(self) -> None:
        tablists = [n for n in self.nodes if n.attrs.get("role") == "tablist"]
        self.assertEqual(len(tablists), 1, "Expected exactly one role='tablist'")
        tablist = tablists[0]
        self.assertTrue(
            tablist.attrs.get("aria-label") or tablist.attrs.get("aria-labelledby"),
            "tablist must have an accessible name",
        )

        tabs = [n for n in self.nodes if n.attrs.get("role") == "tab"]
        panels = [n for n in self.nodes if n.attrs.get("role") == "tabpanel"]
        self.assertGreaterEqual(len(tabs), 4)
        self.assertEqual(len(tabs), len(panels))

        selected_tabs = []
        visible_panels = []
        for tab in tabs:
            self.assertEqual(tab.tag, "button", f"role='tab' must be a <button>, got <{tab.tag}>")
            self.assertEqual(tab.attrs.get("type"), "button")
            self.assertTrue(
                tab.has_ancestor(lambda anc: anc is tablist),
                f"Tab {tab.attrs.get('id')} must be inside role='tablist'",
            )
            tab_id = tab.attrs.get("id")
            self.assertTrue(tab_id, "Every tab must have an id")
            aria_selected = tab.attrs.get("aria-selected")
            self.assertIn(aria_selected, ("true", "false"))
            self.assertEqual(
                tab.attrs.get("tabindex"),
                "0" if aria_selected == "true" else "-1",
                f"Tab {tab_id} roving tabindex must match aria-selected",
            )
            if aria_selected == "true":
                selected_tabs.append(tab_id)

            controls = tab.attrs.get("aria-controls")
            self.assertIn(controls, self.by_id, f"Tab {tab_id} aria-controls='{controls}' missing")
            panel = self.by_id[controls]
            self.assertEqual(panel.attrs.get("role"), "tabpanel")
            self.assertEqual(panel.attrs.get("aria-labelledby"), tab_id)
            self.assertEqual(panel.attrs.get("tabindex"), "0")
            if "hidden" not in panel.attrs:
                visible_panels.append(controls)

        self.assertEqual(len(selected_tabs), 1, "Exactly one tab must be initially selected")
        self.assertEqual(len(visible_panels), 1, "Exactly one tabpanel must be initially visible")
        self.assertEqual(
            self.by_id[selected_tabs[0]].attrs["aria-controls"],
            visible_panels[0],
        )

    def test_all_interactive_controls_have_accessible_names(self) -> None:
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
            has_aria_label = bool(node.attrs.get("aria-label", "").strip())
            labelledby_id = node.attrs.get("aria-labelledby", "").strip()
            has_aria_labelledby = bool(
                labelledby_id
                and all(
                    tid in self.by_id and self.by_id[tid].text_content()
                    for tid in labelledby_id.split()
                )
            )
            has_text = node.tag == "button" and bool(node.text_content())
            self.assertTrue(
                has_label_for or has_aria_label or has_aria_labelledby or has_text,
                f"Control <{node.tag} id='{ctrl_id}'> lacks an accessible name",
            )
            if node.tag == "button":
                self.assertEqual(node.attrs.get("type"), "button", f"Button '{ctrl_id or node.text_content()}' should set type='button'")

    def test_focus_visible_and_no_unreplaced_outline_none(self) -> None:
        self.assertIn(":focus-visible", self.css)
        self.assertIn("outline:", self.css)
        self.assertNotRegex(self.css, r"outline\s*:\s*(none|0)\b")
        self.assertIn(".sr-only", self.css)

    def test_keyboard_navigation_and_shortcuts(self) -> None:
        for key_name in ("ArrowLeft", "ArrowRight", "Home", "End"):
            self.assertIn(f'"{key_name}"', self.js, f"Missing {key_name} tab navigation handler")
        self.assertIn('e.key === "Enter"', self.js)
        self.assertIn("e.metaKey || e.ctrlKey", self.js)
        self.assertIn("aria-selected", self.js)
        self.assertIn("tabindex", self.js)
        self.assertIn(".hidden =", self.js)
        self.assertIn("aria-pressed", self.js)

    def test_live_regions_for_status_and_errors(self) -> None:
        status_node = self.by_id.get("statusText")
        self.assertIsNotNone(status_node)
        self.assertEqual(status_node.attrs.get("aria-live"), "polite")
        self.assertEqual(status_node.attrs.get("aria-atomic"), "true")

        miro_count = self.by_id.get("miroCount")
        self.assertIsNotNone(miro_count)
        self.assertEqual(miro_count.attrs.get("aria-live"), "polite")

        self.assertIn('"role", "alert"', self.js)
        self.assertIn('"aria-live", "assertive"', self.js)
        # Ensure error alerts switch to the visible Solution tab so screen readers announce them.
        render_err_match = re.search(r"function renderError\([^)]*\)\s*\{(.*?)\n\}", self.js, re.S)
        self.assertIsNotNone(render_err_match)
        render_err_body = render_err_match.group(1)
        self.assertIn('switchTab("solution")', render_err_body)
        self.assertIn("textContent", render_err_body)
        self.assertNotIn("innerHTML", render_err_body)

    def test_dynamic_miro_rendering_labels_and_xss_safety(self) -> None:
        match = re.search(r"function buildMiroInputs\([^)]*\)\s*\{(.*?)\n\}", self.js, re.S)
        self.assertIsNotNone(match, "buildMiroInputs function not found")
        body = match.group(1)

        self.assertNotIn("innerHTML", body, "buildMiroInputs must not use innerHTML interpolation")
        self.assertIn('document.createElement("label")', body)
        self.assertIn('document.createElement("input")', body)
        self.assertIn('setAttribute("for", inputId)', body)
        self.assertIn("input.id = inputId", body)
        self.assertIn("label.textContent =", body)
        self.assertIn("sanitizeDomId", body)
        self.assertIn("usedIds", body)
        self.assertIn("replaceChildren", body)

        # Model cards should also use safe DOM APIs and semantic buttons.
        init_match = re.search(r"async function init\([^)]*\)\s*\{(.*?)\n\}", self.js, re.S)
        self.assertIsNotNone(init_match)
        init_body = init_match.group(1)
        self.assertNotIn("innerHTML", init_body)
        self.assertIn('document.createElement("button")', init_body)

    def test_security_invariants_preserved(self) -> None:
        self.assertIn(SESSION_TOKEN_PLACEHOLDER, self.html)
        self.assertIn("X-OpenGAMS-Token", self.html)
        self.assertIn("&quot;", self.html)
        self.assertIn("&#39;", self.html)
        fmt_match = re.search(r"function fmt\([^)]*\)\s*\{(.*?)\n\}", self.js, re.S)
        self.assertIsNotNone(fmt_match, "fmt function not found")
        self.assertIn("escapeHtml(String(v))", fmt_match.group(1))

    def test_server_serves_accessible_studio_page(self) -> None:
        server = create_studio_server(host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = resp.read().decode("utf-8")
            self.assertNotIn(SESSION_TOKEN_PLACEHOLDER, body)
            self.assertIn('role="tablist"', body)
            self.assertIn('role="tab"', body)
            self.assertIn('role="tabpanel"', body)
            self.assertIn('aria-live="polite"', body)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
