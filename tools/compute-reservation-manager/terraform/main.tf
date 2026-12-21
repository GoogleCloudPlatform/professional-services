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
  cai_parent_type = split("/", var.cai_parent)[0]
  cai_parent_id   = split("/", var.cai_parent)[1]

  function_bucket_name = coalesce(
    var.function_source_bucket_name,
    "${var.central_project_id}-${var.name}-src",
  )

  # Serialized into a single JSON environment variable (RESERVATION_MANAGER_CONFIG).
  app_config = merge(
    {
      cai_parent                = var.cai_parent
      central_project_id        = module.project.project_id
      reservation_prefix        = var.reservation_manager_config.reservation_prefix
      dry_run                   = var.reservation_manager_config.dry_run
      reconcile_mode            = var.reservation_manager_config.reconcile_mode
      max_scale_down_percent    = var.reservation_manager_config.max_scale_down_percent
      scale_down_guard_min_drop = var.reservation_manager_config.scale_down_guard_min_drop
      force_scale_down          = var.reservation_manager_config.force_scale_down
      max_reservations_per_zone = var.reservation_manager_config.max_reservations_per_zone
      operation_timeout_seconds = var.reservation_manager_config.operation_timeout_seconds
      project_include           = var.reservation_manager_config.project_include
      project_exclude           = var.reservation_manager_config.project_exclude
      included_zones            = var.reservation_manager_config.included_zones
      excluded_zones            = var.reservation_manager_config.excluded_zones
      excluded_machine_types    = var.reservation_manager_config.excluded_machine_types
      extra_capacity            = var.reservation_manager_config.extra_capacity
      log_level                 = var.reservation_manager_config.log_level
    },
    var.reservation_manager_config.gke != null ? {
      gke = var.reservation_manager_config.gke
    } : {},
  )

  app_env_vars = {
    RESERVATION_MANAGER_CONFIG = jsonencode(local.app_config)
  }
}
