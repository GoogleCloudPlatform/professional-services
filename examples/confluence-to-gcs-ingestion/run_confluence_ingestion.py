#!/usr/bin/env python3
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Thin PySpark driver entrypoint for Serverless for Apache Spark batches.

Submit alongside the zipped `confluence_ingestion` package:
  gcloud dataproc batches submit pyspark run_confluence_ingestion.py \
      --py-files=confluence_ingestion.zip \
      -- --config=gs://<bucket>/config/confluence_to_gcs.yaml
"""

import os
import sys

# Support local execution without installing the package first.
_SRC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if os.path.isdir(_SRC_DIR) and _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

from confluence_ingestion.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
