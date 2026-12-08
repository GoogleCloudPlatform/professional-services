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

# Central project configuration via Cloud Foundation Fabric project module.
# Note: No organization policy resources are defined here. Ensure the central project
# is allowlisted in `constraints/compute.sharedReservationsOwnerProjects` separately.
module "project" {
  source          = "github.com/GoogleCloudPlatform/cloud-foundation-fabric//modules/project?ref=v60.0.0"
  name            = var.central_project_id
  billing_account = var.project_create ? var.billing_account : null
  parent          = var.project_create ? var.project_parent : null
  project_reuse   = var.project_create ? null : {}
  labels          = var.labels

  services = [
    "artifactregistry.googleapis.com",
    "cloudasset.googleapis.com",
    "cloudbuild.googleapis.com",
    "cloudfunctions.googleapis.com",
    "cloudscheduler.googleapis.com",
    "compute.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "run.googleapis.com",
  ]

  custom_roles = {
    computeReservationManager = {
      title       = "Compute Engine Reservation Manager"
      description = "Least-privilege role to list, create, resize, share, and delete Compute Engine reservations."
      permissions = [
        "compute.projects.get",
        "compute.reservations.create",
        "compute.reservations.delete",
        "compute.reservations.get",
        "compute.reservations.list",
        "compute.reservations.resize",
        "compute.reservations.update",
        "compute.zoneOperations.get",
      ]
    }
  }
}
