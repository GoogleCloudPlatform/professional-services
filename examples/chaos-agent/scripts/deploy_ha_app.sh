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
# Provisions a FIT-compatible HA demo application (Regional HA Cloud SQL +
# Regional External Application Load Balancer + Regional MIG + Cloud NAT)
# with a dedicated least-privilege workflow service account, then registers
# the resources in Google Cloud App Hub.
#
# Usage:
#   ./scripts/deploy_ha_app.sh            # Provision demo resources
#   ./scripts/deploy_ha_app.sh --teardown # Delete demo resources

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

MODE="deploy"
if [ "${1:-}" = "--teardown" ]; then
    MODE="teardown"
elif [ -n "${1:-}" ]; then
    echo "[ERROR] Unknown argument: $1. Usage: $0 [--teardown]" >&2
    exit 1
fi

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
VPC_NETWORK="${VPC_NETWORK:-default}"
PROXY_SUBNET_NAME="${PROXY_SUBNET_NAME:-proxy-only-subnet-ha}"
PROXY_SUBNET_RANGE="${PROXY_SUBNET_RANGE:-192.168.0.0/23}"
ROUTER_NAME="${ROUTER_NAME:-ha-demo-router}"
NAT_NAME="${NAT_NAME:-ha-demo-nat}"

WORKFLOW_SA_NAME="${CHAOS_WORKFLOW_SA_NAME:-chaos-workflow-sa}"
SQL_INSTANCE_NAME="${SQL_INSTANCE_NAME:-ha-postgres-db}"
SQL_DB_VERSION="${SQL_DB_VERSION:-POSTGRES_15}"
SQL_CPU="${SQL_CPU:-1}"
SQL_MEMORY="${SQL_MEMORY:-4GB}"

MIG_TEMPLATE_NAME="${MIG_TEMPLATE_NAME:-ha-mig-template}"
MIG_NAME="${MIG_NAME:-ha-mig}"
MIG_MACHINE_TYPE="${MIG_MACHINE_TYPE:-e2-micro}"
MIG_SIZE="${MIG_SIZE:-2}"
ALB_HC_NAME="${ALB_HC_NAME:-ha-regional-hc}"
ALB_BACKEND_NAME="${ALB_BACKEND_NAME:-ha-regional-backend}"
ALB_URL_MAP_NAME="${ALB_URL_MAP_NAME:-ha-regional-url-map}"
ALB_PROXY_NAME="${ALB_PROXY_NAME:-ha-regional-http-proxy}"
ALB_FWD_RULE_NAME="${ALB_FWD_RULE_NAME:-ha-regional-forwarding-rule}"
ALB_FW_RULE_NAME="${ALB_FW_RULE_NAME:-ha-allow-hc-and-proxy}"
URL_MAP_MAX_RETRIES="${URL_MAP_MAX_RETRIES:-30}"
URL_MAP_RETRY_SLEEP_SECONDS="${URL_MAP_RETRY_SLEEP_SECONDS:-10}"

APP_NAME="${APPHUB_APP_NAME:-ha-staging-app}"
APPHUB_LOCATION="${CHAOS_APPHUB_LOCATION:-${APPHUB_LOCATION:-global}}"
APPHUB_SCOPE_TYPE="${APPHUB_SCOPE_TYPE:-GLOBAL}"

if [ -z "${PROJECT_ID}" ]; then
    echo "[ERROR] Could not determine Google Cloud Project ID. Set GOOGLE_CLOUD_PROJECT." >&2
    exit 1
fi

