"""Domain-neutral SDK for detachable D12 extensions over PostgreSQL observations."""

from adapters.extensions.base import (
    AgentResolver,
    DomainAnalysisResult,
    DomainBlock,
    DomainDocument,
    DomainEscalationRequest,
    DomainModelArtifact,
    DomainModule,
    DomainModuleDescriptor,
    NumericObservation,
    guard_domain_training_cohort,
)
from adapters.extensions.registry import DomainOrchestrator
from adapters.extensions.structural import (
    column_type_signature,
    discover_arithmetic_triples,
    order_pages_structurally,
    parse_decimal_exact,
    signature_similarity,
    table_rows,
)

__all__ = [
    "AgentResolver",
    "DomainAnalysisResult",
    "DomainBlock",
    "DomainDocument",
    "DomainEscalationRequest",
    "DomainModelArtifact",
    "DomainModule",
    "DomainModuleDescriptor",
    "DomainOrchestrator",
    "NumericObservation",
    "column_type_signature",
    "discover_arithmetic_triples",
    "guard_domain_training_cohort",
    "order_pages_structurally",
    "parse_decimal_exact",
    "signature_similarity",
    "table_rows",
]
