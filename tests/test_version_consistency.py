"""
test_version_consistency.py - Release Metadata Version Synchronization Guard.

Ensures that package.xml, setup.py, and CHANGELOG.rst declare identical
package versions prior to any release, tag, or Debian build.
"""

import pathlib
import re
import unittest
import xml.etree.ElementTree as ET

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


class TestVersionConsistency(unittest.TestCase):
    """Guards against version drift across package manifests and changelogs."""

    def setUp(self):
        self.pkg_xml_path = REPO_ROOT / "package.xml"
        self.setup_py_path = REPO_ROOT / "setup.py"
        self.changelog_path = REPO_ROOT / "CHANGELOG.rst"

        self.assertTrue(
            self.pkg_xml_path.is_file(),
            f"Missing package.xml at {self.pkg_xml_path}",
        )
        self.assertTrue(
            self.setup_py_path.is_file(),
            f"Missing setup.py at {self.setup_py_path}",
        )
        self.assertTrue(
            self.changelog_path.is_file(),
            f"Missing CHANGELOG.rst at {self.changelog_path}",
        )

    def test_all_release_versions_match(self):
        """Assert package.xml, setup.py, and CHANGELOG.rst top version are identical."""
        # 1. Parse package.xml <version>
        tree = ET.parse(self.pkg_xml_path)
        root = tree.getroot()
        version_elem = root.find("version")
        self.assertIsNotNone(version_elem, "No <version> tag found in package.xml")
        pkg_version = version_elem.text.strip()

        # 2. Parse setup.py version = "..."
        setup_text = self.setup_py_path.read_text(encoding="utf-8")
        setup_match = re.search(r'version\s*=\s*["\']([^"\']+)["\']', setup_text)
        self.assertIsNotNone(setup_match, "No version string literal found in setup.py")
        setup_version = setup_match.group(1).strip()

        # 3. Parse CHANGELOG.rst top release entry header (e.g., '2.5.0 (2026-11-28)')
        changelog_text = self.changelog_path.read_text(encoding="utf-8")
        chg_match = re.search(r"^([0-9]+\.[0-9]+\.[0-9]+)", changelog_text, re.MULTILINE)
        self.assertIsNotNone(chg_match, "No SemVer entry found at top of CHANGELOG.rst")
        changelog_version = chg_match.group(1).strip()

        # 4. Verify SemVer format X.Y.Z
        semver_pattern = r"^[0-9]+\.[0-9]+\.[0-9]+$"
        self.assertRegex(
            pkg_version,
            semver_pattern,
            f"package.xml version '{pkg_version}' is not valid SemVer (X.Y.Z)",
        )

        # 5. Assert strict synchronization across all three files
        self.assertEqual(
            pkg_version,
            setup_version,
            f"Version mismatch: package.xml ({pkg_version}) != setup.py ({setup_version})",
        )
        self.assertEqual(
            pkg_version,
            changelog_version,
            f"Version mismatch: package.xml ({pkg_version}) != CHANGELOG.rst ({changelog_version})",
        )


if __name__ == "__main__":
    unittest.main()
