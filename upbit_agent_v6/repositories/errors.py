from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class UpbitApiError(Exception):
    status_code: int
    message: str
    error_name: Optional[str] = None
    remaining_req: Optional[str] = None

    def __str__(self) -> str:
        detail = f"{self.status_code} {self.message}"
        if self.error_name:
            detail += f" ({self.error_name})"
        if self.remaining_req:
            detail += f" [remaining-req: {self.remaining_req}]"
        return detail

