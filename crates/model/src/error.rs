use std::fmt;

/// Non-sensitive operator guidance. This never contains exception messages or data.
#[derive(Debug, Clone, Copy, PartialEq, Eq, serde::Serialize)]
pub struct ErrorDetails {
    pub class: &'static str,
    pub stage: &'static str,
    pub owner: &'static str,
    pub retryable: bool,
    pub reason: &'static str,
}

// Generate the enum and its code and classification together. A new error
// cannot silently inherit a retry decision or an unrelated fallback class.
macro_rules! errors {
    ($($name:ident => ($code:literal, $class:literal, $stage:literal, $owner:literal, $retry:literal)),+ $(,)?) => {
        /// Typed error codes shared across crates, worker protocols and CLI surfaces.
        #[derive(Debug, Clone, Copy, PartialEq, Eq)]
        pub enum Error { $($name),+ }

        impl Error {
            pub const ALL: &'static [Self] = &[$(Self::$name),+];

            pub const fn code(self) -> &'static str {
                match self { $(Self::$name => $code),+ }
            }

            pub const fn details(self) -> ErrorDetails {
                match self {
                    $(Self::$name => ErrorDetails {
                        class: $class, stage: $stage, owner: $owner, retryable: $retry, reason: $code,
                    }),+
                }
            }
        }
    };
}

errors! {
    BadSchema => ("BadSchema", "invalid_input", "validation", "sender", false),
    Denied => ("Denied", "policy_denied", "authorization", "policy_owner", false),
    Limit => ("Limit", "document_limit", "validation", "sender", false),
    CapacityExhausted => ("capacity_exhausted", "installation_limit", "storage", "operator", false),
    Overloaded => ("overloaded", "temporary_infrastructure", "admission", "system", true),
    Conflict => ("Conflict", "conflict", "binding", "sender", false),
    Corrupt => ("Corrupt", "integrity", "verification", "operator", false),
    CursorConflict => ("CursorConflict", "conflict", "read", "operator", false),
    Stale => ("Stale", "conflict", "verification", "operator", false),
    UnknownCommit => ("UnknownCommit", "unknown_outcome", "commit", "system", false),
    Configuration => ("configuration", "configuration", "startup", "operator", false),
    Binding => ("binding", "configuration", "binding", "operator", false),
    Database => ("database", "infrastructure", "storage", "operator", false),
    Writer => ("writer", "infrastructure", "startup", "operator", false),
    Policy => ("policy", "infrastructure", "authorization", "operator", false),
    Worker => ("worker", "infrastructure", "reader", "operator", false),
    Journal => ("journal", "integrity", "authorization", "operator", false),
    Incomplete => ("incomplete", "conflict", "registration", "operator", false),
    Migrations => ("migrations", "configuration", "startup", "operator", false),
    Originals => ("originals", "integrity", "storage", "operator", false),
    Offline => ("offline", "configuration", "admission", "operator", false),
    Unavailable => ("Unavailable", "unknown", "service", "operator", false),
    Encrypted => ("encrypted", "unsupported", "probe", "sender", false),
    Ambiguous => ("ambiguous", "invalid_input", "probe", "sender", false),
    Unsupported => ("unsupported", "unsupported", "probe", "sender", false),
    RequiresExpansion => ("requires_expansion", "unsupported", "probe", "sender", false),
    MissingString => ("missing_string", "invalid_input", "reader", "sender", false),
    FormulaConflict => ("formula_conflict", "invalid_input", "reader", "sender", false),
    InvalidStyle => ("invalid_style", "invalid_input", "reader", "sender", false),
    InvalidSheet => ("invalid_sheet", "invalid_input", "reader", "sender", false),
    Multivolume => ("multivolume", "unsupported", "probe", "sender", false),
    ReaderFailed => ("reader_failed", "internal", "reader", "developer", false),
    Revoked => ("revoked", "policy_denied", "authorization", "policy_owner", false),
    OperatorAbort => ("operator_abort", "cancelled", "reader", "operator", false),
}

impl Error {
    /// The persisted reason may be an arbitrary operator code. Never copy it
    /// into a diagnostic or infer that the host should resubmit the document.
    pub fn failed_snapshot(reason: &str) -> ErrorDetails {
        let cause = match reason {
            "Corrupt" => Self::Corrupt,
            "CursorConflict" => Self::CursorConflict,
            "reader_failed" => Self::ReaderFailed,
            "document_db_error" => Self::Database,
            "revoked" => Self::Revoked,
            "operator_abort" => Self::OperatorAbort,
            _ => Self::Unavailable,
        };
        cause.details()
    }

    pub fn from_anyhow(err: &anyhow::Error) -> Option<Self> {
        err.downcast_ref::<Self>().copied().or_else(|| {
            err.chain()
                .find_map(|cause| cause.downcast_ref::<Self>().copied())
        })
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl std::error::Error for Error {}

#[cfg(test)]
mod tests {
    use super::Error;
    use anyhow::anyhow;

    #[test]
    fn extracts_typed_error_from_wrapped_chain() {
        let base = anyhow!(Error::Denied);
        let wrapped = base.context("outer step").context(Error::Incomplete);
        // Outermost typed error wins when chaining down from the root of the anyhow chain.
        assert_eq!(Error::from_anyhow(&wrapped), Some(Error::Incomplete));
        let inner_only = anyhow!(Error::CursorConflict).context("retrying snapshot");
        assert_eq!(Error::from_anyhow(&inner_only), Some(Error::CursorConflict));
        assert_eq!(Error::from_anyhow(&anyhow!("plain string")), None);
    }

    #[test]
    fn display_matches_wire_code() {
        for err in [
            Error::BadSchema,
            Error::Denied,
            Error::Limit,
            Error::CursorConflict,
            Error::UnknownCommit,
            Error::Migrations,
            Error::Encrypted,
            Error::RequiresExpansion,
            Error::MissingString,
            Error::FormulaConflict,
            Error::InvalidStyle,
            Error::InvalidSheet,
        ] {
            assert_eq!(err.to_string(), err.code());
        }
    }
}
