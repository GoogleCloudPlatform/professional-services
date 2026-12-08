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

output "central_project_id" {
  description = "Central project ID hosting reservations and workload."
  value       = module.project.project_id
}

output "custom_role_id" {
  description = "Least-privilege custom IAM role ID for Compute Engine reservation management."
  value       = module.project.custom_role_id["computeReservationManager"]
}

output "runtime_service_account_email" {
  description = "Email of the runtime service account."
  value       = module.reservation_manager_sa.email
}

output "scheduler_service_account_email" {
  description = "Email of the Cloud Scheduler invoker service account."
  value       = module.scheduler_sa.email
}

output "workload_uri" {
  description = "HTTP endpoint URI (populated when deployment_mode is 'function' or 'service')."
  value = (
    var.deployment_mode == "function"
    ? module.cloud_function[0].uri
    : var.deployment_mode == "service"
    ? module.cloud_run_service[0].service_uri
    : null
  )
}

output "cloud_run_job_id" {
  description = "Fully qualified Cloud Run v2 Job ID (populated when deployment_mode is 'job')."
  value       = var.deployment_mode == "job" ? module.cloud_run_job[0].id : null
}

output "scheduler_job_name" {
  description = "Name of the Cloud Scheduler job."
  value = (
    var.deployment_mode == "job"
    ? google_cloud_scheduler_job.job_trigger[0].name
    : google_cloud_scheduler_job.http_trigger[0].name
  )
}

output "monitoring_alert_policy_ids" {
  description = "Map of Cloud Monitoring log-based alert policy IDs keyed by alert type."
  value       = { for k, v in google_monitoring_alert_policy.log_alerts : k => v.id }
}

output "monitoring_notification_channel_ids" {
  description = "Map of email Cloud Monitoring notification channel IDs created by Terraform."
  value       = { for k, v in google_monitoring_notification_channel.email : k => v.id }
}
