//! Optional read summaries and diagnostics for strict Wire v1 peers. Only a matching schema digest
//! in a canonical hello enables the extra field on this connection.
use super::*;

const SCHEMA: &[u8] = include_bytes!("../../../../schemas/host/v1/error-details.json");

const CONTENT: &[u8] = include_bytes!("../../../../schemas/host/v1/content-summary.json");

pub(super) struct Profile {
    pub hello: Value,
    pub reading: bool,
    pub detailed: bool,
    pub content_summary: bool,
}

impl Profile {
    pub fn negotiate(incoming: &[u8]) -> Result<Self> {
        for (reading, content_summary) in [(false, false), (true, false), (true, true)] {
            let mut hello = if reading { read::hello() } else { hello() };
            if content_summary {
                hello["payload"]["content_summary"] = json!(hash(CONTENT));
            }
            for detailed in [false, true] {
                if detailed {
                    hello["payload"]["error_details"] = json!(hash(SCHEMA));
                }
                if incoming == serde_json::to_vec(&hello)? {
                    return Ok(Self {
                        hello,
                        reading,
                        detailed,
                        content_summary,
                    });
                }
            }
        }
        anyhow::bail!(Error::BadSchema)
    }

    pub fn failure(&self, id: &str, epoch: i64, cause: Error) -> Value {
        let code = match cause {
            Error::CapacityExhausted | Error::Overloaded => Error::Limit,
            Error::BadSchema | Error::Denied | Error::Limit | Error::Conflict | Error::Corrupt => {
                cause
            }
            Error::Encrypted
            | Error::Ambiguous
            | Error::Unsupported
            | Error::RequiresExpansion
            | Error::UnknownCommit
                if !self.reading =>
            {
                cause
            }
            _ => Error::Unavailable,
        };
        let mut reply = answer(id, epoch, Value::Null, Some(code.code()));
        if self.detailed {
            // Preserve the v1 visibility boundary, even when the caller opts in.
            let visible = if code == Error::Unavailable {
                code
            } else {
                cause
            };
            reply["error_details"] = json!(visible.details());
        }
        reply
    }

    pub fn success(&self, id: &str, epoch: i64, data: Value) -> Value {
        let mut reply = answer(id, epoch, data, None);
        if self.detailed && self.reading && reply["data"]["state"] == "failed" {
            let reason = reply["data"]["reason"].as_str().unwrap_or_default();
            reply["error_details"] = json!(Error::failed_snapshot(reason));
        }
        reply
    }
}

pub(super) fn classify(error: &anyhow::Error) -> Error {
    if error
        .downcast_ref::<io::Error>()
        .is_some_and(|e| e.raw_os_error() == Some(libc::ENOSPC))
    {
        return Error::CapacityExhausted;
    }
    Error::from_anyhow(error).unwrap_or(Error::Unavailable)
}

pub(super) fn admission(error: Error) -> Error {
    if error == Error::Limit {
        Error::Overloaded
    } else {
        error
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn exact_negotiation_and_old_client() -> Result<()> {
        for mut hello in [hello(), read::hello()] {
            let plain = Profile::negotiate(&serde_json::to_vec(&hello)?)?;
            let legacy = answer("req", 1, Value::Null, Some("Limit"));
            assert_eq!(plain.failure("req", 1, Error::CapacityExhausted), legacy);
            hello["payload"]["error_details"] = json!("invalid");
            assert!(Profile::negotiate(&serde_json::to_vec(&hello)?).is_err());
            hello["payload"]["error_details"] = json!(hash(SCHEMA));
            let details = Profile::negotiate(&serde_json::to_vec(&hello)?)?;
            for (cause, reason) in [
                (Error::Limit, "Limit"),
                (Error::CapacityExhausted, "capacity_exhausted"),
                (admission(Error::Limit), "overloaded"),
            ] {
                let mut answer = details.failure("req", 1, cause);
                assert_eq!(answer["error_details"]["reason"], reason);
                assert_eq!(
                    answer["error_details"]["retryable"],
                    cause == Error::Overloaded
                );
                answer.as_object_mut().unwrap().remove("error_details");
                assert_eq!(answer, legacy);
            }
            assert_eq!(
                details.failure("req", 1, Error::Journal)["error_details"]["reason"],
                "Unavailable"
            );
            if details.reading {
                let data = json!({"state":"failed","reason":"reader_failed"});
                assert_eq!(
                    details.success("req", 1, data)["error_details"]["owner"],
                    "developer"
                );
            } else {
                let unknown = details.failure("req", 1, Error::UnknownCommit);
                assert_eq!(unknown["retry"], "lookup");
                assert_eq!(unknown["error_details"]["retryable"], false);
            }
        }
        Ok(())
    }

    #[test]
    fn stored_failures_require_operator_action_and_hide_unknown_codes() {
        let profile = Profile {
            hello: read::hello(),
            reading: true,
            detailed: true,
            content_summary: false,
        };
        for (stored, expected) in [
            ("CursorConflict", "CursorConflict"),
            ("Corrupt", "Corrupt"),
            ("custom_abort", "Unavailable"),
        ] {
            let data = json!({"state":"failed", "reason":stored});
            let reply = profile.success("req", 1, data);
            let details = &reply["error_details"];
            assert_eq!(details["reason"], expected);
            assert_eq!(details["owner"], "operator");
            assert_eq!(details["retryable"], false);
        }
    }

    #[test]
    fn content_summary_is_read_only_and_requires_a_pinned_digest() -> Result<()> {
        for detailed in [false, true] {
            for mut hello in [hello(), read::hello()] {
                if detailed {
                    hello["payload"]["error_details"] = json!(hash(SCHEMA));
                }
                hello["payload"]["content_summary"] = json!("invalid");
                assert!(Profile::negotiate(&serde_json::to_vec(&hello)?).is_err());
                hello["payload"]["content_summary"] = json!(hash(CONTENT));
                let negotiated = Profile::negotiate(&serde_json::to_vec(&hello)?);
                if hello["payload"]["protocol"] == "host-read/1" {
                    let profile = negotiated?;
                    assert!(profile.reading && profile.content_summary);
                    assert_eq!(profile.detailed, detailed);
                } else {
                    assert!(negotiated.is_err());
                }
            }
        }
        Ok(())
    }

    #[test]
    fn diagnostics_are_complete_and_bounded() -> Result<()> {
        let schema: Value = serde_json::from_slice(SCHEMA)?;
        let validator = jsonschema::validator_for(&schema)?;
        assert_eq!(schema["enum"].as_array().unwrap().len(), Error::ALL.len());
        let mut codes = std::collections::BTreeSet::new();
        for cause in Error::ALL {
            assert!(codes.insert(cause.code()));
            assert!(validator.is_valid(&json!(cause.details())), "{cause}");
        }
        assert_eq!(
            classify(&anyhow::anyhow!("sensitive payload")),
            Error::Unavailable
        );
        assert_eq!(
            classify(&io::Error::from_raw_os_error(libc::ENOSPC).into()),
            Error::CapacityExhausted
        );
        assert!(!Error::failed_snapshot("unknown").retryable);
        Ok(())
    }
}
