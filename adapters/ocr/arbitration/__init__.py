"""OCR arbitration layer: unified ReadingArbiter, retry triggers, and bounded cell retry."""

from adapters.ocr.arbitration.config import ArbitrationPolicy, RetryPolicy
from adapters.ocr.arbitration.reading_arbiter import ReadingArbiter, should_prefer_retry

__all__ = ["ArbitrationPolicy", "ReadingArbiter", "RetryPolicy", "should_prefer_retry"]
