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
#
# Discovers and registers the demo services and workloads created by
# scripts/setup_complex_apphub.sh with their App Hub applications using
# GA gcloud apphub commands.

set -euo pipefail

load_dotenv() {
    local env_file="$1"
    [ -f "${env_file}" ] || return 0
    local line key val
    while IFS= read -r line || [ -n "${line}" ]; do
        line="${line#"${line%%[![:space:]]*}"}"
        [[ -z "${line}" || "${line}" == \#* ]] && continue
        line="${line#export }"
        if [[ "${line}" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
            key="${BASH_REMATCH[1]}"
            val="${BASH_REMATCH[2]}"
            val="${val%"${val##*[![:space:]]}"}"
            if [[ "${val}" =~ ^\"(.*)\"$ || "${val}" =~ ^\'(.*)\'$ ]]; then
                val="${BASH_REMATCH[1]}"
            fi
            if [ -z "${!key+x}" ]; then
                export "${key}=${val}"
            fi
        fi
    done < "${env_file}"
}

load_dotenv ".env"

PROJECT_ID="${GOOGLE_CLOUD_PROJECT:-$(gcloud config get-value project 2>/dev/null || true)}"
if [ -n "${CHAOS_DEFAULT_LOCATION:-}" ]; then
    case "$(printf '%s' "${CHAOS_DEFAULT_LOCATION}" | tr '[:upper:]' '[:lower:]')" in
        global|us|eu)
            echo "[ERROR] CHAOS_DEFAULT_LOCATION='${CHAOS_DEFAULT_LOCATION}' must be a regional GCP location (not global/us/eu)." >&2
            exit 1
            ;;
    esac
    REGION="${CHAOS_DEFAULT_LOCATION}"
elif [ -n "${GOOGLE_CLOUD_LOCATION:-}" ]; then
    case "$(printf '%s' "${GOOGLE_CLOUD_LOCATION}" | tr '[:upper:]' '[:lower:]')" in
        global|us|eu) REGION="us-central1" ;;
        *) REGION="${GOOGLE_CLOUD_LOCATION}" ;;
    esac
else
    REGION="us-central1"
fi
ZONE_C="${ZONE_C:-${REGION}-c}"
APPHUB_LOCATION="${CHAOS_APPHUB_LOCATION:-${APPHUB_LOCATION:-global}}"

if [ -z "${PROJECT_ID}" ]; then
    echo "[ERROR] Could not determine Google Cloud Project ID. Set GOOGLE_CLOUD_PROJECT." >&2
    exit 1
fi

PROJECT_NUM="$(gcloud projects describe "${PROJECT_ID}" --format="value(projectNumber)")"
echo "========================================================================"
echo "[INFO] Registering App Hub resources for ${PROJECT_ID} (Number: ${PROJECT_NUM}, Region: ${REGION})"
echo "========================================================================"

register_apphub_resource() {
    local kind="$1" # "service" or "workload"
    local app_name="$2"
    local keyword="$3"
    local member_id="$4"
    local scan_location="$5"
    local direct_uri="$6"

    local list_cmd collection props_field ref_field lookup_field discovered_segment create_flag
    if [ "${kind}" = "service" ]; then
        list_cmd="discovered-services"
        collection="services"
        props_field="serviceProperties.gcpProject"
        ref_field="serviceReference.uri"
        lookup_field="discoveredService.name"
        discovered_segment="discoveredServices"
        create_flag="--discovered-service"
    else
        list_cmd="discovered-workloads"
        collection="workloads"
        props_field="workloadProperties.gcpProject"
        ref_field="workloadReference.uri"
        lookup_field="discoveredWorkload.name"
        discovered_segment="discoveredWorkloads"
        create_flag="--discovered-workload"
    fi

    echo "[INFO] Looking up ${kind} '${member_id}' (${keyword}) in ${scan_location}..."
    local discovered_id
    discovered_id="$(gcloud apphub "${list_cmd}" list \
        --location="${scan_location}" \
        --project="${PROJECT_ID}" \
        --filter="${props_field}='projects/${PROJECT_ID}'" \
        --format="value(name, ${ref_field})" 2>/dev/null \
        | grep "${keyword}" | head -n 1 | awk '{print $1}' || true)"

    if [ -z "${discovered_id}" ] && [ -n "${direct_uri}" ]; then
        discovered_id="$(gcloud apphub "${list_cmd}" lookup \
            --location="${scan_location}" \
            --uri="${direct_uri}" \
            --project="${PROJECT_ID}" \
            --format="value(${lookup_field})" 2>/dev/null || true)"
    fi

    if [ -z "${discovered_id}" ]; then
        echo "[WARN] Discovered ${kind} for '${keyword}' not yet available in ${scan_location}. Re-run in ~5 minutes."
        return 0
    fi

    discovered_id="$(basename "${discovered_id}")"
    local full_uri="projects/${PROJECT_ID}/locations/${scan_location}/${discovered_segment}/${discovered_id}"

    if gcloud apphub applications "${collection}" describe "${member_id}" \
        --application="${app_name}" --location="${APPHUB_LOCATION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        echo "[INFO] ${kind} '${member_id}' is already registered under '${app_name}'."
    else
        gcloud apphub applications "${collection}" create "${member_id}" \
            --application="${app_name}" \
            --location="${APPHUB_LOCATION}" \
            "${create_flag}=${full_uri}" \
            --display-name="${member_id}" \
            --project="${PROJECT_ID}"
        echo "[INFO] Registered ${kind} '${member_id}' under '${app_name}'."
    fi
}

echo "[INFO] --- App 1: ecommerce-staging (STAGING / MEDIUM) ---"
register_apphub_resource "workload" "ecommerce-staging" "ecommerce-web-mig" "ecommerce-web-workload" "${REGION}" \
    "//compute.googleapis.com/projects/${PROJECT_NUM}/regions/${REGION}/instanceGroups/ecommerce-web-mig"
register_apphub_resource "service" "ecommerce-staging" "ecommerce-staging-db" "ecommerce-db-service" "${REGION}" \
    "//sqladmin.googleapis.com/projects/${PROJECT_NUM}/instances/ecommerce-staging-db"
register_apphub_resource "service" "ecommerce-staging" "ecommerce-http-rule" "ecommerce-frontend-lb" "global" \
    "//compute.googleapis.com/projects/${PROJECT_NUM}/global/forwardingRules/ecommerce-http-rule"

echo "[INFO] --- App 2: payments-prod (PRODUCTION / MISSION_CRITICAL) ---"
register_apphub_resource "workload" "payments-prod" "payments-web-mig" "payments-web-workload" "${REGION}" \
    "//compute.googleapis.com/projects/${PROJECT_NUM}/zones/${ZONE_C}/instanceGroups/payments-web-mig"
register_apphub_resource "service" "payments-prod" "payments-prod-db" "payments-db-service" "${REGION}" \
    "//sqladmin.googleapis.com/projects/${PROJECT_NUM}/instances/payments-prod-db"
register_apphub_resource "service" "payments-prod" "payments-http-rule" "payments-frontend-lb" "global" \
    "//compute.googleapis.com/projects/${PROJECT_NUM}/global/forwardingRules/payments-http-rule"

echo "[INFO] App Hub resource registration finished."
