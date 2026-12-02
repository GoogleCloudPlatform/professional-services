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
"""Unit tests for domain models, canonical SKU fingerprints, and RFC1035 naming."""

from __future__ import annotations

import re

from reservation_manager.models import (
    MAX_RESERVATION_NAME_LENGTH,
    AcceleratorSpec,
    LocalSsdSpec,
    ReservationSpec,
)

_RFC1035_RE = re.compile(r"^[a-z]([-a-z0-9]*[a-z0-9])?$")


def test_spec_canonical_ordering_produces_identical_fingerprint() -> None:
    spec_a = ReservationSpec(
        zone="us-central1-a",
        machine_type="n1-standard-8",
        min_cpu_platform="Intel Cascade Lake",
        guest_accelerators=(
            AcceleratorSpec("nvidia-tesla-v100", 2),
            AcceleratorSpec("nvidia-tesla-t4", 1),
        ),
        local_ssds=(
            LocalSsdSpec("SCSI", 375),
            LocalSsdSpec("NVME", 375),
        ),
    )
    spec_b = ReservationSpec(
        zone="us-central1-a",
        machine_type="n1-standard-8",
        min_cpu_platform="Intel Cascade Lake",
        guest_accelerators=(
            AcceleratorSpec("nvidia-tesla-t4", 1),
            AcceleratorSpec("nvidia-tesla-v100", 2),
        ),
        local_ssds=(
            LocalSsdSpec("NVME", 375),
            LocalSsdSpec("SCSI", 375),
        ),
    )

    assert spec_a == spec_b
    assert spec_a.fingerprint() == spec_b.fingerprint()
    assert spec_a.reservation_name("auto-res-") == spec_b.reservation_name(
        "auto-res-")


def test_reservation_name_rfc1035_and_length_bounds() -> None:
    long_mt = "custom-very-long-machine-type-name-with-many-segments-96-655360-ext"
    spec = ReservationSpec(zone="us-central1-a", machine_type=long_mt)

    for prefix in ("auto-res-", "autores", "a-very-long-prefix20"):
        for shard in (0, 1, 99):
            name = spec.reservation_name(prefix, shard_index=shard)
            assert len(name) <= MAX_RESERVATION_NAME_LENGTH
            assert _RFC1035_RE.match(name), f"Invalid RFC1035 name: {name}"
            assert name.startswith(prefix.rstrip("-"))
            if shard > 0:
                assert name.endswith(f"-s{shard}")


def test_different_min_cpu_platform_produces_different_name() -> None:
    s1 = ReservationSpec(zone="us-central1-a",
                         machine_type="n2-standard-4",
                         min_cpu_platform="")
    s2 = ReservationSpec(
        zone="us-central1-a",
        machine_type="n2-standard-4",
        min_cpu_platform="Intel Ice Lake",
    )
    assert s1.fingerprint() != s2.fingerprint()
    assert s1.reservation_name("auto-res-") != s2.reservation_name("auto-res-")
