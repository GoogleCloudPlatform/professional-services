#!/usr/bin/env python3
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
"""GCP Deprecation Radar CLI.

Scans a GCP resource inventory (JSON export, Terraform state, or live Cloud
Asset Inventory API) against a curated YAML deprecation catalog and emits a
Markdown or JSON risk matrix.
"""

import argparse
import datetime
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List

import yaml


def load_catalog(catalog_path: Path) -> List[Dict[str, Any]]:
  with catalog_path.open("r", encoding="utf-8") as fh:
    data = yaml.safe_load(fh)
  return data.get("deprecations", [])


def load_inventory_json(path: Path) -> List[Dict[str, Any]]:
  with path.open("r", encoding="utf-8") as fh:
    data = json.load(fh)
  return data.get("assets", []) if isinstance(data, dict) else data


def load_tfstate(path: Path) -> List[Dict[str, Any]]:
  with path.open("r", encoding="utf-8") as fh:
    state = json.load(fh)
  assets: List[Dict[str, Any]] = []
  for res in state.get("resources", []):
    tf_type = res.get("type", "")
    for inst in res.get("instances", []):
      attrs = inst.get("attributes", {})
      metadata = attrs.get("metadata") or {}
      assets.append({
          "name": attrs.get("id") or attrs.get("name") or res.get("name"),
          "tf_resource_type": tf_type,
          "machine_type": attrs.get("machine_type", ""),
          "image_version": (
              (attrs.get("config") or [{}])[0]
              .get("software_config", [{}])[0]
              .get("image_version", "")
              if isinstance(attrs.get("config"), list) and attrs.get("config")
              else ""
          ),
          "metadata_keys": ",".join(metadata.keys()) if isinstance(metadata, dict) else "",
      })
  return assets


def load_live_cloud_assets(project_id: str) -> List[Dict[str, Any]]:
  try:
    from google.cloud import asset_v1  # type: ignore
  except ImportError as exc:
    raise SystemExit(
        "Live --project scanning requires google-cloud-asset. "
        "Install with: pip install google-cloud-asset"
    ) from exc

  client = asset_v1.AssetServiceClient()
  parent = f"projects/{project_id}"
  assets: List[Dict[str, Any]] = []
  request = asset_v1.ListAssetsRequest(
      parent=parent,
      content_type=asset_v1.ContentType.RESOURCE,
  )
  for asset in client.list_assets(request=request):
    res_data = dict(asset.resource.data) if asset.resource else {}
    metadata_items = (res_data.get("metadata") or {}).get("items", [])
    metadata_keys = ",".join(
        item.get("key", "") for item in metadata_items if isinstance(item, dict)
    )
    assets.append({
        "name": asset.name,
        "asset_type": asset.asset_type,
        "machine_type": str(res_data.get("machineType", "")),
        "image_version": str(
            (res_data.get("config") or {})
            .get("softwareConfig", {})
            .get("imageVersion", "")
        ),
        "metadata_keys": metadata_keys,
    })
  return assets


def evaluate(
    assets: List[Dict[str, Any]], rules: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
  today = datetime.date.today()
  findings: List[Dict[str, Any]] = []
  for asset in assets:
    for rule in rules:
      type_match = (
          asset.get("asset_type") == rule.get("asset_type")
          or asset.get("tf_resource_type") == rule.get("tf_resource_type")
      )
      if not type_match:
        continue
      field_val = str(asset.get(rule["match_field"], ""))
      if re.search(rule["match_regex"], field_val):
        eol = datetime.date.fromisoformat(rule["eol_date"])
        days_left = (eol - today).days
        findings.append({
            "rule_id": rule["id"],
            "service": rule["service"],
            "title": rule["title"],
            "severity": rule["severity"],
            "eol_date": rule["eol_date"],
            "days_remaining": days_left,
            "resource": asset.get("name", "unknown"),
            "matched_value": field_val,
            "recommendation": rule["recommendation"],
            "migration_guide": rule["migration_guide"],
        })
  findings.sort(key=lambda x: (x["days_remaining"], x["severity"]))
  return findings


def render_markdown(findings: List[Dict[str, Any]]) -> str:
  if not findings:
    return "## GCP Deprecation Radar\n\nNo matching deprecations detected.\n"
  lines = [
      "## GCP Deprecation Radar Report",
      "",
      f"**Total Findings:** {len(findings)}",
      "",
      "| Severity | Service | Resource | EOL Date | Days Left | Recommendation |",
      "| :--- | :--- | :--- | :--- | :---: | :--- |",
  ]
  for f in findings:
    lines.append(
        f"| **{f['severity']}** | {f['service']} | `{f['resource']}` "
        f"| {f['eol_date']} | {f['days_remaining']} | {f['recommendation']} |"
    )
  return "\n".join(lines) + "\n"


def main() -> int:
  parser = argparse.ArgumentParser(description="Scan GCP resources for deprecations.")
  src = parser.add_mutually_exclusive_group(required=True)
  src.add_argument("--inventory-json", type=Path, help="Path to asset inventory JSON.")
  src.add_argument("--tfstate", type=Path, help="Path to terraform.tfstate JSON.")
  src.add_argument("--project", help="GCP Project ID for live Cloud Asset Inventory scan.")
  parser.add_argument(
      "--catalog",
      type=Path,
      default=Path(__file__).resolve().parent.parent / "catalog" / "deprecations.yaml",
      help="Path to deprecations YAML catalog.",
  )
  parser.add_argument(
      "--format", choices=["markdown", "json"], default="markdown"
  )
  parser.add_argument(
      "--fail-on-high",
      action="store_true",
      help="Exit with code 2 if any HIGH severity finding is detected.",
  )
  args = parser.parse_args()

  rules = load_catalog(args.catalog)
  if args.inventory_json:
    assets = load_inventory_json(args.inventory_json)
  elif args.tfstate:
    assets = load_tfstate(args.tfstate)
  else:
    assets = load_live_cloud_assets(args.project)

  findings = evaluate(assets, rules)
  if args.format == "json":
    print(json.dumps(findings, indent=2))
  else:
    print(render_markdown(findings))

  if args.fail_on_high and any(f["severity"] == "HIGH" for f in findings):
    return 2
  return 0


if __name__ == "__main__":
  sys.exit(main())
