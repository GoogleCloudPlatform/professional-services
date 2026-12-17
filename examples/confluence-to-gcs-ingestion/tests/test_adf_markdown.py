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
"""Unit tests for Atlassian Document Format (ADF) to Markdown conversion."""

from __future__ import annotations

import json

from confluence_ingestion.core.adf_markdown import AdfToMarkdownConverter


def test_adf_headings_marks_lists_code_and_tables() -> None:
    adf = {
        "type":
            "doc",
        "version":
            1,
        "content": [
            {
                "type": "heading",
                "attrs": {
                    "level": 2
                },
                "content": [{
                    "type": "text",
                    "text": "Architecture Overview"
                }],
            },
            {
                "type":
                    "paragraph",
                "content": [
                    {
                        "type": "text",
                        "text": "Lakehouse ",
                        "marks": [{
                            "type": "strong"
                        }],
                    },
                    {
                        "type": "text",
                        "text": "ingestion",
                        "marks": [{
                            "type": "code"
                        }],
                    },
                    {
                        "type": "text",
                        "text": " "
                    },
                    {
                        "type":
                            "text",
                        "text":
                            "docs",
                        "marks": [{
                            "type": "link",
                            "attrs": {
                                "href": "https://example.com"
                            },
                        }],
                    },
                ],
            },
            {
                "type":
                    "bulletList",
                "content": [
                    {
                        "type":
                            "listItem",
                        "content": [{
                            "type": "paragraph",
                            "content": [{
                                "type": "text",
                                "text": "Item A"
                            }],
                        }],
                    },
                    {
                        "type":
                            "listItem",
                        "content": [{
                            "type": "paragraph",
                            "content": [{
                                "type": "text",
                                "text": "Item B"
                            }],
                        }],
                    },
                ],
            },
            {
                "type": "codeBlock",
                "attrs": {
                    "language": "sql"
                },
                "content": [{
                    "type": "text",
                    "text": "SELECT 1;"
                }],
            },
            {
                "type":
                    "table",
                "content": [
                    {
                        "type":
                            "tableRow",
                        "content": [{
                            "type": "tableHeader",
                            "content": [{
                                "type": "text",
                                "text": "Col"
                            }],
                        }],
                    },
                    {
                        "type":
                            "tableRow",
                        "content": [{
                            "type": "tableCell",
                            "content": [{
                                "type": "text",
                                "text": "Val"
                            }],
                        }],
                    },
                ],
            },
        ],
    }
    md = AdfToMarkdownConverter.convert(json.dumps(adf))
    assert "## Architecture Overview" in md
    assert "**Lakehouse **" in md
    assert "`ingestion`" in md
    assert "[docs](https://example.com)" in md
    assert "- Item A\n- Item B" in md
    assert "```sql\nSELECT 1;\n```" in md
    assert "| Col |\n| --- |\n| Val |" in md


def test_adf_invalid_json_and_deep_nesting_guard() -> None:
    assert AdfToMarkdownConverter.convert("") == ""
    assert AdfToMarkdownConverter.convert("plain text") == "plain text"

    # Build a deeply nested ADF tree (> MAX_ADF_DEPTH) and confirm no crash.
    node = {"type": "text", "text": "deep"}
    for _ in range(100):
        node = {"type": "blockquote", "content": [node]}
    doc = {"type": "doc", "content": [node]}
    rendered = AdfToMarkdownConverter.convert(json.dumps(doc))
    assert isinstance(rendered, str)
