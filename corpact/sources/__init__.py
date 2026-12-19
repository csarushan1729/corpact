from pathlib import Path

from .base import FetchResult, Source
from .mt564 import Mt564Source
from .nse_csv import NseCsvSource
from .vendor_json import VendorJsonSource


def default_sources(feed_dir: str | Path) -> list[Source]:
    d = Path(feed_dir)
    return [
        NseCsvSource(d / "nse"),
        Mt564Source(d / "mt564"),
        VendorJsonSource(d / "vendors" / "vendor_a.jsonl", "VENDOR_A"),
        VendorJsonSource(d / "vendors" / "vendor_b.jsonl", "VENDOR_B"),
    ]


__all__ = ["Source", "FetchResult", "NseCsvSource", "Mt564Source", "VendorJsonSource", "default_sources"]
