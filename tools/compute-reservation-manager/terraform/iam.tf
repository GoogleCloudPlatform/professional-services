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

# Runtime service account for executing CAI discovery and Compute Engine reservation management.
module "reservation_manager_sa" {
  source       = "github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/iam-service-account?ref=v60.0.0"
  project_id   = module.project.project_id
  name         = var.runtime_sa_name
  display_name = "Compute Reservation Manager Runtime SA"

  iam_project_bindings = merge(
    {
      reservation_manager = {
        project_id = module.project.project_id
        role       = module.project.custom_role_id["computeReservationManager"]
      }
      log_writer = {
        project_id = module.project.project_id
        role       = "roles/logging.logWriter"
      }
      service_usage_consumer = {
        project_id = module.project.project_id
        role       = "roles/serviceusage.serviceUsageConsumer"
      }
    },
    local.cai_parent_type == "projects" ? {
      cai_viewer = {
        project_id = local.cai_parent_id
        role       = "roles/cloudasset.viewer"
      }
    } : {},
  )

  iam_folder_bindings = local.cai_parent_type == "folders" ? {
    cai_viewer = {
      folder_id = var.cai_parent
      role      = "roles/cloudasset.viewer"
    }
  } : {}

  iam_organization_bindings = local.cai_parent_type == "organizations" ? {
    cai_viewer = {
      organization_id = local.cai_parent_id
      role            = "roles/cloudasset.viewer"
    }
  } : {}
}

# Dedicated invoker service account for Cloud Scheduler triggers.
module "scheduler_sa" {
  source       = "github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/iam-service-account?ref=v60.0.0"
  project_id   = module.project.project_id
  name         = var.scheduler_sa_name
  display_name = "Compute Reservation Manager Scheduler Invoker SA"
}
