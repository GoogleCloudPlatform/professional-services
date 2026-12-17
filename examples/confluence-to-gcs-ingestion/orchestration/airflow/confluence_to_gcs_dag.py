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
"""Sample Cloud Composer DAG scheduling Serverless for Apache Spark batches."""

from __future__ import annotations

import datetime
import os

try:
    from airflow.sdk import DAG, Param  # type: ignore[import-not-found]
except ImportError:
    from airflow.models.dag import DAG  # type: ignore[no-redef]
    from airflow.models.param import Param  # type: ignore[no-redef]

from airflow.providers.google.cloud.operators.dataproc import (
    DataprocCreateBatchOperator,)

GCP_PROJECT_ID = os.environ.get("GCP_PROJECT", "<YOUR_GCP_PROJECT_ID>")
GCP_REGION = os.environ.get("COMPOSER_LOCATION", "us-central1")
STAGING_BUCKET = os.environ.get("CONFLUENCE_STAGING_BUCKET",
                                "<YOUR_GCS_BUCKET>")
STAGING_PREFIX = os.environ.get("CONFLUENCE_STAGING_PREFIX",
                                "jobs/confluence-to-gcs").strip("/")
SPARK_SUBNET = os.environ.get(
    "CONFLUENCE_SPARK_SUBNET",
    f"projects/{GCP_PROJECT_ID}/regions/{GCP_REGION}/subnetworks/default",
)
SPARK_SERVICE_ACCOUNT = os.environ.get(
    "CONFLUENCE_SPARK_SA",
    f"sa-confluence-ingest@{GCP_PROJECT_ID}.iam.gserviceaccount.com",
)
SPARK_RUNTIME_VERSION = os.environ.get("CONFLUENCE_SPARK_RUNTIME", "3.0")

# Include try_number so retries and manual task clears do not hit HTTP 409.
BATCH_ID = "confluence-ingest-{{ ts_nodash | lower }}-t{{ ti.try_number }}"

# Only append --set overrides when explicitly supplied via DAG run params so
# scheduled runs preserve every value defined in the YAML configuration file.
PYSPARK_ARGS_TEMPLATE = (
    "{% set args = ['--config=' ~ params.config_gcs_uri] %}"
    "{% if params.full_refresh is not none %}"
    "{% set _ = args.append("
    "'--set=source.full_refresh=' ~ params.full_refresh) %}"
    "{% endif %}"
    "{% if params.include_acls is not none %}"
    "{% set _ = args.append("
    "'--set=source.include_acls=' ~ params.include_acls) %}"
    "{% endif %}"
    "{% if params.space_key_filter %}"
    "{% set _ = args.append("
    "'--set=source.space_key_filter=' ~ params.space_key_filter) %}"
    "{% endif %}"
    "{{ args }}")

with DAG(
        dag_id="confluence_to_gcs_serverless_spark",
        description=(
            "Incremental Atlassian Confluence (Cloud v2 / Data Center v1) "
            "ingestion to GCS via Serverless for Apache Spark."),
        schedule="0 */4 * * *",
        start_date=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        catchup=False,
        max_active_runs=1,
        render_template_as_native_obj=True,
        tags=["confluence", "gcs", "serverless-spark", "unstructured"],
        params={
            "config_gcs_uri":
                Param(
                    default=(f"gs://{STAGING_BUCKET}/{STAGING_PREFIX}/config/"
                             "confluence_to_gcs.yaml"),
                    type="string",
                    description="GCS URI of the pipeline YAML config file.",
                ),
            "full_refresh":
                Param(
                    default=None,
                    type=["null", "boolean"],
                    description=(
                        "Optional override: set true to ignore stored GCS "
                        "watermark and re-sync all pages."),
                ),
            "include_acls":
                Param(
                    default=None,
                    type=["null", "boolean"],
                    description=(
                        "Optional override: enable or disable read ACL "
                        "extraction."),
                ),
            "space_key_filter":
                Param(
                    default=None,
                    type=["null", "string"],
                    description=(
                        "Optional override: comma-separated Confluence space "
                        "keys."),
                ),
        },
) as dag:
    submit_confluence_batch = DataprocCreateBatchOperator(
        task_id="run_confluence_to_gcs_spark_batch",
        project_id=GCP_PROJECT_ID,
        region=GCP_REGION,
        batch_id=BATCH_ID,
        batch={
            "pyspark_batch": {
                "main_python_file_uri":
                    (f"gs://{STAGING_BUCKET}/{STAGING_PREFIX}/python/"
                     "run_confluence_ingestion.py"),
                "python_file_uris": [
                    (f"gs://{STAGING_BUCKET}/{STAGING_PREFIX}/python/"
                     "confluence_ingestion.zip")
                ],
                "args": PYSPARK_ARGS_TEMPLATE,
            },
            "runtime_config": {
                "version": SPARK_RUNTIME_VERSION,
                "properties": {
                    "spark.executor.cores": "4",
                    "spark.dynamicAllocation.enabled": "true",
                    "spark.dynamicAllocation.initialExecutors": "2",
                    "spark.dynamicAllocation.minExecutors": "2",
                    "spark.dynamicAllocation.maxExecutors": "4",
                },
            },
            "environment_config": {
                "execution_config": {
                    "service_account": SPARK_SERVICE_ACCOUNT,
                    "subnetwork_uri": SPARK_SUBNET,
                }
            },
        },
    )
