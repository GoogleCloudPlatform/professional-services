#!/bin/sh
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

set -eu

# Auto-detect Cloud Run execution mode:
# - Cloud Run Jobs always set CLOUD_RUN_JOB (and do not set K_SERVICE or PORT).
# - Cloud Run Services and Functions set K_SERVICE and PORT.
# - Locally, setting PORT starts the HTTP server; leaving it unset runs CLI/Job mode.
if [ -n "${CLOUD_RUN_JOB:-}" ]; then
  exec python main.py "$@"
elif [ -n "${K_SERVICE:-}" ] || [ -n "${PORT:-}" ]; then
  exec functions-framework \
    --source=main.py \
    --target=sync_reservations \
    --host=0.0.0.0 \
    --port="${PORT:-8080}" \
    "$@"
else
  exec python main.py "$@"
fi
