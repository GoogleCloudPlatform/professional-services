# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

locals {
  workload_log_resource_filter = (
    var.deployment_mode == "job"
    ? join("\n", [
      "resource.type=\"cloud_run_job\"",
      "resource.labels.job_name=\"${var.name}\"",
      "resource.labels.location=\"${var.region}\"",
    ])
    : join("\n", [
      "resource.type=\"cloud_run_revision\"",
      "resource.labels.service_name=\"${var.name}\"",
      "resource.labels.location=\"${var.region}\"",
    ])
  )

  scheduler_log_resource_filter = join("\n", [
    "resource.type=\"cloud_scheduler_job\"",
    "resource.labels.job_id=\"${var.name}-schedule\"",
    "resource.labels.location=\"${var.region}\"",
  ])

  alert_notification_channels = concat(
    var.alert_notification_channels,
    [for ch in google_monitoring_notification_channel.email : ch.name],
  )

  log_alert_policies = {
    sync_execution_failure = {
      display_name           = "${var.name}: Sync Execution Failure"
      severity               = "CRITICAL"
      condition_display_name = "Fatal sync error or workload runtime crash"
      filter                 = <<-EOT
        ${local.workload_log_resource_filter}
        (
          jsonPayload.event="config_error"
          OR jsonPayload.event="config_override_error"
          OR jsonPayload.event="invalid_request_json"
          OR jsonPayload.event="fatal_api_error"
          OR jsonPayload.event="unhandled_error"
          OR (severity>=ERROR AND NOT jsonPayload.event:*)
        )
      EOT
      label_extractors = {
        event = "EXTRACT(jsonPayload.event)"
      }
      doc_subject = "[CRITICAL] ${var.name}: sync execution failed"
      doc_content = <<-EOT
        Compute Engine reservation synchronization failed to complete in **${var.name}** (`${var.deployment_mode}` in `${var.region}`).

        - **Event:** `$${log.extracted_label.event}` *(empty for container/platform crashes or non-zero job exit)*

        ### Troubleshooting
        1. Inspect Logs Explorer for the failing execution to review the full error payload or stack trace.
        2. Verify Cloud Asset Inventory permissions (`roles/cloudasset.viewer` on `${var.cai_parent}`) and `roles/serviceusage.serviceUsageConsumer` on the central project.
        3. Verify `RESERVATION_MANAGER_CONFIG` JSON syntax and Compute Engine IAM permissions.
      EOT
    }

    scheduler_failure = {
      display_name           = "${var.name}: Cloud Scheduler Trigger Failure"
      severity               = "CRITICAL"
      condition_display_name = "Cloud Scheduler failed to invoke reservation manager"
      filter                 = <<-EOT
        ${local.scheduler_log_resource_filter}
        severity>=ERROR
      EOT
      label_extractors = {
        status = "EXTRACT(jsonPayload.status)"
      }
      doc_subject = "[CRITICAL] ${var.name}: Cloud Scheduler trigger failed ($${log.extracted_label.status})"
      doc_content = <<-EOT
        Cloud Scheduler job **${var.name}-schedule** in `${var.region}` failed to trigger the reservation manager workload.

        - **Status:** `$${log.extracted_label.status}`

        ### Troubleshooting
        1. Check `roles/run.invoker` on the scheduler service account (`${var.scheduler_sa_name}`).
        2. Verify the target Cloud Run `${var.deployment_mode}` (`${var.name}`) exists and is healthy.
        3. Inspect Cloud Scheduler attempt logs in Logs Explorer for HTTP status and debug details.
      EOT
    }

    reservation_api_error = {
      display_name           = "${var.name}: Compute Engine Reservation API Error"
      severity               = "ERROR"
      condition_display_name = "Reservation create, resize, share, or delete API error"
      filter                 = <<-EOT
        ${local.workload_log_resource_filter}
        severity>=ERROR
        jsonPayload.event="reservation_api_error"
      EOT
      label_extractors = {
        error_category = "EXTRACT(jsonPayload.error_category)"
        action_type    = "EXTRACT(jsonPayload.action_type)"
        zone           = "EXTRACT(jsonPayload.zone)"
        machine_type   = "EXTRACT(jsonPayload.machine_type)"
      }
      doc_subject = "[ERROR] ${var.name}: reservation $${log.extracted_label.action_type} failed ($${log.extracted_label.error_category}) in $${log.extracted_label.zone}"
      doc_content = <<-EOT
        A Compute Engine reservation API operation failed during reconciliation, leaving reservations out of sync with running VMs.

        - **Error Category:** `$${log.extracted_label.error_category}`
        - **Action:** `$${log.extracted_label.action_type}`
        - **Zone:** `$${log.extracted_label.zone}`
        - **Machine Type:** `$${log.extracted_label.machine_type}`

        ### Common Remediation by Category
        - `stockout`: Insufficient zonal capacity in Compute Engine for the requested machine shape.
        - `quota_exceeded`: Increase Compute Engine CPU/GPU/Local SSD quota in the central project.
        - `permission_or_policy_denied`: Check custom role permissions and `constraints/compute.sharedReservationsOwnerProjects` org policy.
        - `reservation_limit_exceeded`: Review GCP per-zone / per-shared-SKU reservation caps.
        - `operation_timeout` / `transient_api_error`: Confirm whether the next scheduled sync recovers.
      EOT
    }

    reservation_limit_exceeded = {
      display_name           = "${var.name}: Reservation Limit Exceeded"
      severity               = "ERROR"
      condition_display_name = "GCP 100-reservation limit skipped creating reservation"
      filter                 = <<-EOT
        ${local.workload_log_resource_filter}
        severity>=ERROR
        jsonPayload.event="reservation_limit_exceeded"
      EOT
      label_extractors = {
        limit_type   = "EXTRACT(jsonPayload.limit_type)"
        zone         = "EXTRACT(jsonPayload.zone)"
        machine_type = "EXTRACT(jsonPayload.machine_type)"
      }
      doc_subject = "[ERROR] ${var.name}: reservation limit exceeded ($${log.extracted_label.limit_type}) in $${log.extracted_label.zone}"
      doc_content = <<-EOT
        One or more planned reservations were skipped because GCP reservation limits were exceeded, leaving running VMs unreserved.

        - **Limit Type:** `$${log.extracted_label.limit_type}`
        - **Zone:** `$${log.extracted_label.zone}`
        - **Machine Type:** `$${log.extracted_label.machine_type}`

        ### Remediation
        Review Logs Explorer for `uncovered_vm_count` and audit unmanaged/stale reservations or machine-type fragmentation in `$${log.extracted_label.zone}` (GCP enforces a cap of 100 reservations per zone and 100 shared reservations per unique VM specification).
      EOT
    }

    scale_down_guard_triggered = {
      display_name           = "${var.name}: Scale-Down Safety Guard Triggered"
      severity               = "WARNING"
      condition_display_name = "Large reservation reduction blocked by scale-down safety guard"
      filter                 = <<-EOT
        ${local.workload_log_resource_filter}
        severity>=WARNING
        jsonPayload.event="scale_down_blocked_by_guard"
      EOT
      label_extractors = {
        zone         = "EXTRACT(jsonPayload.zone)"
        machine_type = "EXTRACT(jsonPayload.machine_type)"
      }
      doc_subject = "[WARNING] ${var.name}: scale-down guard blocked reduction in $${log.extracted_label.zone}"
      doc_content = <<-EOT
        The scale-down safety guardrail blocked a large reservation resize-down or deletion to protect against accidental capacity loss.

        - **Zone:** `$${log.extracted_label.zone}`
        - **Machine Type:** `$${log.extracted_label.machine_type}`

        ### Action Required
        1. Check Logs Explorer for `reservation_name`, `current_count`, `target_count`, and `drop_percent`.
        2. If the drop in running VMs was **unexpected** (e.g., outage or CAI visibility issue), investigate before scaling down.
        3. If the VM decommissioning was **intentional**, run a one-off sync with `force_scale_down = true` (or temporarily raise `max_scale_down_percent`) so unused reservations are released.
      EOT
    }
  }
}

