import logging
import re

_REDACTION_PATTERNS = (
    (re.compile(r"(https://api\.telegram\.org/bot)\d+:[A-Za-z0-9_-]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+"), r"\1[REDACTED]"),
    (re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]+"), "[REDACTED]"),
    (re.compile(r"(?i)(token|key|password|passwd|secret)\s*[:=]\s*['\"]?[A-Za-z0-9_.-]+['\"]?"), r"\1=[REDACTED]"),
)


def redact_sensitive_text(value: object) -> str:
    """Redact known secret/token patterns before writing text to logs."""
    message = str(value)
    for pattern, replacement in _REDACTION_PATTERNS:
        message = pattern.sub(replacement, message)
    return message


class CredentialRedactionFilter(logging.Filter):
    def filter(self, record):
        record.msg = redact_sensitive_text(record.getMessage())
        record.args = ()
        return True

def setup_global_logger():
    root_logger = logging.getLogger()
    filter_instance = CredentialRedactionFilter()
    for handler in root_logger.handlers:
        handler.addFilter(filter_instance)
    
    # Ensure all root logger output goes through redaction
    if not any(isinstance(f, CredentialRedactionFilter) for f in root_logger.filters):
        root_logger.addFilter(filter_instance)
