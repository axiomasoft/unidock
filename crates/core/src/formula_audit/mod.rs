//! Two-tier formula auditor (Level-1 exact `Decimal256`, Level-2 optional shadow oracle).

pub mod ast;
pub mod decimal;
pub mod eval;
pub mod graph;
mod lexer;
pub mod oracle;

pub use decimal::{DECIMAL_PREC, Decimal256, DecimalError};
pub use eval::{AuditCell, AuditFinding, AuditOutcome, CellVal, audit_sheet};
pub use oracle::{
    ExternalLinkPolicy, LEVEL2_FUNCTIONS, OfflineFormualizerOracle, OracleConfig, OracleError,
    OracleLimits, OracleRequest, OracleResponse, PRECISION_TAG_IEEE754, ShadowFormulaOracle,
};
