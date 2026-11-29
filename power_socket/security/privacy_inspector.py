"""Local best-effort detection of common sensitive values in provider payloads."""
from __future__ import annotations
import ipaddress
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class PrivacyFinding:
    severity: str
    category: str
    path: str
    preview: str
    start: int
    end: int
    context: str = ""


@dataclass(frozen=True)
class PrivacyInspection:
    findings: tuple[PrivacyFinding, ...]

    @property
    def blocked(self) -> bool:
        return any(item.severity in {"critical", "high", "medium"} for item in self.findings)


_PATTERNS = (
    ("critical", "credential-assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|access[_-]?token|client[_-]?secret|password|passwd|secret)\b\s*[:=]\s*['\"]?([A-Za-z0-9_./+=:-]{8,})")),
    ("critical", "bearer-token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")),
    ("critical", "common-api-token", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[A-Z0-9]{16})\b")),
    ("critical", "url-embedded-credentials", re.compile(r"(?i)https?://[^/\s:@]+:[^/\s@]+@")),
    ("high", "email-address", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("high", "phone-number", re.compile(r"(?<!\w)(?:\+?\d[\d ()-]{7,}\d)(?!\w)")),
    ("medium", "ipv4-address", re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")),
)


def _walk(value, path="$"):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield f"{path}.{key}.__field_name__", str(key)
            yield from _walk(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _walk(item, f"{path}[{index}]")


def inspect_payload(payload) -> PrivacyInspection:
    findings = []
    for path, text in _walk(payload):
        if path.endswith(".__field_name__") and re.fullmatch(r"(?i)(password|passwd|secret|api[_-]?key|access[_-]?token|authorization|token|client[_-]?secret)", text):
            findings.append(PrivacyFinding("critical", "sensitive-field-name", path.removesuffix(".__field_name__"), "[value present]", 0, len(text), "[sensitive field name]"))
            continue
        for severity, category, pattern in _PATTERNS:
            for match in pattern.finditer(text):
                raw = match.group(0)
                if category == "ipv4-address" and path.endswith(".endpoint"):
                    try:
                        address = ipaddress.ip_address(raw)
                        if address.is_private or address.is_loopback or address.is_link_local:
                            continue
                    except ValueError:
                        pass
                preview = "[REDACTED]"
                start, end = match.start(), match.end()
                context = text[max(0, start - 24):start] + "[REDACTED]" + text[end:min(len(text), end + 24)]
                for _, _, sensitive_pattern in _PATTERNS:
                    context = sensitive_pattern.sub("[REDACTED]", context)
                findings.append(PrivacyFinding(severity, category, path, preview,
                                                start, end, context))
    findings.sort(key=lambda item: ({"critical": 0, "high": 1, "medium": 2}.get(item.severity, 3),
                                    item.path, item.start))
    return PrivacyInspection(tuple(findings))


def redact_finding(text: str, finding: PrivacyFinding) -> str:
    if not isinstance(text, str) or finding.start < 0 or finding.end > len(text):
        raise ValueError("Finding does not belong to this text.")
    return text[:finding.start] + "[REDACTED]" + text[finding.end:]
