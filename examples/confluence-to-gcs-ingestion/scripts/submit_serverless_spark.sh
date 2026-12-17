#!/usr/bin/env bash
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

# Packages `src/confluence_ingestion`, uploads artifacts and YAML config to GCS,
# and submits a Serverless for Apache Spark 3.0 (Spark 4.0) batch job.
#
# Usage:
#   ./scripts/submit_serverless_spark.sh \
#     --project my-gcp-project \
#     --region us-central1 \
#     --staging-bucket my-gcs-bucket \
#     --config config/my_confluence.yaml \
#     --service-account sa-confluence@my-gcp-project.iam.gserviceaccount.com \
#     --subnet projects/my-gcp-project/regions/us-central1/subnetworks/default \
#     [--enable-iceberg] \
#     [-- --set source.full_refresh=true]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

GCP_PROJECT=""
GCP_REGION="us-central1"
STAGING_BUCKET=""
STAGING_PREFIX="jobs/confluence-to-gcs"
CONFIG_FILE=""
SERVICE_ACCOUNT=""
SUBNET=""
RUNTIME_VERSION="3.0"
ENABLE_ICEBERG="false"
EXTRA_JOB_ARGS=()

usage() {
  cat <<'EOF'
Usage: submit_serverless_spark.sh [OPTIONS] [-- EXTRA_PYSPARK_ARGS...]

Required:
  --project          GCP project ID
  --staging-bucket   GCS bucket for staging code, config, and Dataproc deps
  --config           Local path to pipeline YAML config

Optional:
  --region           GCP region (default: us-central1)
  --staging-prefix   GCS prefix inside staging bucket (default: jobs/confluence-to-gcs)
  --service-account  Service account email for Serverless Spark workload
  --subnet           VPC subnetwork URI with Private Google Access enabled
  --runtime-version  Serverless Spark runtime version (default: 3.0)
  --enable-iceberg   Attach Apache Iceberg 4.0 runtime JARs for governance sync
  -h, --help         Show this help text
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)
      GCP_PROJECT="$2"
      shift 2
      ;;
    --region)
      GCP_REGION="$2"
      shift 2
      ;;
    --staging-bucket)
      STAGING_BUCKET="$2"
      shift 2
      ;;
    --staging-prefix)
      STAGING_PREFIX="$2"
      shift 2
      ;;
    --config)
      CONFIG_FILE="$2"
      shift 2
      ;;
    --service-account)
      SERVICE_ACCOUNT="$2"
      shift 2
      ;;
    --subnet)
      SUBNET="$2"
      shift 2
      ;;
    --runtime-version)
      RUNTIME_VERSION="$2"
      shift 2
      ;;
    --enable-iceberg)
      ENABLE_ICEBERG="true"
      shift
      ;;
    --)
      shift
      EXTRA_JOB_ARGS=("$@")
      break
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -z "${GCP_PROJECT}" || -z "${STAGING_BUCKET}" || -z "${CONFIG_FILE}" ]]; then
  echo "Error: --project, --staging-bucket, and --config are required." >&2
  usage >&2
  exit 1
fi

if [[ ! -f "${CONFIG_FILE}" ]]; then
  echo "Error: Config file not found: ${CONFIG_FILE}" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
cleanup() {
  rm -rf "${TMP_DIR}"
}
trap cleanup EXIT

ZIP_PATH="${TMP_DIR}/confluence_ingestion.zip"
(
  cd "${PROJECT_ROOT}/src"
  python3 -c '
import pathlib, sys, zipfile
root = pathlib.Path(".")
out = pathlib.Path(sys.argv[1])
with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" not in path.parts:
            zf.write(path, path.as_posix())
' "${ZIP_PATH}"
)

STAGING_URI="gs://${STAGING_BUCKET}/${STAGING_PREFIX}"
MAIN_URI="${STAGING_URI}/python/run_confluence_ingestion.py"
ZIP_URI="${STAGING_URI}/python/confluence_ingestion.zip"
CONFIG_URI="${STAGING_URI}/config/$(basename "${CONFIG_FILE}")"

echo "Uploading package and configuration to ${STAGING_URI}..."
gcloud storage cp "${PROJECT_ROOT}/run_confluence_ingestion.py" "${MAIN_URI}"
gcloud storage cp "${ZIP_PATH}" "${ZIP_URI}"
gcloud storage cp "${CONFIG_FILE}" "${CONFIG_URI}"

SPARK_PROPS="spark.executor.instances=2,spark.executor.cores=4"
if [[ "${ENABLE_ICEBERG}" == "true" ]]; then
  SPARK_PROPS="${SPARK_PROPS},spark.jars.packages=org.apache.iceberg:iceberg-spark-runtime-4.0_2.13:1.11.0"
  SPARK_PROPS="${SPARK_PROPS},spark.sql.extensions=org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions"
fi

CMD=(
  gcloud dataproc batches submit pyspark "${MAIN_URI}"
  --project="${GCP_PROJECT}"
  --region="${GCP_REGION}"
  --version="${RUNTIME_VERSION}"
  --deps-bucket="gs://${STAGING_BUCKET}"
  --py-files="${ZIP_URI}"
  --properties="${SPARK_PROPS}"
)

if [[ -n "${SERVICE_ACCOUNT}" ]]; then
  CMD+=(--service-account="${SERVICE_ACCOUNT}")
fi
if [[ -n "${SUBNET}" ]]; then
  CMD+=(--subnet="${SUBNET}")
fi

CMD+=(-- --config="${CONFIG_URI}")
if [[ ${#EXTRA_JOB_ARGS[@]} -gt 0 ]]; then
  CMD+=("${EXTRA_JOB_ARGS[@]}")
fi

echo "Submitting Serverless for Apache Spark batch..."
"${CMD[@]}"
