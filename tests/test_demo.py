"""Static checks for Slice C: SPEC.md, web/ demo, root redirect.

These tests read files only; they never execute the demo JavaScript.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"

SIM_LABEL = "in-browser simulation mirroring the Python core rules"
SIM_CREDITS = "simulated credits only"


def read(path):
    return Path(path).read_text(encoding="utf-8")


class DemoFilesTest(unittest.TestCase):
    def test_files_exist(self):
        for rel in (
            "SPEC.md",
            "index.html",
            "web/index.html",
            "web/timebank.js",
            "web/style.css",
            "web/favicon.svg",
        ):
            self.assertTrue((ROOT / rel).is_file(), f"missing {rel}")

    def test_no_external_resources_in_web(self):
        # The SVG xmlns is a namespace identifier, not a fetched resource.
        for path in sorted(WEB.iterdir()):
            if not path.is_file():
                continue
            text = read(path)
            text = text.replace('xmlns="http://www.w3.org/2000/svg"', "")
            self.assertNotIn("http://", text, f"external http in {path.name}")
            self.assertNotIn("https://", text, f"external https in {path.name}")
            self.assertNotRegex(text, r"url\(\s*['\"]?//", f"protocol-relative url in {path.name}")
            self.assertNotIn("@import", text, f"@import in {path.name}")
            self.assertNotRegex(
                text,
                r"""(?:src|href)\s*=\s*["']//""",
                f"protocol-relative src/href in {path.name}",
            )

    def test_demo_references_local_assets_and_favicon(self):
        html = read(WEB / "index.html")
        self.assertIn('href="style.css"', html)
        self.assertIn('src="timebank.js"', html)
        self.assertIn('href="favicon.svg"', html)

    def test_simulation_label_present(self):
        for rel in ("web/index.html", "web/timebank.js", "index.html", "SPEC.md"):
            text = read(ROOT / rel).lower()
            self.assertIn(SIM_CREDITS, text, f"simulated-credits label missing in {rel}")
        html = read(WEB / "index.html").lower()
        self.assertIn(SIM_LABEL.lower(), html)
        js = read(WEB / "timebank.js").lower()
        self.assertIn(SIM_LABEL.lower(), js)

    def test_root_redirect_to_web(self):
        html = read(ROOT / "index.html")
        self.assertIn("web/", html)
        self.assertRegex(html, r'http-equiv="refresh"[^>]*url=web/')
        self.assertIn('href="web/favicon.svg"', html)

    def test_demo_controls_and_accessibility_hooks(self):
        html = read(WEB / "index.html")
        for marker in (
            'id="loading"',
            'id="btn-play"',
            'id="btn-step"',
            'id="btn-reset"',
            'id="slider-interest"',
            'id="slider-patience"',
            'id="slider-capacity"',
            'name="view"',
            'value="fifo"',
            'id="tb-mean"',
            'id="fifo-mean"',
            'id="accounts"',
            'id="queue"',
            'id="log"',
        ):
            self.assertIn(marker, html, f"missing {marker} in web/index.html")
        css = read(WEB / "style.css")
        self.assertIn("prefers-reduced-motion", css)
        js = read(WEB / "timebank.js")
        self.assertIn("prefers-reduced-motion", js)
        self.assertIn("keydown", js)

    def test_js_tick_order_matches_contract(self):
        js = read(WEB / "timebank.js")
        markers = [
            "1. Interest",
            "2. Default check",
            "3. Bids",
            "4. Uniform-price clearing",
            "5. Service",
            "6. Patience",
        ]
        positions = [js.index(m) for m in markers]
        self.assertEqual(positions, sorted(positions), "tick steps out of contract order")
        # Default handling vocabulary must be present and shown in words.
        for word in ("DEFAULT", "restructured", "written off", "halved", "frozen"):
            self.assertIn(word, js)


class SpecTest(unittest.TestCase):
    def test_spec_is_explicitly_not_ietf(self):
        spec = read(ROOT / "SPEC.md")
        self.assertIn("NOT an IETF document", spec)
        self.assertIn("not an RFC", spec)

    def test_spec_key_sections(self):
        spec = read(ROOT / "SPEC.md").lower()
        for section in (
            "abstract",
            "introduction",
            "terminology",
            "accounts and patience issuance",
            "request and bid format",
            "per-tick clearing algorithm",
            "uniform",
            "tie-break",
            "affordability",
            "interest",
            "credit limits, default restructuring, and freeze",
            "accounting and the conservation invariant",
            "fairness and starvation analysis",
            "gaming and security",
            "sybil",
            "wash waiting",
            "bid shading",
            "collusion",
            "default-and-reenter",
            "credit-limit farming",
            "comparison with fifo",
            "strict priority",
            "auction bandwidth",
            "honest limits",
            "identity cost is unsolved",
            "parameter sensitivity",
            "future work",
        ):
            self.assertIn(section, spec, f"SPEC.md missing section/topic: {section}")

    def test_spec_starvation_honesty(self):
        spec = read(ROOT / "SPEC.md")
        # The precise claim: patience funds a bid, default bid does not age.
        self.assertIn("starvation is possible", spec)
        self.assertIn("default bid is urgency", spec)
        self.assertIn("ageing", spec.lower())
        self.assertRegex(spec, r"funds a winning bid; it does not place one")


if __name__ == "__main__":
    unittest.main()
