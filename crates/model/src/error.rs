use std::fmt;

/// Typed error codes shared across fasynthes crates, worker protocols, and CLI surfaces.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Error {
    BadSchema,
    Denied,
    Limit,
    Conflict,
    Corrupt,
    CursorConflict,
    Stale,
    UnknownCommit,
    Configuration,
    Binding,
    Database,
    Writer,
    Policy,
    Worker,
    Journal,
    Incomplete,
    Migrations,
    Originals,
    Offline,
    Unavailable,
    Encrypted,
    Ambiguous,
    Unsupported,
    RequiresExpansion,
    MissingString,
    FormulaConflict,
    InvalidStyle,
    InvalidSheet,
    Multivolume,
}

impl Error {
    pub const fn code(self) -> &'static str {
        match self {
            Self::BadSchema => "BadSchema",
            Self::Denied => "Denied",
            Self::Limit => "Limit",
            Self::Conflict => "Conflict",
            Self::Corrupt => "Corrupt",
            Self::CursorConflict => "CursorConflict",
            Self::Stale => "Stale",
            Self::UnknownCommit => "UnknownCommit",
            Self::Configuration => "configuration",
            Self::Binding => "binding",
            Self::Database => "database",
            Self::Writer => "writer",
            Self::Policy => "policy",
            Self::Worker => "worker",
            Self::Journal => "journal",
            Self::Incomplete => "incomplete",
            Self::Migrations => "migrations",
            Self::Originals => "originals",
            Self::Offline => "offline",
            Self::Unavailable => "Unavailable",
            Self::Encrypted => "encrypted",
            Self::Ambiguous => "ambiguous",
            Self::Unsupported => "unsupported",
            Self::RequiresExpansion => "requires_expansion",
            Self::MissingString => "missing_string",
            Self::FormulaConflict => "formula_conflict",
            Self::InvalidStyle => "invalid_style",
            Self::InvalidSheet => "invalid_sheet",
            Self::Multivolume => "multivolume",
        }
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
