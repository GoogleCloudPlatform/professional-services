# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Unit tests for GCP Deprecation Radar CLI."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TOOL_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_ROOT / "src"))

import deprecation_radar  # noqa: E402


class DeprecationRadarTest(unittest.TestCase):

  def setUp(self) -> None:
    self.catalog_path = TOOL_ROOT / "catalog" / "deprecations.yaml"
    self.sample_inventory = TOOL_ROOT / "examples" / "sample_inventory.json"
    self.rules = deprecation_radar.load_catalog(self.catalog_path)

  def test_load_catalog_contains_rules(self) -> None:
    self.assertGreaterEqual(len(self.rules), 4)
    rule_ids = {r["id"] for r in self.rules}
    self.assertIn("gcp-composer-1-eol", rule_ids)
    self.assertIn("gcp-gce-container-declaration", rule_ids)

  def test_evaluate_sample_inventory(self) -> None:
    assets = deprecation_radar.load_inventory_json(self.sample_inventory)
    findings = deprecation_radar.evaluate(assets, self.rules)
    matched_ids = {f["rule_id"] for f in findings}
    self.assertEqual(
        matched_ids,
        {
            "gcp-composer-1-eol",
            "gcp-gce-container-declaration",
            "gcp-gce-legacy-n1",
        },
    )
    # Modern N4 node should not trigger any finding.
    resources = {f["resource"] for f in findings}
    self.assertNotIn(
        "//compute.googleapis.com/projects/my-gcp-project/zones/us-central1-b/instances/modern-api-node",
        resources,
    )

  def test_load_tfstate_and_evaluate(self) -> None:
    tfstate = {
        "resources": [
            {
                "type": "google_compute_instance",
                "name": "legacy_vm",
                "instances": [
                    {
                        "attributes": {
                            "id": "projects/demo/zones/us-central1-a/instances/legacy-vm",
                            "machine_type": "n1-standard-2",
                            "metadata": {"gce-container-declaration": "spec: {}"},
                        }
                    }
                ],
            }
        ]
    }
    with tempfile.TemporaryDirectory() as tmpdir:
      tf_path = Path(tmpdir) / "terraform.tfstate"
      tf_path.write_text(json.dumps(tfstate), encoding="utf-8")
      assets = deprecation_radar.load_tfstate(tf_path)
    findings = deprecation_radar.evaluate(assets, self.rules)
    matched_ids = {f["rule_id"] for f in findings}
    self.assertIn("gcp-gce-container-declaration", matched_ids)
    self.assertIn("gcp-gce-legacy-n1", matched_ids)

  def test_render_markdown_empty_and_non_empty(self) -> None:
    empty_md = deprecation_radar.render_markdown([])
    self.assertIn("No matching deprecations detected.", empty_md)

    assets = deprecation_radar.load_inventory_json(self.sample_inventory)
    findings = deprecation_radar.evaluate(assets, self.rules)
    report_md = deprecation_radar.render_markdown(findings)
    self.assertIn("## GCP Deprecation Radar Report", report_md)
    self.assertIn("**Total Findings:** 3", report_md)

  def test_main_fail_on_high_exit_code(self) -> None:
    argv = [
        "deprecation_radar.py",
        "--inventory-json",
        str(self.sample_inventory),
        "--catalog",
        str(self.catalog_path),
        "--format",
        "json",
        "--fail-on-high",
    ]
    with mock.patch.object(sys, "argv", argv):
      rc = deprecation_radar.main()
    self.assertEqual(rc, 2)


if __name__ == "__main__":
  unittest.main()
