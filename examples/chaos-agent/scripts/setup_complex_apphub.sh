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
# Provisions two contrasting App Hub demo applications:
#   1. ecommerce-staging (STAGING / MEDIUM): Regional HA Cloud SQL + Multi-Zone MIG + Global ALB
#      -> Immediately testable by ChaosAgent out of the box.
#   2. payments-prod (PRODUCTION / MISSION_CRITICAL): Single-Zone Cloud SQL SPOF + Single-Zone MIG + Global ALB
#      -> Demonstrates both SPOF detection and ChaosAgent's PRODUCTION_TARGET_BLOCKED guardrail.
#
# Usage:
#   ./scripts/setup_complex_apphub.sh            # Provision demo resources
#   ./scripts/setup_complex_apphub.sh --teardown # Delete demo resources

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
ZONE_A="${ZONE_A:-${REGION}-a}"
ZONE_B="${ZONE_B:-${REGION}-b}"
ZONE_C="${ZONE_C:-${REGION}-c}"
VPC_NETWORK="${VPC_NETWORK:-default}"
ROUTER_NAME="${ROUTER_NAME:-chaos-demo-router}"
NAT_NAME="${NAT_NAME:-chaos-demo-nat}"
FW_RULE_NAME="${FW_RULE_NAME:-chaos-demo-allow-hc}"

if [ -z "${PROJECT_ID}" ]; then
    echo "[ERROR] Could not determine Google Cloud Project ID. Set GOOGLE_CLOUD_PROJECT." >&2
    exit 1
fi