teardown_resources() {
    echo "========================================================================"
    echo "[INFO] Tearing down HA demo resources in ${PROJECT_ID} (${REGION})"
    echo "========================================================================"
    gcloud apphub applications services delete ha-db-service --application="${APP_NAME}" --location="${APPHUB_LOCATION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud apphub applications services delete ha-regional-alb-service --application="${APP_NAME}" --location="${APPHUB_LOCATION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud apphub applications workloads delete ha-mig-workload --application="${APP_NAME}" --location="${APPHUB_LOCATION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud apphub applications delete "${APP_NAME}" --location="${APPHUB_LOCATION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true

    gcloud compute forwarding-rules delete "${ALB_FWD_RULE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute target-http-proxies delete "${ALB_PROXY_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute url-maps delete "${ALB_URL_MAP_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute backend-services delete "${ALB_BACKEND_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute health-checks delete "${ALB_HC_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute instance-groups managed delete "${MIG_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute instance-templates delete "${MIG_TEMPLATE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute firewall-rules delete "${ALB_FW_RULE_NAME}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute routers nats delete "${NAT_NAME}" --router="${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute routers delete "${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute networks subnets delete "${PROXY_SUBNET_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud sql instances delete "${SQL_INSTANCE_NAME}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    echo "[INFO] Teardown complete. Dedicated workflow SA '${WORKFLOW_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com' was retained."
}

if [ "${MODE}" = "teardown" ]; then
    teardown_resources
    exit 0
fi

PROJECT_NUM="$(gcloud projects describe "${PROJECT_ID}" --format="value(projectNumber)")"

echo "========================================================================"
echo "[INFO] Provisioning HA Demo Infrastructure in ${REGION}"
echo "[INFO] Project ID: ${PROJECT_ID} (Number: ${PROJECT_NUM})"
echo "========================================================================"

# 1. Dedicated least-privilege workflow service account
WORKFLOW_SA="${WORKFLOW_SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
echo "[INFO] Ensuring least-privilege workflow service account (${WORKFLOW_SA})..."
if ! gcloud iam service-accounts describe "${WORKFLOW_SA}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud iam service-accounts create "${WORKFLOW_SA_NAME}" \
        --display-name="ChaosAgent Least-Privilege Workflow SA" \
        --project="${PROJECT_ID}"
fi

for ROLE in roles/workflows.invoker roles/faulttesting.operator roles/monitoring.viewer roles/logging.logWriter; do
    gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
        --member="serviceAccount:${WORKFLOW_SA}" \
        --role="${ROLE}" \
        --quiet >/dev/null
done

SCHED_PAUSE_ROLE_ID="chaosWorkflowSchedulerPauser"
if ! gcloud iam roles describe "${SCHED_PAUSE_ROLE_ID}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud iam roles create "${SCHED_PAUSE_ROLE_ID}" \
        --project="${PROJECT_ID}" \
        --title="ChaosAgent Workflow Scheduler Pauser" \
        --description="Grants cloudscheduler.jobs.pause so one-shot ChaosAgent workflows can pause their Scheduler trigger." \
        --permissions="cloudscheduler.jobs.pause" \
        --stage=GA \
        --quiet >/dev/null
else
    ROLE_DELETED="$(gcloud iam roles describe "${SCHED_PAUSE_ROLE_ID}" --project="${PROJECT_ID}" --format="value(deleted)")"
    if [ "${ROLE_DELETED}" = "True" ] || [ "${ROLE_DELETED}" = "true" ]; then
        gcloud iam roles undelete "${SCHED_PAUSE_ROLE_ID}" --project="${PROJECT_ID}" --quiet >/dev/null
    fi
fi
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${WORKFLOW_SA}" \
    --role="projects/${PROJECT_ID}/roles/${SCHED_PAUSE_ROLE_ID}" \
    --quiet >/dev/null

echo "[INFO] Set CHAOS_WORKFLOW_SA_EMAIL=${WORKFLOW_SA} in your .env before deploying safety workflows."

# 2. Enable required APIs (including Cloud Asset Inventory and Cloud Monitoring)
echo "[INFO] Enabling required Google Cloud APIs..."
gcloud services enable \
    apphub.googleapis.com \
    cloudasset.googleapis.com \
    monitoring.googleapis.com \
    sqladmin.googleapis.com \
    compute.googleapis.com \
    faulttesting.googleapis.com \
    workflows.googleapis.com \
    cloudscheduler.googleapis.com \
    workflowexecutions.googleapis.com \
    --project="${PROJECT_ID}"

# 3. Proxy-only subnet, Cloud Router + Cloud NAT (for private --no-address VMs), and health-check firewall
PROXY_SUBNET_INFO="$(gcloud compute networks subnets list \
    --filter="purpose=REGIONAL_MANAGED_PROXY AND region:(${REGION}) AND network:(${VPC_NETWORK})" \
    --project="${PROJECT_ID}" \
    --limit=1 \
    --format="value[separator= ](name,ipCidrRange)")"
if [ -z "${PROXY_SUBNET_INFO}" ]; then
    echo "[INFO] Creating Proxy-Only Subnet '${PROXY_SUBNET_NAME}' (${PROXY_SUBNET_RANGE})..."
    gcloud compute networks subnets create "${PROXY_SUBNET_NAME}" \
        --purpose=REGIONAL_MANAGED_PROXY \
        --role=ACTIVE \
        --region="${REGION}" \
        --network="${VPC_NETWORK}" \
        --range="${PROXY_SUBNET_RANGE}" \
        --project="${PROJECT_ID}"
    EFFECTIVE_PROXY_RANGE="${PROXY_SUBNET_RANGE}"
else
    read -r EXISTING_PROXY_SUBNET EXISTING_PROXY_RANGE <<< "${PROXY_SUBNET_INFO}"
    EFFECTIVE_PROXY_RANGE="${EXISTING_PROXY_RANGE:-${PROXY_SUBNET_RANGE}}"
    echo "[INFO] Reusing existing Proxy-Only Subnet '${EXISTING_PROXY_SUBNET}' (${EFFECTIVE_PROXY_RANGE})."
fi

if ! gcloud compute routers describe "${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute routers create "${ROUTER_NAME}" \
        --network="${VPC_NETWORK}" \
        --region="${REGION}" \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute routers nats describe "${NAT_NAME}" --router="${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute routers nats create "${NAT_NAME}" \
        --router="${ROUTER_NAME}" \
        --region="${REGION}" \
        --nat-all-subnet-ip-ranges \
        --auto-allocate-nat-external-ips \
        --project="${PROJECT_ID}"
fi

if ! gcloud compute firewall-rules describe "${ALB_FW_RULE_NAME}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute firewall-rules create "${ALB_FW_RULE_NAME}" \
        --network="${VPC_NETWORK}" \
        --allow=tcp:80 \
        --source-ranges="130.211.0.0/22,35.191.0.0/16,${EFFECTIVE_PROXY_RANGE}" \
        --target-tags="chaos-demo-web" \
        --project="${PROJECT_ID}"
fi

# 4. Provision HA Regional Cloud SQL and Regional ALB + MIG in parallel
pids=()

(
    echo "[SQL] Ensuring HA Regional Cloud SQL instance '${SQL_INSTANCE_NAME}'..."
    if ! gcloud sql instances describe "${SQL_INSTANCE_NAME}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        gcloud sql instances create "${SQL_INSTANCE_NAME}" \
            --database-version="${SQL_DB_VERSION}" \
            --cpu="${SQL_CPU}" \
            --memory="${SQL_MEMORY}" \
            --region="${REGION}" \
            --availability-type=REGIONAL \
            --project="${PROJECT_ID}"
    fi
) &
pids+=($!)

(
    echo "[ALB] Ensuring Regional MIG and External Managed ALB..."
    if ! gcloud compute instance-templates describe "${MIG_TEMPLATE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        gcloud compute instance-templates create "${MIG_TEMPLATE_NAME}" \
            --machine-type="${MIG_MACHINE_TYPE}" \
            --network="${VPC_NETWORK}" \
            --no-address \
            --shielded-secure-boot \
            --tags="chaos-demo-web" \
            --metadata=startup-script="#!/bin/bash
              apt-get update && apt-get install -y apache2
              echo 'ChaosAgent HA Demo Node: ' \$(hostname) > /var/www/html/index.html" \
            --region="${REGION}" \
            --project="${PROJECT_ID}"
    fi

    if ! gcloud compute instance-groups managed describe "${MIG_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        gcloud compute instance-groups managed create "${MIG_NAME}" \
            --template="${MIG_TEMPLATE_NAME}" \
            --template-region="${REGION}" \
            --size="${MIG_SIZE}" \
            --region="${REGION}" \
            --project="${PROJECT_ID}"
    fi

    if ! gcloud compute health-checks describe "${ALB_HC_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        gcloud compute health-checks create http "${ALB_HC_NAME}" \
            --region="${REGION}" \
            --port=80 \
            --project="${PROJECT_ID}"
    fi

    if ! gcloud compute backend-services describe "${ALB_BACKEND_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        gcloud compute backend-services create "${ALB_BACKEND_NAME}" \
            --load-balancing-scheme=EXTERNAL_MANAGED \
            --protocol=HTTP \
            --health-checks="${ALB_HC_NAME}" \
            --health-checks-region="${REGION}" \
            --region="${REGION}" \
            --project="${PROJECT_ID}"
    fi

    EXISTING_BACKENDS="$(gcloud compute backend-services describe "${ALB_BACKEND_NAME}" \
        --region="${REGION}" --project="${PROJECT_ID}" --format="value(backends[].group)" || true)"
    if [[ ";${EXISTING_BACKENDS};" != *"/instanceGroups/${MIG_NAME}"* ]]; then
        gcloud compute backend-services add-backend "${ALB_BACKEND_NAME}" \
            --instance-group="${MIG_NAME}" \
            --instance-group-region="${REGION}" \
            --region="${REGION}" \
            --project="${PROJECT_ID}"
    fi

    if ! gcloud compute url-maps describe "${ALB_URL_MAP_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        url_map_created=false
        for ((i = 1; i <= URL_MAP_MAX_RETRIES; i++)); do
            if gcloud compute url-maps create "${ALB_URL_MAP_NAME}" \
                --default-service="${ALB_BACKEND_NAME}" \
                --region="${REGION}" \
                --project="${PROJECT_ID}" >/dev/null 2>&1; then
                url_map_created=true
                break
            fi
            sleep "${URL_MAP_RETRY_SLEEP_SECONDS}"
        done
        if [ "${url_map_created}" != "true" ]; then
            echo "[ERROR] Timed out creating URL Map '${ALB_URL_MAP_NAME}'." >&2
            exit 1
        fi
    fi

    if ! gcloud compute target-http-proxies describe "${ALB_PROXY_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        gcloud compute target-http-proxies create "${ALB_PROXY_NAME}" \
            --url-map="${ALB_URL_MAP_NAME}" \
            --region="${REGION}" \
            --project="${PROJECT_ID}"
    fi

    if ! gcloud compute forwarding-rules describe "${ALB_FWD_RULE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
        gcloud compute forwarding-rules create "${ALB_FWD_RULE_NAME}" \
            --load-balancing-scheme=EXTERNAL_MANAGED \
            --network="${VPC_NETWORK}" \
            --target-http-proxy="${ALB_PROXY_NAME}" \
            --target-http-proxy-region="${REGION}" \
            --ports=80 \
            --region="${REGION}" \
            --project="${PROJECT_ID}"
    fi
) &
pids+=($!)

for pid in "${pids[@]}"; do
    wait "${pid}"
done

# 5. Register STAGING application in App Hub (testable out-of-the-box)
echo "[INFO] Ensuring App Hub application '${APP_NAME}' (STAGING/MEDIUM)..."
if ! gcloud apphub applications describe "${APP_NAME}" --location="${APPHUB_LOCATION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud apphub applications create "${APP_NAME}" \
        --location="${APPHUB_LOCATION}" \
        --scope-type="${APPHUB_SCOPE_TYPE}" \
        --display-name="HA Staging Application" \
        --environment-type=STAGING \
        --criticality-type=MEDIUM \
        --project="${PROJECT_ID}"
fi

lookup_and_register() {
    local kind="$1"
    local member_id="$2"
    local uri="$3"
    local field="discoveredWorkload"
    local collection="workloads"
    local flag="--discovered-workload"
    local discovered_segment="discoveredWorkloads"
    if [ "${kind}" = "service" ]; then
        field="discoveredService"
        collection="services"
        flag="--discovered-service"
        discovered_segment="discoveredServices"
    fi

    local discovered
    discovered="$(gcloud apphub "discovered-${kind}s" lookup \
        --location="${REGION}" \
        --uri="${uri}" \
        --project="${PROJECT_ID}" \
        --format="value(${field}.name)" 2>/dev/null || true)"

    if [ -n "${discovered}" ]; then
        local short_name
        short_name="$(basename "${discovered}")"
        if ! gcloud apphub applications "${collection}" describe "${member_id}" \
            --application="${APP_NAME}" --location="${APPHUB_LOCATION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
            gcloud apphub applications "${collection}" create "${member_id}" \
                --application="${APP_NAME}" \
                --location="${APPHUB_LOCATION}" \
                "${flag}=projects/${PROJECT_ID}/locations/${REGION}/${discovered_segment}/${short_name}" \
                --display-name="${member_id}" \
                --project="${PROJECT_ID}"
            echo "[INFO] Registered ${kind} '${member_id}'."
        fi
    else
        echo "[WARN] App Hub has not discovered '${member_id}' yet. Re-run in ~5 minutes."
    fi
}

lookup_and_register "service" "ha-db-service" \
    "//sqladmin.googleapis.com/projects/${PROJECT_NUM}/instances/${SQL_INSTANCE_NAME}"
lookup_and_register "workload" "ha-mig-workload" \
    "//compute.googleapis.com/projects/${PROJECT_NUM}/regions/${REGION}/instanceGroups/${MIG_NAME}"
lookup_and_register "service" "ha-regional-alb-service" \
    "//compute.googleapis.com/projects/${PROJECT_NUM}/regions/${REGION}/forwardingRules/${ALB_FWD_RULE_NAME}"

echo "[INFO] HA demo provisioning finished. Run '$0 --teardown' when done to avoid charges."
