import json
import shutil
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from scripts import build_profile

REPO_ROOT = Path(__file__).resolve().parent.parent


class BuildProfileTests(unittest.TestCase):
    def _copy_inputs(self, dest: Path) -> None:
        shutil.copy2(REPO_ROOT / "profile.config.json", dest / "profile.config.json")
        shutil.copytree(REPO_ROOT / "templates", dest / "templates")

    def test_mock_render_generates_valid_xml_and_templates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._copy_inputs(root)

            rc = build_profile.main(["--root", str(root), "--mock"])
            self.assertEqual(rc, 0)

            expected_svgs = [
                root / "profile" / "hero-light.svg",
                root / "profile" / "hero-dark.svg",
                root / "profile" / "telemetry-light.svg",
                root / "profile" / "telemetry-dark.svg",
            ]
            for svg_path in expected_svgs:
                self.assertTrue(svg_path.exists(), f"Missing {svg_path}")
                tree = ET.fromstring(svg_path.read_text(encoding="utf-8"))
                self.assertTrue(tree.tag.endswith("svg"))

            self.assertIn("#f8f5ef", (root / "profile" / "hero-light.svg").read_text())
            self.assertIn("#211d22", (root / "profile" / "hero-dark.svg").read_text())

            readme = (root / "README.md").read_text(encoding="utf-8")
            llms = (root / "llms.txt").read_text(encoding="utf-8")

            for doc in (readme, llms):
                self.assertNotIn("{{", doc)
                self.assertIn("https://willson.id", doc)
                self.assertIn("small-rust-pdf-opener", doc)
                self.assertIn("unlimited-ocr-mlx", doc)

            self.assertIn("# Gregorius Willson", readme)
            self.assertIn("<summary>Detailed activity</summary>", readme)
            self.assertIn("Weekly contributions, oldest to latest", readme)
            self.assertNotIn('<td width="50%"', readme)
            self.assertNotIn("metrics-isocalendar.svg", readme)
            self.assertNotIn("4-productive-time.svg", readme)

    def test_idempotency_and_check_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._copy_inputs(root)

            self.assertEqual(build_profile.main(["--root", str(root), "--mock"]), 0)
            first_pass = {
                p.relative_to(root): p.read_text(encoding="utf-8")
                for p in root.rglob("*")
                if p.is_file()
            }

            self.assertEqual(build_profile.main(["--root", str(root), "--mock"]), 0)
            second_pass = {
                p.relative_to(root): p.read_text(encoding="utf-8")
                for p in root.rglob("*")
                if p.is_file()
            }
            self.assertEqual(first_pass, second_pass)
            self.assertEqual(build_profile.main(["--root", str(root), "--mock", "--check"]), 0)

    def test_deep_dive_analytics_included_when_assets_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._copy_inputs(root)
            (root / "profile" / "summary-light").mkdir(parents=True)
            (root / "profile" / "summary-dark").mkdir(parents=True)

            for rel in (
                "profile/metrics-isocalendar.svg",
                "profile/summary-light/4-productive-time.svg",
                "profile/summary-dark/4-productive-time.svg",
                "profile/summary-light/2-most-commit-language.svg",
                "profile/summary-dark/2-most-commit-language.svg",
            ):
                (root / rel).write_text("<svg xmlns='http://www.w3.org/2000/svg'/>", encoding="utf-8")

            self.assertEqual(build_profile.main(["--root", str(root), "--mock"]), 0)
            readme = (root / "README.md").read_text(encoding="utf-8")
            self.assertIn("./profile/metrics-isocalendar.svg", readme)
            self.assertIn("./profile/summary-dark/4-productive-time.svg", readme)
            self.assertIn("./profile/summary-light/2-most-commit-language.svg", readme)

    def test_xml_escaping_and_empty_fallbacks(self) -> None:
        config = json.loads((REPO_ROOT / "profile.config.json").read_text(encoding="utf-8"))
        metrics = build_profile.ProfileMetrics(
            total_contributions_12m=0,
            restricted_contributions_12m=0,
            public_repos=1,
            pull_requests_12m=0,
            total_stars=0,
            weekly_counts=[0] * 12,
            top_languages=[],
            repo_stars={},
            recent_repos=[
                build_profile.RepoSummary(
                    name="alpha&beta",
                    name_with_owner="will702/alpha&beta",
                    description="Handles A & B <script> | pipes > cleanly",
                    url="https://github.com/will702/alpha",
                    stars=0,
                    language="Python",
                    pushed_at="2026-11-01T00:00:00Z",
                )
            ],
        )

        hero = build_profile.render_hero_svg(config, "dark")
        telemetry = build_profile.render_telemetry_svg(config, metrics, "light")
        ET.fromstring(hero)
        ET.fromstring(telemetry)
        self.assertIn("No language telemetry available yet.", telemetry)

        recent_html = build_profile.render_recent_activity_html(metrics)
        self.assertIn("alpha&amp;beta", recent_html)
        self.assertIn("A &amp; B &lt;script&gt; | pipes &gt;", recent_html)
        self.assertNotIn("<script>", recent_html)
        self.assertEqual(telemetry.count("<title>Week "), 12)


if __name__ == "__main__":
    unittest.main()