# Optional email notification channels created directly from var.alert_email_addresses.
resource "google_monitoring_notification_channel" "email" {
  for_each     = var.enable_monitoring_alerts ? toset(var.alert_email_addresses) : toset([])
  project      = module.project.project_id
  display_name = "${var.name} Alerts (${each.value})"
  type         = "email"
  user_labels  = var.labels

  labels = {
    email_address = each.value
  }
}

# Log-based Cloud Monitoring alert policies for operational failures and guardrails.
resource "google_monitoring_alert_policy" "log_alerts" {
  for_each              = var.enable_monitoring_alerts ? local.log_alert_policies : {}
  project               = module.project.project_id
  display_name          = each.value.display_name
  combiner              = "OR"
  enabled               = true
  severity              = each.value.severity
  notification_channels = local.alert_notification_channels
  user_labels           = var.labels

  conditions {
    display_name = each.value.condition_display_name

    condition_matched_log {
      filter           = trimspace(each.value.filter)
      label_extractors = length(each.value.label_extractors) > 0 ? each.value.label_extractors : null
    }
  }

  alert_strategy {
    auto_close = var.alert_auto_close

    notification_rate_limit {
      period = var.alert_notification_rate_limit
    }
  }

  documentation {
    mime_type = "text/markdown"
    subject   = each.value.doc_subject
    content   = trimspace(each.value.doc_content)
  }
}
