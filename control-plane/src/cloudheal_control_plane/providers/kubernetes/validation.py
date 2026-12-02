"""Kubernetes resource-name validation helpers."""

import re


DNS_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
DNS_SUBDOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")


def validate_name(value: str, field_name: str, *, namespace: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")

    value = value.strip()

    if not value:
        raise ValueError(f"{field_name} is required")

    max_length = 63 if namespace else 253
    if len(value) > max_length:
        raise ValueError(f"{field_name} is too long")

    pattern = DNS_LABEL_RE if namespace else DNS_SUBDOMAIN_RE
    if not pattern.fullmatch(value):
        raise ValueError(f"{field_name} is not a valid Kubernetes name")

    return value
