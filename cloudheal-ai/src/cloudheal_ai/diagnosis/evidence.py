import copy
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from cloudheal_ai.diagnosis.context import IncidentContext


DEFAULT_MAX_ITEMS = 100
DEFAULT_MAX_SERIALIZED_BYTES = 32 * 1024

_SECRET_KEY_RE = re.compile(
    r"(authorization|api[_-]?key|access[_-]?token|auth[_-]?token|"
    r"bearer|credential|password|passwd|private[_-]?key|secret|"
    r"session[_-]?cookie|cookie|token)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(bearer\s+[A-Za-z0-9._~+/=-]+|"
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|"
    r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{20,}(?![A-Za-z0-9]))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class EvidenceLimits:
    """The complete supported evidence-limit configuration."""

    max_items: int = DEFAULT_MAX_ITEMS
    max_serialized_bytes: int = DEFAULT_MAX_SERIALIZED_BYTES

    def __post_init__(self) -> None:
        for field_name in ("max_items", "max_serialized_bytes"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(
                    f"{field_name} must be a strictly positive integer"
                )
            if value <= 0:
                raise ValueError(
                    f"{field_name} must be a strictly positive integer"
                )


class EvidenceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    kind: Literal["observed", "derived"]
    key: str
    value: Any
    untrusted: bool = False


class Contradiction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str
    values: list[dict[str, Any]]


class EvidenceTruncation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    count_exceeded: bool = False
    size_exceeded: bool = False
    original_count: int = 0
    included_count: int = 0
    omitted_count: int = 0
    limit_items: int
    serialized_size: int = 0
    limit_serialized_bytes: int


class PreparedEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metadata: dict[str, Any] = Field(default_factory=dict)
    items: list[EvidenceItem] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    partial_collection: bool = False
    collection_errors: dict[str, str] = Field(default_factory=dict)
    contradictions: list[Contradiction] = Field(default_factory=list)
    truncation: EvidenceTruncation

    @property
    def evidence_items(self) -> list[EvidenceItem]:
        return self.items

    @property
    def observed_facts(self) -> list[EvidenceItem]:
        return [item for item in self.items if item.kind == "observed"]

    @property
    def derived_metadata(self) -> dict[str, Any]:
        return self.metadata


def _safe_copy(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError("Evidence values must not contain NaN or infinity")
    if value is None or isinstance(value, (bool, int, float, str)):
        return copy.deepcopy(value)
    if isinstance(value, dict):
        return {str(key): _safe_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_safe_copy(item) for item in value]
    return str(value)


def _contains_secret_value(value: str) -> bool:
    return bool(_SECRET_VALUE_RE.search(value))


def _sanitize_external(value: Any, key: str = "") -> Any:
    if _SECRET_KEY_RE.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(child_key): _sanitize_external(child_value, str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_sanitize_external(child, key) for child in value]
    if isinstance(value, str):
        return "[REDACTED]" if _contains_secret_value(value) else value
    return _safe_copy(value)


def _flatten_external(
    source: str,
    mapping: dict[str, Any],
    prefix: str = "",
) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    for key in sorted(mapping, key=str):
        value = mapping[key]
        full_key = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict):
            items.extend(_flatten_external(source, value, full_key))
        else:
            items.append(
                EvidenceItem(
                    source=source,
                    kind="observed",
                    key=full_key,
                    value=_sanitize_external(value, full_key),
                    untrusted=True,
                )
            )
    return items


def _serialized_json(value: Any) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump()
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _serialized_payload_size(value: Any) -> int:
    return len(_serialized_json(value).encode("utf-8"))


def _full_evidence_path(item: EvidenceItem) -> str:
    canonical_replica_fields = {
        "desired_replicas",
        "ready_replicas",
        "available_replicas",
    }

    if (
        item.source == "context.evidence"
        or item.source == "kubernetes.deployment"
    ) and item.key in canonical_replica_fields:
        return f"deployment.{item.key}"

    source = re.sub(r"\[\d+\]", "", item.source)
    return f"{source}.{item.key}"


def _find_contradictions(items: list[EvidenceItem]) -> list[Contradiction]:
    observations: dict[str, list[EvidenceItem]] = {}
    for item in items:
        observations.setdefault(_full_evidence_path(item), []).append(item)

    contradictions: list[Contradiction] = []
    for full_path in sorted(observations):
        distinct: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in observations[full_path]:
            serialized = _serialized_json(item.value)
            if serialized in seen:
                continue
            seen.add(serialized)
            distinct.append(
                {
                    "source": item.source,
                    "value": _sanitize_external(item.value, item.key),
                }
            )
        if len(distinct) > 1:
            contradictions.append(
                Contradiction(key=full_path, values=distinct)
            )
    return contradictions


def _build_payload(
    *,
    metadata: dict[str, Any],
    included: list[EvidenceItem],
    missing: list[str],
    partial: bool,
    collection_errors: dict[str, str],
    contradictions: list[Contradiction],
    truncation: EvidenceTruncation,
) -> dict[str, Any]:
    return {
        "metadata": metadata,
        "items": [item.model_dump() for item in included],
        "missing_evidence": missing,
        "partial_collection": partial,
        "collection_errors": collection_errors,
        "contradictions": [item.model_dump() for item in contradictions],
        "truncation": truncation.model_dump(),
    }


def _payload_with_fixed_size(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    truncation = payload["truncation"]
    truncation_dump = (
        truncation.model_dump()
        if isinstance(truncation, EvidenceTruncation)
        else dict(truncation)
    )
    serialized_size = 0
    candidate_payload = payload
    for _ in range(20):
        candidate = EvidenceTruncation(
            **{
                **truncation_dump,
                "serialized_size": serialized_size,
            }
        )
        candidate_payload = {
            **payload,
            "truncation": candidate.model_dump(),
        }
        next_size = _serialized_payload_size(candidate_payload)
        if next_size == serialized_size:
            return candidate_payload, next_size
        serialized_size = next_size
    return candidate_payload, _serialized_payload_size(candidate_payload)


def prepare_evidence(
    context: IncidentContext,
    limits: EvidenceLimits | None = None,
) -> PreparedEvidence:
    """Prepare a bounded, read-only, untrusted evidence snapshot."""
    if not isinstance(context, IncidentContext):
        raise TypeError("context must be an IncidentContext")
    if limits is not None and not isinstance(limits, EvidenceLimits):
        raise TypeError("limits must be an EvidenceLimits")

    effective_limits = limits or EvidenceLimits()
    if effective_limits.max_items < 1:
        raise ValueError("max_items must be at least 1")
    if effective_limits.max_serialized_bytes < 1:
        raise ValueError("max_serialized_bytes must be at least 1")

    metadata = _sanitize_external(
        {
            "incident_id": copy.deepcopy(context.incident_id),
            "resource_key": context.resource_key,
            "status": context.status,
            "classification": context.classification,
            "first_seen": context.first_seen,
            "last_seen": context.last_seen,
            "derived": True,
        },
        "metadata",
    )

    items: list[EvidenceItem] = []
    missing: list[str] = []

    if context.evidence:
        items.extend(_flatten_external("context.evidence", context.evidence))
    else:
        missing.append("context.evidence")

    if context.kubernetes.deployment is not None:
        items.extend(_flatten_external("kubernetes.deployment", context.kubernetes.deployment))
    else:
        missing.append("kubernetes.deployment")

    if context.kubernetes.pods:
        for index, pod in enumerate(context.kubernetes.pods):
            items.extend(_flatten_external(f"kubernetes.pods[{index}]", pod))
    else:
        missing.append("kubernetes.pods")

    if context.kubernetes.events:
        for index, event in enumerate(context.kubernetes.events):
            items.extend(_flatten_external(f"kubernetes.events[{index}]", event))
    else:
        missing.append("kubernetes.events")

    if context.kubernetes.errors:
        items.extend(_flatten_external("kubernetes.errors", context.kubernetes.errors))

    if context.recovery_attempts:
        for index, attempt in enumerate(context.recovery_attempts):
            items.extend(
                _flatten_external(
                    f"recovery_attempts[{index}]",
                    attempt.model_dump(),
                )
            )
    else:
        missing.append("recovery_attempts")

    collection_errors = _sanitize_external(
        context.kubernetes.errors,
        "kubernetes.errors",
    )
    count_exceeded = len(items) > effective_limits.max_items
    included = list(items[:effective_limits.max_items])
    size_exceeded = False

    while True:
        contradictions = _find_contradictions(included)
        truncation = EvidenceTruncation(
            count_exceeded=count_exceeded,
            size_exceeded=size_exceeded,
            original_count=len(items),
            included_count=len(included),
            omitted_count=len(items) - len(included),
            limit_items=effective_limits.max_items,
            serialized_size=0,
            limit_serialized_bytes=effective_limits.max_serialized_bytes,
        )
        payload = _build_payload(
            metadata=metadata,
            included=included,
            missing=missing,
            partial=context.kubernetes.partial,
            collection_errors=collection_errors,
            contradictions=contradictions,
            truncation=truncation,
        )
        final_payload, final_size = _payload_with_fixed_size(payload)

        if final_size <= effective_limits.max_serialized_bytes:
            break

        if not included:
            raise ValueError(
                "mandatory PreparedEvidence content exceeds "
                "max_serialized_bytes"
            )

        size_exceeded = True
        included.pop()

    final_truncation = final_payload["truncation"]
    final_truncation_dump = (
        final_truncation.model_dump()
        if isinstance(final_truncation, EvidenceTruncation)
        else dict(final_truncation)
    )
    final_truncation = EvidenceTruncation(
        **{
            **final_truncation_dump,
            "size_exceeded": size_exceeded,
            "included_count": len(included),
            "omitted_count": len(items) - len(included),
            "serialized_size": final_size,
        }
    )
    final_payload = {**final_payload, "truncation": final_truncation}
    final_payload, final_size = _payload_with_fixed_size(final_payload)

    if final_size > effective_limits.max_serialized_bytes:
        raise ValueError(
            "mandatory PreparedEvidence content exceeds "
            "max_serialized_bytes"
        )

    return PreparedEvidence(
        metadata=final_payload["metadata"],
        items=included,
        missing_evidence=missing,
        partial_collection=context.kubernetes.partial,
        collection_errors=collection_errors,
        contradictions=_find_contradictions(included),
        truncation=final_payload["truncation"],
    )
