"""Where corporate action information comes from.

Real desks take the same event from several places and cross-check them:
  * the exchange (NSE/BSE corporate-action files, filings)        tier 1
  * the custodian / depository via SWIFT ISO 15022 MT564          tier 1
  * data vendors (Bloomberg, Refinitiv, ICE, ...)                  tier 2
Every adapter turns its own format into the same `Notice`.
Adapters are stateless and re-readable; the store de-duplicates by content hash,
so polling the same file twice is harmless.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Callable

from ..models import Notice

SymbolResolver = Callable[[str], "str | None"]


@dataclass
class FetchResult:
    notices: list[Notice] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)       # recognised as not a corporate action
    errors: list[str] = field(default_factory=list)        # source unreachable / bad payload this poll


class Source:
    name: str = "SOURCE"
    tier: int = 2

    def fetch(self, as_of: date, resolve: SymbolResolver) -> FetchResult:
        raise NotImplementedError
