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

variable "central_project_id" {
  description = "GCP project ID where Compute Engine reservations and the sync workload live."
  type        = string
}

variable "project_create" {
  description = "If true, create the central project via Fabric project module; if false, reuse existing project."
  type        = bool
  default     = false
}

variable "billing_account" {
  description = "Billing account ID (required only when project_create = true)."
  type        = string
  default     = null
}

variable "project_parent" {
  description = "Folder or organization parent in 'folders/ID' or 'organizations/ID' format (used only when project_create = true)."
  type        = string
  default     = null
}

variable "cai_parent" {
  description = "Cloud Asset Inventory parent scope ('organizations/<ID>', 'folders/<ID>', or 'projects/<ID>')."
  type        = string

  validation {
    condition     = can(regex("^(organizations|folders|projects)/[^/\\s]+$", var.cai_parent))
    error_message = "cai_parent must match 'organizations/<ID>', 'folders/<ID>', or 'projects/<ID>'."
  }
}

variable "region" {
  description = "GCP region for deploying the Cloud Run Function / Service / Job and Cloud Scheduler."
  type        = string
  default     = "europe-west1"
}

variable "name" {
  description = "Base name for the workload and scheduler resources."
  type        = string
  default     = "compute-reservation-manager"
}

variable "runtime_sa_name" {
  description = "Account ID for the runtime service account (6-30 lowercase chars)."
  type        = string
  default     = "reservation-mgr-sa"

  validation {
    condition     = can(regex("^[a-z][-a-z0-9]{4,28}[a-z0-9]$", var.runtime_sa_name))
    error_message = "runtime_sa_name must be 6-30 characters matching ^[a-z][-a-z0-9]{4,28}[a-z0-9]$."
  }
}

variable "scheduler_sa_name" {
  description = "Account ID for the Cloud Scheduler invoker service account (6-30 lowercase chars)."
  type        = string
  default     = "reservation-mgr-sched"

  validation {
    condition     = can(regex("^[a-z][-a-z0-9]{4,28}[a-z0-9]$", var.scheduler_sa_name))
    error_message = "scheduler_sa_name must be 6-30 characters matching ^[a-z][-a-z0-9]{4,28}[a-z0-9]$."
  }
}

variable "deployment_mode" {
  description = "Workload deployment mode: 'job' (default, scheduled Cloud Run v2 Job container), 'service' (Cloud Run v2 HTTP Service container), or 'function' (Cloud Run Function v2 from source)."
  type        = string
  default     = "job"

  validation {
    condition     = contains(["function", "service", "job"], var.deployment_mode)
    error_message = "deployment_mode must be one of: function, service, job."
  }
}

variable "function_source_bucket_name" {
  description = "GCS bucket name for Cloud Function source bundle (required/used when deployment_mode = 'function'; defaults to '<central_project_id>-<name>-src')."
  type        = string
  default     = null
}

variable "container_image" {
  description = "Container image URI built from ../Dockerfile (required when deployment_mode is 'service' or 'job')."
  type        = string
  default     = null

  validation {
    condition     = var.deployment_mode == "function" || (var.container_image != null && length(trimspace(var.container_image)) > 0)
    error_message = "container_image must be provided when deployment_mode is 'service' or 'job'."
  }
}

variable "schedule" {
  description = "Cron schedule for Cloud Scheduler invocation."
  type        = string
  default     = "*/30 * * * *"
}

variable "time_zone" {
  description = "IANA time zone for the Cloud Scheduler job."
  type        = string
  default     = "Etc/UTC"
}

