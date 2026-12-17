# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Document and attachment exclusion policy filters (exact, glob, and regex)."""

from __future__ import annotations

import abc
import fnmatch
import re
from typing import List, Pattern

from confluence_ingestion.core.config import FilterTuningConfig


class ExclusionFilterPolicy(abc.ABC):
    """Abstract collaborator evaluating whether an artifact should be skipped."""

    @abc.abstractmethod
    def is_excluded(self, candidate: str) -> bool:
        """Returns True when `candidate` matches any exclusion pattern."""
        raise NotImplementedError


class GlobRegexExclusionPolicy(ExclusionFilterPolicy):
    """Evaluates comma-separated exact names, globs (`*.tmp`), and `regex:`."""

    def __init__(self, config: FilterTuningConfig) -> None:
        self._compiled: List[Pattern[str]] = []
        self._raw_tokens: List[str] = [
            raw_token.strip()
            for raw_token in (config.raw_exclude_patterns or "").split(",")
            if raw_token.strip()
        ]
        for token in self._raw_tokens:
            if token.lower().startswith("regex:"):
                self._compiled.append(re.compile(token[6:], re.IGNORECASE))
            else:
                self._compiled.append(
                    re.compile(fnmatch.translate(token), re.IGNORECASE))

    @property
    def has_rules(self) -> bool:
        """Returns True if at least one exclusion rule is configured."""
        return bool(self._raw_tokens)

    def is_excluded(self, candidate: str) -> bool:
        if not candidate or not self._compiled:
            return False
        return any(
            compiled_pattern.match(candidate) is not None
            for compiled_pattern in self._compiled)
