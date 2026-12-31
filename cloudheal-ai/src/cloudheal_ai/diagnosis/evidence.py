import copy
import json
import math
import re
from dataclasses import dataclass
from typing import Any, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field

from cloudheal_ai.diagnosis.context import IncidentContext


DEFAULT_MAX_ITEMS = 100
DEFAULT_MAX_SERIALIZED_BYTES = 32 * 1024
MAX_EVIDENCE_INPUT_NODES = 50_000
MAX_EVIDENCE_INPUT_CHARACTERS = 1_048_576
MAX_EVIDENCE_INPUT_DEPTH = 64

_SECRET_KEY_RE = re.compile(
    r"(authorization|api[\s_-]?key|access[\s_-]?token|auth[\s_-]?token|"
    r"bearer|credential|pass(?:word|wd|phrase)|private[\s_-]?key|secret|"
    r"session[\s_-]?(?:cookie|id|identifier)|cookie|token)",
    re.IGNORECASE,
)
_SECRET_VALUE_RE = re.compile(
    r"(eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+|"
    r"bearer\s+[A-Za-z0-9._~+/=-]+|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|"
    r"-----BEGIN CERTIFICATE-----|"
    r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{20,}(?![A-Za-z0-9]))",
    re.IGNORECASE,
)
_EMBEDDED_SECRET_RE = re.compile(
    r"(?i)(\b(?:pass(?:word|wd|phrase)|authorization|"
    r"api[\s_-]?key|access[\s_-]?token|auth[\s_-]?token|"
    r"session[\s_-]?(?:cookie|id|identifier)|cookie|"
    r"client[\s_-]?secret|private[\s_-]?key|secret|"
    r"credential|token)\b\s*(?:=|:)\s*)"
    r"(.*?)(?=(?:[,;]\s*[A-Za-z][A-Za-z0-9_-]*\s*(?:=|:))|[\r\n]|$)"
)
_COOKIE_HEADER_RE = re.compile(
    r"(?im)(\b(?:set-cookie|cookie)\s*:\s*)[^\r\n]*"
)
_AUTH_SCHEME_RE = re.compile(
    r"(?i)\b(Basic|Bearer)\s+[A-Za-z0-9._~+/=-]+"
)
_DATABASE_URI_RE = re.compile(
    r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)"
    r"://[^:\s/@]+:[^@\s]+@[^\s]+"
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
        safe_mapping: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise ValueError(
                    "Evidence contains an unsupported mapping key type"
                )
            safe_key = _sanitize_external(key)
            safe_mapping[safe_key] = _safe_copy(item)
        return safe_mapping
    if isinstance(value, (list, tuple, set)):
        return [_safe_copy(item) for item in value]
    raise ValueError("Evidence contains an unsupported value type")


def _iter_children(value: Any) -> Iterator[Any]:
    if isinstance(value, BaseModel):
        yield from value.__dict__.values()
    elif isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str):
                raise ValueError(
                    "Evidence contains an unsupported mapping key type"
                )
            yield key
            yield child
    elif isinstance(value, (list, tuple, set)):
        yield from value


def validate_evidence_input_complexity(value: Any) -> None:
    """Bound traversal before copying or sanitizing incident evidence."""
    stack: list[tuple[Iterator[Any], int, int | None]] = [
        (iter((value,)), 0, None)
    ]
    active_containers: set[int] = set()
    node_count = 0
    character_count = 0

    while stack:
        iterator, depth, container_id = stack[-1]
        try:
            item = next(iterator)
        except StopIteration:
            stack.pop()
            if container_id is not None:
                active_containers.remove(container_id)
            continue

        node_count += 1
        if node_count > MAX_EVIDENCE_INPUT_NODES:
            raise ValueError("Evidence input exceeds the processing budget")

        if isinstance(item, str):
            character_count += len(item)
            if character_count > MAX_EVIDENCE_INPUT_CHARACTERS:
                raise ValueError("Evidence input exceeds the processing budget")

        if isinstance(item, int) and not isinstance(item, bool):
            if item.bit_length() > 16_384:
                raise ValueError("Evidence input exceeds the processing budget")

        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("Evidence values must not contain NaN or infinity")

        if not isinstance(
            item,
            (
                BaseModel,
                dict,
                list,
                tuple,
                set,
                type(None),
                bool,
                int,
                float,
                str,
            ),
        ):
            raise ValueError("Evidence contains an unsupported value type")

        if isinstance(item, (BaseModel, dict, list, tuple, set)):
            if depth >= MAX_EVIDENCE_INPUT_DEPTH:
                raise ValueError("Evidence input exceeds the nesting limit")
            identity = id(item)
            if identity in active_containers:
                raise ValueError("Evidence input contains a recursive structure")
            active_containers.add(identity)
            stack.append(
                (iter(_iter_children(item)), depth + 1, identity)
            )


def _contains_secret_value(value: str) -> bool:
    return bool(_SECRET_VALUE_RE.search(value))