teardown_all() {
    echo "========================================================================"
    echo "[INFO] Tearing down complex App Hub demo resources in ${PROJECT_ID} (${REGION})"
    echo "========================================================================"
    gcloud compute forwarding-rules delete ecommerce-http-rule payments-http-rule --global --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute target-http-proxies delete ecommerce-http-proxy payments-http-proxy --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute url-maps delete ecommerce-url-map payments-url-map --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute backend-services delete ecommerce-backend-service payments-backend-service --global --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute health-checks delete ecommerce-http-hc payments-http-hc --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute instance-groups managed delete ecommerce-web-mig --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute instance-groups managed delete payments-web-mig --zone="${ZONE_C}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute instance-templates delete ecommerce-web-template payments-web-template --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute firewall-rules delete "${FW_RULE_NAME}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute routers nats delete "${NAT_NAME}" --router="${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud compute routers delete "${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    gcloud sql instances delete ecommerce-staging-db payments-prod-db --project="${PROJECT_ID}" --quiet --async 2>/dev/null || true

    for app in ecommerce-staging payments-prod; do
        while IFS= read -r svc; do
            [ -n "${svc}" ] || continue
            gcloud apphub applications services delete "${svc}" --application="${app}" --location=global --project="${PROJECT_ID}" --quiet 2>/dev/null || true
        done < <(gcloud apphub applications services list --application="${app}" --location=global --project="${PROJECT_ID}" --format="value(name.basename())" 2>/dev/null || true)
        while IFS= read -r wl; do
            [ -n "${wl}" ] || continue
            gcloud apphub applications workloads delete "${wl}" --application="${app}" --location=global --project="${PROJECT_ID}" --quiet 2>/dev/null || true
        done < <(gcloud apphub applications workloads list --application="${app}" --location=global --project="${PROJECT_ID}" --format="value(name.basename())" 2>/dev/null || true)
        gcloud apphub applications delete "${app}" --location=global --project="${PROJECT_ID}" --quiet 2>/dev/null || true
    done
    echo "[INFO] Teardown complete."
}

if [ "${MODE}" = "teardown" ]; then
    teardown_all
    exit 0
fi

echo "========================================================================"
echo "[INFO] Deploying Contrasting App Hub Demo Topologies (${REGION})"
echo "[INFO] Project: ${PROJECT_ID} | Zones: ${ZONE_A}, ${ZONE_B}, ${ZONE_C}"
echo "========================================================================"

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
    --project="${PROJECT_ID}" || echo "[WARN] Service Usage permission restricted; continuing assuming APIs are enabled."

# Cloud Router + Cloud NAT so --no-address VMs can install apache2 cleanly
if ! gcloud compute routers describe "${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute routers create "${ROUTER_NAME}" --network="${VPC_NETWORK}" --region="${REGION}" --project="${PROJECT_ID}"
fi
if ! gcloud compute routers nats describe "${NAT_NAME}" --router="${ROUTER_NAME}" --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute routers nats create "${NAT_NAME}" \
        --router="${ROUTER_NAME}" \
        --region="${REGION}" \
        --nat-all-subnet-ip-ranges \
        --auto-allocate-nat-external-ips \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute firewall-rules describe "${FW_RULE_NAME}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute firewall-rules create "${FW_RULE_NAME}" \
        --network="${VPC_NETWORK}" \
        --allow=tcp:80 \
        --source-ranges="130.211.0.0/22,35.191.0.0/16" \
        --target-tags="chaos-demo-web" \
        --project="${PROJECT_ID}"
fi

# App Hub applications
if ! gcloud apphub applications describe ecommerce-staging --location=global --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud apphub applications create ecommerce-staging \
        --location=global \
        --scope-type=GLOBAL \
        --display-name="E-Commerce Staging" \
        --environment-type=STAGING \
        --criticality-type=MEDIUM \
        --project="${PROJECT_ID}"
fi

if ! gcloud apphub applications describe payments-prod --location=global --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud apphub applications create payments-prod \
        --location=global \
        --scope-type=GLOBAL \
        --display-name="Payments Production (Protected)" \
        --environment-type=PRODUCTION \
        --criticality-type=MISSION_CRITICAL \
        --project="${PROJECT_ID}"
fi

# Cloud SQL instances (async)
if ! gcloud sql instances describe ecommerce-staging-db --project="${PROJECT_ID}" >/dev/null 2>&1; then
    echo "[INFO] Creating HA Regional Cloud SQL 'ecommerce-staging-db' in ${REGION}..."
    gcloud sql instances create ecommerce-staging-db \
        --database-version=POSTGRES_15 \
        --tier=db-f1-micro \
        --region="${REGION}" \
        --availability-type=REGIONAL \
        --project="${PROJECT_ID}" \
        --async
fi

if ! gcloud sql instances describe payments-prod-db --project="${PROJECT_ID}" >/dev/null 2>&1; then
    echo "[INFO] Creating Single-Zone SPOF Cloud SQL 'payments-prod-db' in ${ZONE_C}..."
    gcloud sql instances create payments-prod-db \
        --database-version=MYSQL_8_0 \
        --tier=db-f1-micro \
        --zone="${ZONE_C}" \
        --project="${PROJECT_ID}" \
        --async
fi

# App 1: ecommerce-staging (Multi-zone MIG + Global ALB)
if ! gcloud compute instance-templates describe ecommerce-web-template --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute instance-templates create ecommerce-web-template \
        --machine-type=e2-micro \
        --network="${VPC_NETWORK}" \
        --no-address \
        --shielded-secure-boot \
        --tags="chaos-demo-web" \
        --labels=app=ecommerce-staging,tier=web \
        --metadata=startup-script="#!/bin/bash
          apt-get update && apt-get install -y apache2
          echo 'E-Commerce Staging Node: ' \$(hostname) > /var/www/html/index.html" \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute instance-groups managed describe ecommerce-web-mig --region="${REGION}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute instance-groups managed create ecommerce-web-mig \
        --template=ecommerce-web-template \
        --region="${REGION}" \
        --zones="${ZONE_A},${ZONE_B}" \
        --size=2 \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute health-checks describe ecommerce-http-hc --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute health-checks create http ecommerce-http-hc --port=80 --project="${PROJECT_ID}"
fi
if ! gcloud compute backend-services describe ecommerce-backend-service --global --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute backend-services create ecommerce-backend-service \
        --protocol=HTTP \
        --health-checks=ecommerce-http-hc \
        --global \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute backend-services describe ecommerce-backend-service --global --project="${PROJECT_ID}" --format="value(backends[].group)" | grep -q "ecommerce-web-mig"; then
    gcloud compute backend-services add-backend ecommerce-backend-service \
        --instance-group=ecommerce-web-mig \
        --instance-group-region="${REGION}" \
        --global \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute url-maps describe ecommerce-url-map --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute url-maps create ecommerce-url-map --default-service=ecommerce-backend-service --project="${PROJECT_ID}"
fi
if ! gcloud compute target-http-proxies describe ecommerce-http-proxy --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute target-http-proxies create ecommerce-http-proxy --url-map=ecommerce-url-map --project="${PROJECT_ID}"
fi
if ! gcloud compute forwarding-rules describe ecommerce-http-rule --global --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute forwarding-rules create ecommerce-http-rule --global --target-http-proxy=ecommerce-http-proxy --ports=80 --project="${PROJECT_ID}"
fi

# App 2: payments-prod (Single-zone MIG SPOF + Global ALB, PRODUCTION/MISSION_CRITICAL)
if ! gcloud compute instance-templates describe payments-web-template --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute instance-templates create payments-web-template \
        --machine-type=e2-micro \
        --network="${VPC_NETWORK}" \
        --no-address \
        --shielded-secure-boot \
        --tags="chaos-demo-web" \
        --labels=app=payments-prod,tier=web \
        --metadata=startup-script="#!/bin/bash
          apt-get update && apt-get install -y apache2
          echo 'Payments Protected Node: ' \$(hostname) > /var/www/html/index.html" \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute instance-groups managed describe payments-web-mig --zone="${ZONE_C}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute instance-groups managed create payments-web-mig \
        --template=payments-web-template \
        --zone="${ZONE_C}" \
        --size=1 \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute health-checks describe payments-http-hc --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute health-checks create http payments-http-hc --port=80 --project="${PROJECT_ID}"
fi
if ! gcloud compute backend-services describe payments-backend-service --global --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute backend-services create payments-backend-service \
        --protocol=HTTP \
        --health-checks=payments-http-hc \
        --global \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute backend-services describe payments-backend-service --global --project="${PROJECT_ID}" --format="value(backends[].group)" | grep -q "payments-web-mig"; then
    gcloud compute backend-services add-backend payments-backend-service \
        --instance-group=payments-web-mig \
        --instance-group-zone="${ZONE_C}" \
        --global \
        --project="${PROJECT_ID}"
fi
if ! gcloud compute url-maps describe payments-url-map --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute url-maps create payments-url-map --default-service=payments-backend-service --project="${PROJECT_ID}"
fi
if ! gcloud compute target-http-proxies describe payments-http-proxy --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute target-http-proxies create payments-http-proxy --url-map=payments-url-map --project="${PROJECT_ID}"
fi
if ! gcloud compute forwarding-rules describe payments-http-rule --global --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud compute forwarding-rules create payments-http-rule --global --target-http-proxy=payments-http-proxy --ports=80 --project="${PROJECT_ID}"
fi

echo "========================================================================"
echo "[INFO] Demo topologies provisioned:"
echo "  1. ecommerce-staging (STAGING/MEDIUM): HA Regional Cloud SQL + Multi-Zone MIG + Global ALB"
echo "  2. payments-prod (PRODUCTION/MISSION_CRITICAL): Zonal SPOF Cloud SQL + Single-Zone MIG + Global ALB"
echo "[INFO] Next: wait for Cloud SQL creation, then run ./scripts/register_apphub_resources.sh"
echo "[INFO] Teardown: $0 --teardown"
echo "========================================================================"
