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
"""Stateless Atlassian Document Format (ADF) AST to Markdown converter."""

from __future__ import annotations

import json
from typing import Any, Dict, List

MAX_ADF_DEPTH = 64


class AdfToMarkdownConverter:
    """Converts Atlassian Document Format (`atlas_doc_format`) to Markdown."""

    @classmethod
    def convert(cls, raw_ast_json: str) -> str:
        """Converts an ADF JSON string into formatted Markdown text."""
        if not raw_ast_json:
            return ""
        try:
            root = json.loads(raw_ast_json)
            if not isinstance(root, dict):
                return raw_ast_json
            return cls._render_node(root, depth=0).strip()
        except Exception:
            return raw_ast_json

    @classmethod
    def _render_text_node(cls, node: Dict[str, Any]) -> str:
        text = str(node.get("text", ""))
        for mark in node.get("marks", []) or []:
            mtype = str(mark.get("type", ""))
            if mtype == "strong":
                text = f"**{text}**"
            elif mtype == "em":
                text = f"*{text}*"
            elif mtype == "code":
                text = f"`{text}`"
            elif mtype == "link":
                href = str((mark.get("attrs") or {}).get("href", ""))
                text = f"[{text}]({href})" if href else text
        return text

    @classmethod
    def _render_table_row(cls, children: List[Dict[str, Any]],
                          depth: int) -> str:
        cells = [
            cls._render_node(child_node, depth + 1).replace("\n", " ").strip()
            for child_node in children
        ]
        line = "| " + " | ".join(cells) + " |"
        is_header = any(
            child_node.get("type") == "tableHeader" for child_node in children)
        if is_header:
            sep = "| " + " | ".join("---" for _ in cells) + " |"
            return f"{line}\n{sep}"
        return line

    @classmethod
    def _render_node(cls, node: Dict[str, Any], depth: int = 0) -> str:
        if depth > MAX_ADF_DEPTH or not isinstance(node, dict):
            return ""
        ntype = str(node.get("type", ""))
        children: List[Dict[str, Any]] = node.get("content", []) or []

        if ntype == "text":
            return cls._render_text_node(node)
        if ntype == "hardBreak":
            return "  \n"
        if ntype == "doc":
            rendered = [cls._render_node(c, depth + 1) for c in children]
            return "\n\n".join(part for part in rendered if part)
        if ntype == "paragraph":
            return "".join(cls._render_node(c, depth + 1) for c in children)
        if ntype == "heading":
            level = int((node.get("attrs") or {}).get("level", 1))
            prefix = "#" * max(1, min(6, level))
            text = "".join(cls._render_node(c, depth + 1) for c in children)
            return f"{prefix} {text}"
        if ntype == "bulletList":
            return "\n".join(
                f"- {cls._render_node(c, depth + 1).strip()}" for c in children)
        if ntype == "orderedList":
            return "\n".join(f"{idx}. {cls._render_node(c, depth + 1).strip()}"
                             for idx, c in enumerate(children, start=1))
        if ntype in ("listItem", "tableHeader", "tableCell"):
            return " ".join(
                cls._render_node(c, depth + 1).strip() for c in children)
        if ntype == "codeBlock":
            lang = str((node.get("attrs") or {}).get("language", ""))
            code = "".join(cls._render_node(c, depth + 1) for c in children)
            return f"```{lang}\n{code}\n```"
        if ntype == "blockquote":
            inner = "\n".join(cls._render_node(c, depth + 1) for c in children)
            return "\n".join(f"> {line}" for line in inner.splitlines())
        if ntype == "table":
            rows = [
                cls._render_node(c, depth + 1)
                for c in children
                if c.get("type") == "tableRow"
            ]
            return "\n".join(rows)
        if ntype == "tableRow":
            return cls._render_table_row(children, depth)
        if ntype in ("inlineCard", "blockCard", "embedCard"):
            url = str((node.get("attrs") or {}).get("url", "")).strip()
            return f"[{url}]({url})" if url else ""
        rendered = [cls._render_node(c, depth + 1) for c in children]
        return " ".join(part for part in rendered if part)