variable "reservation_manager_config" {
  description = "Runtime configuration serialized into the single RESERVATION_MANAGER_CONFIG JSON environment variable."
  type = object({
    reservation_prefix        = optional(string, "auto-res-")
    dry_run                   = optional(bool, true)
    reconcile_mode            = optional(string, "grow_and_shrink")
    max_scale_down_percent    = optional(number, 10.0)
    scale_down_guard_min_drop = optional(number, 2)
    force_scale_down          = optional(bool, false)
    max_reservations_per_zone = optional(number, 100)
    operation_timeout_seconds = optional(number, 300)
    project_include           = optional(list(string), [".*"])
    project_exclude           = optional(list(string), [])
    included_zones            = optional(list(string), [".*"])
    excluded_zones            = optional(list(string), [])
    excluded_machine_types    = optional(list(string), [])
    extra_capacity = optional(map(object({
      percent       = optional(number, 0.0)
      minimum_extra = optional(number, 0)
      maximum_extra = optional(number)
      rounding      = optional(string, "floor")
    })), {})
    gke = optional(object({
      enabled                = optional(bool, true)
      project_include        = optional(list(string), [".*"])
      project_exclude        = optional(list(string), [])
      included_zones         = optional(list(string), [".*"])
      excluded_zones         = optional(list(string), [])
      excluded_machine_types = optional(list(string), [])
    }))
    log_level = optional(string, "INFO")
  })
  default = {}

  validation {
    condition     = contains(["grow_and_shrink", "grow_only"], var.reservation_manager_config.reconcile_mode)
    error_message = "reservation_manager_config.reconcile_mode must be one of: grow_and_shrink, grow_only."
  }

  validation {
    condition = alltrue([
      for rule in values(var.reservation_manager_config.extra_capacity) : (
        rule.percent >= 0 &&
        rule.minimum_extra >= 0 &&
        (rule.maximum_extra == null || rule.maximum_extra >= rule.minimum_extra) &&
        contains(["floor", "ceil", "round"], lower(rule.rounding))
      )
    ])
    error_message = "Each extra_capacity rule must have percent >= 0, minimum_extra >= 0, maximum_extra == null or >= minimum_extra, and rounding in: floor, ceil, round."
  }
}

variable "labels" {
  description = "Labels applied to created resources."
  type        = map(string)
  default = {
    managed-by = "terraform"
    app        = "compute-reservation-manager"
  }
}

variable "enable_monitoring_alerts" {
  description = "Create Google Cloud Monitoring log-based alert policies for sync, API, limit, guardrail, and scheduler failures."
  type        = bool
  default     = true
}

variable "alert_email_addresses" {
  description = "Email addresses for which Terraform creates Cloud Monitoring notification channels and attaches them to alert policies."
  type        = list(string)
  default     = []
}

variable "alert_notification_channels" {
  description = "Existing Cloud Monitoring notification channel resource names (projects/<project>/notificationChannels/<id>) to attach to alert policies."
  type        = list(string)
  default     = []
}

variable "alert_notification_rate_limit" {
  description = "Minimum period between repeat notifications for log-based alerts (300s to 86400s)."
  type        = string
  default     = "1800s"

  validation {
    condition = try(
      can(regex("^[0-9]+s$", var.alert_notification_rate_limit)) &&
      tonumber(trimsuffix(var.alert_notification_rate_limit, "s")) >= 300 &&
      tonumber(trimsuffix(var.alert_notification_rate_limit, "s")) <= 86400,
      false,
    )
    error_message = "alert_notification_rate_limit must be a duration in seconds between 300s and 86400s (e.g. '1800s')."
  }
}

variable "alert_auto_close" {
  description = "Duration without matching log entries before automatically closing an open alert incident (1800s to 604800s)."
  type        = string
  default     = "86400s"

  validation {
    condition = try(
      can(regex("^[0-9]+s$", var.alert_auto_close)) &&
      tonumber(trimsuffix(var.alert_auto_close, "s")) >= 1800 &&
      tonumber(trimsuffix(var.alert_auto_close, "s")) <= 604800,
      false,
    )
    error_message = "alert_auto_close must be a duration in seconds between 1800s and 604800s (e.g. '86400s')."
  }
}
