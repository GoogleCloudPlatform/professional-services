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

# Scheduled trigger for HTTP workloads (Cloud Run Function or Cloud Run Service).
resource "google_cloud_scheduler_job" "http_trigger" {
  count            = contains(["function", "service"], var.deployment_mode) ? 1 : 0
  project          = module.project.project_id
  region           = var.region
  name             = "${var.name}-schedule"
  description      = "Triggers Compute Engine reservation synchronization over HTTP."
  schedule         = var.schedule
  time_zone        = var.time_zone
  attempt_deadline = "540s"

  http_target {
    http_method = "POST"
    uri = (
      var.deployment_mode == "function"
      ? module.cloud_function[0].uri
      : module.cloud_run_service[0].service_uri
    )
    body = base64encode("{}")
    headers = {
      "Content-Type" = "application/json"
    }

    oidc_token {
      service_account_email = module.scheduler_sa.email
      audience = (
        var.deployment_mode == "function"
        ? module.cloud_function[0].uri
        : module.cloud_run_service[0].service_uri
      )
    }
  }
}

# Scheduled trigger for Cloud Run v2 Job execution via the Cloud Run Jobs :run API.
resource "google_cloud_scheduler_job" "job_trigger" {
  count            = var.deployment_mode == "job" ? 1 : 0
  project          = module.project.project_id
  region           = var.region
  name             = "${var.name}-schedule"
  description      = "Triggers Compute Engine reservation synchronization Cloud Run Job."
  schedule         = var.schedule
  time_zone        = var.time_zone
  attempt_deadline = "320s"

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/${module.cloud_run_job[0].id}:run"
    body        = base64encode("{}")
    headers = {
      "Content-Type" = "application/json"
    }

    oauth_token {
      service_account_email = module.scheduler_sa.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }
}
