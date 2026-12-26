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
from adapters.extensions.calibration import calibrate_domain_module_crc
from adapters.extensions.embeddings import ENCODER_DIM, OnnxTextEncoder, cosine_similarity
from adapters.extensions.coverage import CoverageAccountant, compress_ignored_intervals
from adapters.extensions.provenance import (
    DECIMAL_PREC,
    DECIMAL_ROUNDING,
    PROV_ROLES,
    DecimalPair,
    ProvDagBuilder,
    ProvEdge,
    classify_discrepancy,
    compute_dag_merkle_sha256,
    decimal_context_256,
    ensure_acyclic,
)
from adapters.extensions.registry import DomainOrchestrator
from adapters.extensions.sanitizer import (
    SanitizationReceipt,
    SanitizedPayload,
    SanitizerPolicy,
    UntrustedDocumentSanitizer,
)
from adapters.extensions.schema_cache import (
    SCHEMA_INDUCTION_MAX_RETRIES,
    SchemaCacheEntry,
    SchemaInductionCache,
    compute_k_schema,
    delexicalize_tokens,
)
from adapters.extensions.snapshot_bridge import snapshot_to_domain_document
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
    "CoverageAccountant",
    "DECIMAL_PREC",
    "DECIMAL_ROUNDING",
    "DecimalPair",
    "DomainAnalysisResult",
    "DomainBlock",
    "DomainDocument",
    "DomainEscalationRequest",
    "DomainModelArtifact",
    "DomainModule",
    "DomainModuleDescriptor",
    "DomainOrchestrator",
    "ENCODER_DIM",
    "NumericObservation",
    "OnnxTextEncoder",
    "PROV_ROLES",
    "ProvDagBuilder",
    "ProvEdge",
    "SCHEMA_INDUCTION_MAX_RETRIES",
    "SanitizationReceipt",
    "SanitizedPayload",
    "SanitizerPolicy",
    "SchemaCacheEntry",
    "SchemaInductionCache",
    "UntrustedDocumentSanitizer",
    "calibrate_domain_module_crc",
    "classify_discrepancy",
    "column_type_signature",
    "compress_ignored_intervals",
    "compute_dag_merkle_sha256",
    "compute_k_schema",
    "cosine_similarity",
    "decimal_context_256",
    "delexicalize_tokens",
    "discover_arithmetic_triples",
    "ensure_acyclic",
    "guard_domain_training_cohort",
    "order_pages_structurally",
    "parse_decimal_exact",
    "signature_similarity",
    "snapshot_to_domain_document",
    "table_rows",
]
