# GCP Deprecation Radar

A lightweight CLI and GitHub Action that scans a Google Cloud footprint (via Cloud Asset Inventory exports, live Cloud Asset API, or Terraform state) and matches active resources against a versioned YAML catalog of upcoming Google Cloud deprecations and end-of-support milestones.

> **Disclaimer:** This is not an officially supported Google product. This project is for demonstration and operational advisory purposes only. Always verify deprecation dates and migration paths against official [Google Cloud Release Notes](https://cloud.google.com/release-notes). Use of Google Cloud APIs is subject to the [Google Cloud Terms of Service](https://cloud.google.com/terms).

## Architecture

```mermaid
flowchart LR
    A[Cloud Asset Inventory / Terraform State] --> B[deprecation_radar.py]
    C[catalog/deprecations.yaml] --> B
    B --> D[Markdown Risk Matrix]
    B --> E[JSON CI/CD Output]
```

## 1-Minute Quickstart

Run locally against the bundled sample inventory (zero GCP credentials required):

```bash
python3 src/deprecation_radar.py \
  --inventory-json examples/sample_inventory.json \
  --catalog catalog/deprecations.yaml \
  --format markdown
```

### Live Cloud Asset Inventory Scan

```bash
pip install -r requirements.txt
gcloud auth application-default login
python3 src/deprecation_radar.py \
  --project my-gcp-project \
  --catalog catalog/deprecations.yaml
```

### Terraform State Scan

```bash
python3 src/deprecation_radar.py \
  --tfstate path/to/terraform.tfstate \
  --catalog catalog/deprecations.yaml
```

## Running Unit Tests

```bash
python3 -m unittest discover -s tests -v
```

## GitHub Action Integration

See [`examples/github-workflow-deprecation-check.yml`](examples/github-workflow-deprecation-check.yml) for a ready-to-use CI workflow that fails or warns on pull requests introducing deprecated GCP resource configurations.

## Security & Vulnerability Reporting

Google's Open Source Vulnerability Rewards Program (VRP) may apply to eligible projects hosted in Google-owned GitHub organizations. To report a security issue, please follow the instructions at https://g.co/vulnz.

## Contributing

See [CONTRIBUTING.md](../../CONTRIBUTING.md).

## License

Apache License 2.0. See [LICENSE](../../LICENSE).