def _redact_database_uri(uri: str) -> str:
    scheme_separator = "://"
    if scheme_separator not in uri:
        return "[REDACTED]"
    scheme, remainder = uri.split(scheme_separator, 1)
    if "@" not in remainder:
        return "[REDACTED]"
    _, host = remainder.rsplit("@", 1)
    return f"{scheme}{scheme_separator}[REDACTED]@{host}"


def _sanitize_external(value: Any, key: str = "") -> Any:
    if _SECRET_KEY_RE.search(key):
        return "[REDACTED]"
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for child_key, child_value in value.items():
            if not isinstance(child_key, str):
                raise ValueError(
                    "Evidence contains an unsupported mapping key type"
                )
            key_text = child_key
            safe_key = _sanitize_external(key_text)
            sanitized[safe_key] = _sanitize_external(
                child_value,
                key_text,
            )
        return sanitized
    if isinstance(value, set):
        sanitized_values = [
            _sanitize_external(child, key) for child in value
        ]
        return sorted(sanitized_values, key=_serialized_json)
    if isinstance(value, (list, tuple)):
        return [_sanitize_external(child, key) for child in value]
    if isinstance(value, str):
        if _contains_secret_value(value):
            return "[REDACTED]"
        sanitized = _DATABASE_URI_RE.sub(
            lambda match: _redact_database_uri(match.group(0)),
            value,
        )
        sanitized = _COOKIE_HEADER_RE.sub(
            lambda match: f"{match.group(1)}[REDACTED]",
            sanitized,
        )
        sanitized = _AUTH_SCHEME_RE.sub(
            lambda match: f"{match.group(1)} [REDACTED]",
            sanitized,
        )
        sanitized = _EMBEDDED_SECRET_RE.sub(
            lambda match: f"{match.group(1)}[REDACTED]",
            sanitized,
        )
        return sanitized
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
        full_key = _sanitize_external(full_key)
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
    )


def _serialized_payload_size(value: Any) -> int:
    return len(_serialized_json(value).encode("utf-8"))


def _full_evidence_path(item: EvidenceItem) -> str:
    source = _sanitize_external(item.source)
    canonical_replica_fields = {
        "desired_replicas",
        "ready_replicas",
        "available_replicas",
    }

    if (
        source == "context.evidence"
        or source == "kubernetes.deployment"
    ) and item.key in canonical_replica_fields:
        return f"deployment.{item.key}"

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
                    "source": _sanitize_external(item.source),
                    "value": _sanitize_external(item.value, item.key),
                }
            )
        if len(distinct) > 1:
            contradictions.append(
                Contradiction(key=full_path, values=distinct)
            )
    return contradictions


def validate_prepared_evidence_bounds(evidence: PreparedEvidence) -> None:
    """Recheck the actual provider payload, not caller-supplied limit metadata."""
    if not isinstance(evidence, PreparedEvidence):
        raise TypeError("evidence must be PreparedEvidence")

    if len(evidence.items) > DEFAULT_MAX_ITEMS:
        raise ValueError("Prepared evidence exceeds the item limit")
    validate_evidence_input_complexity(evidence)
    actual_size = _serialized_payload_size(evidence)
    truncation = evidence.truncation
    if actual_size > DEFAULT_MAX_SERIALIZED_BYTES:
        raise ValueError("Prepared evidence exceeds the serialized byte limit")
    if (
        truncation.limit_items < 1
        or truncation.limit_items > DEFAULT_MAX_ITEMS
        or truncation.limit_serialized_bytes < 1
        or truncation.limit_serialized_bytes > DEFAULT_MAX_SERIALIZED_BYTES
        or truncation.original_count < len(evidence.items)
        or truncation.included_count != len(evidence.items)
        or truncation.omitted_count
        != truncation.original_count - len(evidence.items)
        or truncation.serialized_size != actual_size
    ):
        raise ValueError("Prepared evidence metadata is inconsistent")
    if evidence.metadata != _sanitize_external(
        evidence.metadata,
        "metadata",
    ):
        raise ValueError("Prepared evidence metadata is not sanitized")
    if evidence.collection_errors != _sanitize_external(
        evidence.collection_errors,
        "kubernetes.errors",
    ):
        raise ValueError("Prepared evidence errors are not sanitized")
    if evidence.missing_evidence != _sanitize_external(
        evidence.missing_evidence,
    ):
        raise ValueError("Prepared evidence missing-data markers are invalid")
    if any(not item.untrusted for item in evidence.items):
        raise ValueError("Provider evidence items must be untrusted")
    for item in evidence.items:
        if item.source != _sanitize_external(item.source):
            raise ValueError("Prepared evidence sources are not sanitized")
        if item.key != _sanitize_external(item.key):
            raise ValueError("Prepared evidence keys are not sanitized")
        if item.value != _sanitize_external(item.value, item.key):
            raise ValueError("Prepared evidence values are not sanitized")
    if evidence.contradictions != _find_contradictions(evidence.items):
        raise ValueError("Prepared evidence contradictions are inconsistent")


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

    validate_evidence_input_complexity(context)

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
