"""Chatbot request / response schemas.

A chat exchange has three artefacts on the wire:

* `ChatQuery`    — what the user types. The session_id lets the front
                   end stitch the conversation together; we don't store
                   it server-side beyond the result cache.
* `ChatResponse` — what we send back. Always includes a plain-English
                   summary; usually includes a table (columns + rows)
                   that the chat panel renders inline; always includes
                   download URLs so the user can grab Excel / PDF.
* `ChatColumn`   — column metadata so the renderer can right-align
                   numbers, format dates, etc.
"""
from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field


# Intent kinds the rule-based parser can produce. The frontend treats
# them mostly the same (render summary + table), but keeping them on the
# wire makes future analytics / UI tweaks cheaper.
ChatIntent = Literal[
    "search_invoices",   # rows of invoices
    "search_assets",     # rows of asset units
    "search_line_items", # rows of invoice line items
    "summarize",         # scalar / aggregate result
    "help",              # static help text, no table
    "unknown",           # parser fell through, returning best-effort search
]


class ChatColumn(BaseModel):
    key: str
    label: str
    type: Literal["text", "number", "money", "date", "status"] = "text"
    align: Literal["left", "right", "center"] = "left"


class ChatQuery(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=2000)
    session_id: Optional[str] = None


class ChatResponse(BaseModel):
    result_id: str
    intent: ChatIntent
    summary: str
    """One-line plain-English summary of what we found, e.g.
    'Found 3 invoices from Pace Tel Systems totaling ₹26.5 L'."""

    understood: Dict[str, Any] = Field(default_factory=dict)
    """The structured query the parser produced. Useful for the user to
    spot misunderstandings — the panel renders it as a chip strip."""

    columns: List[ChatColumn] = Field(default_factory=list)
    rows: List[List[Any]] = Field(default_factory=list)
    total_count: int = 0

    download_urls: Dict[str, str] = Field(default_factory=dict)
    """e.g. {'pdf': '/api/v1/chat/download/<id>.pdf',
              'xlsx': '/api/v1/chat/download/<id>.xlsx'}"""

    suggestions: List[str] = Field(default_factory=list)
    """Follow-up prompts the user can click to refine. The frontend
    renders these as chips below the response."""
