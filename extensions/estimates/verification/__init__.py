"""4-level exact Decimal verification package for estimates (D12)."""

from extensions.estimates.verification.arithmetic import (
    check_dual_rounding_equation,
    inspect_bim_rim_column_swap,
    inspect_mds_81_35_column_swap,
)
from extensions.estimates.verification.audit_rules import (
    verify_cost_coverage,
    verify_nmck,
    verify_regulatory_2026,
)
from extensions.estimates.verification.formula_eval import (
    QuantityFormulaResult,
    evaluate_quantity_formula,
)
from extensions.estimates.verification.graph_compiler import (
    DEFAULT_INCLUSIVE_VAT_TOKENS,
    DEFAULT_VAT_RATIO_CATALOG,
    INCLUSIVE_VAT_DENOMINATORS,
    compile_estimate_to_math_graph,
    is_inclusive_vat_label,
)
from extensions.estimates.verification.ks_acts import (
    verify_ks2_against_lsr,
    verify_ks3,
)
from extensions.estimates.verification.models import (
    VerificationDiagnostic,
    detect_whole_ruble_mode,
)
from extensions.estimates.verification.nr_sp_usn import (
    UsnCompensationResult,
    calculate_usn_input_vat_compensation,
    verify_item_cost_breakdown,
    verify_item_nr_sp,
    verify_position_sequence,
    verify_usn_compensation,
)
from extensions.estimates.verification.rules_registry import (
    VerificationContext,
    VerificationPolicy,
    VerificationRule,
    VerificationRuleRegistry,
)
from extensions.estimates.verification.taxes import (
    classify_tax_regime,
    resolve_authoritative_grand_total,
)
from extensions.estimates.verification.triage import (
    DEFAULT_NON_REASKABLE_CODES,
    DETERMINISTIC_TRACKS,
    build_repair_targets,
    decide_reask,
    triage_discrepancies,
)
from extensions.estimates.verification.verifier import (
    default_verification_registry,
    verify_estimate,
)
from extensions.estimates.verification.vor import verify_vor

__all__ = [
    "DEFAULT_INCLUSIVE_VAT_TOKENS",
    "DEFAULT_NON_REASKABLE_CODES",
    "DEFAULT_VAT_RATIO_CATALOG",
    "DETERMINISTIC_TRACKS",
    "INCLUSIVE_VAT_DENOMINATORS",
    "QuantityFormulaResult",
    "UsnCompensationResult",
    "VerificationContext",
    "VerificationDiagnostic",
    "VerificationPolicy",
    "VerificationRule",
    "VerificationRuleRegistry",
    "build_repair_targets",
    "calculate_usn_input_vat_compensation",
    "check_dual_rounding_equation",
    "classify_tax_regime",
    "compile_estimate_to_math_graph",
    "decide_reask",
    "default_verification_registry",
    "detect_whole_ruble_mode",
    "evaluate_quantity_formula",
    "inspect_bim_rim_column_swap",
    "inspect_mds_81_35_column_swap",
    "is_inclusive_vat_label",
    "resolve_authoritative_grand_total",
    "triage_discrepancies",
    "verify_cost_coverage",
    "verify_estimate",
    "verify_item_cost_breakdown",
    "verify_item_nr_sp",
    "verify_ks2_against_lsr",
    "verify_ks3",
    "verify_nmck",
    "verify_position_sequence",
    "verify_regulatory_2026",
    "verify_usn_compensation",
    "verify_vor",
]
