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

# Mode 1: Cloud Run Function (2nd gen) deployed directly from ../src via Fabric cloud-function-v2.
module "cloud_function" {
  count       = var.deployment_mode == "function" ? 1 : 0
  source      = "github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/cloud-function-v2?ref=v60.0.0"
  project_id  = module.project.project_id
  region      = var.region
  name        = var.name
  description = "Reconciles Compute Engine reservations from Cloud Asset Inventory usage."
  labels      = var.labels

  bucket_name = local.function_bucket_name
  bucket_config = {
    force_destroy             = true
    lifecycle_delete_age_days = 7
  }

  bundle_config = {
    path = "${path.module}/../src"
    folder_options = {
      excludes = ["__pycache__", ".pytest_cache"]
    }
  }

  function_config = {
    runtime                          = "python312"
    entry_point                      = "sync_reservations"
    cpu                              = "1"
    memory_mb                        = 512
    instance_count                   = 1
    min_instance_count               = 0
    max_instance_request_concurrency = 1
    timeout_seconds                  = 540
  }

  environment_variables = local.app_env_vars
  ingress_settings      = "ALLOW_INTERNAL_ONLY"

  service_account_config = {
    create = false
    email  = module.reservation_manager_sa.email
  }

  iam = {
    "roles/run.invoker" = [module.scheduler_sa.iam_email]
  }
}

# Mode 2: Containerized Cloud Run v2 HTTP Service via Fabric cloud-run-v2.
module "cloud_run_service" {
  count               = var.deployment_mode == "service" ? 1 : 0
  source              = "github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/cloud-run-v2?ref=v60.0.0"
  project_id          = module.project.project_id
  region              = var.region
  name                = var.name
  type                = "SERVICE"
  labels              = var.labels
  deletion_protection = false

  containers = {
    reservation-manager = {
      image = var.container_image
      env   = local.app_env_vars
      resources = {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }
    }
  }

  revision = {
    timeout = "540s"
  }

  service_config = {
    max_concurrency = 1
    ingress         = "INGRESS_TRAFFIC_INTERNAL_ONLY"
    scaling = {
      min_instance_count = 0
      max_instance_count = 1
    }
  }

  service_account_config = {
    create = false
    email  = module.reservation_manager_sa.email
  }

  iam = {
    "roles/run.invoker" = [module.scheduler_sa.iam_email]
  }
}

# Mode 3: Containerized Cloud Run v2 Job via Fabric cloud-run-v2.
module "cloud_run_job" {
  count               = var.deployment_mode == "job" ? 1 : 0
  source              = "github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/cloud-run-v2?ref=v60.0.0"
  project_id          = module.project.project_id
  region              = var.region
  name                = var.name
  type                = "JOB"
  labels              = var.labels
  deletion_protection = false

  containers = {
    reservation-manager = {
      image = var.container_image
      env   = local.app_env_vars
      resources = {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
      }
    }
  }

  job_config = {
    max_retries = 1
    task_count  = 1
    timeout     = "540s"
  }

  service_account_config = {
    create = false
    email  = module.reservation_manager_sa.email
  }

  iam = {
    "roles/run.invoker" = [module.scheduler_sa.iam_email]
  }
}
