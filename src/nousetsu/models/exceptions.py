"""Custom exception classes for novel translation workflow."""


class BatchStoppedException(Exception):
    """Raised when batch translation is stopped or cancelled by user."""
    pass


class ChapterOrderAnomalyError(RuntimeError):
    """Raised when pre-flight chapter inspection detects likely reversed chapter ordering."""

    def __init__(self, message: str, reasons: list[str] | None = None):
        super().__init__(message)
        self.reasons = reasons or []
