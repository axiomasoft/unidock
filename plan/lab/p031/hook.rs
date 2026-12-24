// Contract experiment. Abstract facts, no external effects or package implementation.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Scope {
    Local,
    Source,
    Analysis,
    Consumer,
}
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Route {
    Codex,
    Agy,
    OpenAi,
}
#[derive(Clone, Copy)]
pub enum Action {
    Receive,
    Select(Route),
    Release,
    Correct(Scope),
    Sync,
}
pub struct Facts {
    pub policy: [u8; 32],
    pub expected: [u8; 32],
    pub epoch: u64,
    pub now: u64,
    pub valid_until: u64,
    pub permission: bool,
    pub offline: bool,
    pub confirmed_channel: bool,
    pub metered: bool,
    pub allow_metered: bool,
    pub available: u64,
    pub pending: bool,
    pub all_releases: bool,
    pub no_hold: bool,
    pub retains_evidence: bool,
    pub preview: bool,
    pub class: String,
}
#[derive(Debug, PartialEq, Eq)]
pub enum Decision {
    Deny,
    Wait,
    Preview,
    Allow,
    Repair(Scope),
}
pub enum Failure {
    Timeout,
    Protocol,
    Unavailable,
}
pub trait PolicyHook {
    fn evaluate(&self, action: Action, facts: &Facts) -> Result<Decision, Failure>;
}
pub fn evaluate(hook: &dyn PolicyHook, a: Action, f: &Facts) -> Decision {
    use Decision::*;
    if !f.permission || f.expected != f.policy || f.now >= f.valid_until {
        return Deny;
    }
    match a {
        Action::Release if !f.all_releases || !f.no_hold || !f.retains_evidence => return Wait,
        Action::Select(_) if f.offline || !f.confirmed_channel || f.metered && !f.allow_metered => {
            return Deny;
        }
        Action::Select(_) if f.available == 0 || f.pending => return Wait,
        _ => (),
    }
    match (a, hook.evaluate(a, f)) {
        (_, Err(_)) => Wait,
        (Action::Release, Ok(Allow)) if f.preview => Preview,
        (Action::Correct(request), Ok(Repair(scope))) if request == scope => Repair(scope),
        (Action::Correct(_), Ok(_)) | (_, Ok(Repair(_))) => Deny,
        (_, Ok(value)) => value,
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    use Decision::*;
    struct Example;
    impl PolicyHook for Example {
        fn evaluate(&self, a: Action, f: &Facts) -> Result<Decision, Failure> {
            if f.class == "down" {
                return Err(Failure::Timeout);
            }
            if f.class != "synthetic" {
                return Ok(Deny);
            }
            Ok(match a {
                Action::Correct(scope) => Repair(scope),
                _ => Allow,
            })
        }
    }
    fn facts() -> Facts {
        Facts {
            policy: [0; 32],
            expected: [0; 32],
            epoch: 1,
            now: 1,
            valid_until: 2,
            permission: true,
            offline: false,
            confirmed_channel: true,
            metered: false,
            allow_metered: false,
            available: 1,
            pending: false,
            all_releases: true,
            no_hold: true,
            retains_evidence: true,
            preview: true,
            class: "synthetic".into(),
        }
    }
    #[test]
    fn no_auto_release() {
        let mut f = facts();
        let check = |f: &Facts| evaluate(&Example, Action::Release, f);
        assert_eq!(check(&f), Preview);
        f.preview = false;
        f.no_hold = false;
        assert_eq!(check(&f), Wait);
        f.no_hold = true;
        f.class = "down".into();
        assert_eq!(check(&f), Wait);
        f.class = "synthetic".into();
        f.expected = [1; 32];
        assert_eq!(check(&f), Deny);
    }
    #[test]
    fn subscription_limits() {
        let mut f = facts();
        let check = |f: &Facts| evaluate(&Example, Action::Select(Route::Codex), f);
        assert_eq!(check(&f), Allow);
        f.metered = true;
        assert_eq!(check(&f), Deny);
        f.metered = false;
        f.available = 0;
        assert_eq!(check(&f), Wait);
        f.available = 1;
        f.pending = true;
        assert_eq!(check(&f), Wait);
        f.pending = false;
        f.permission = false;
        assert_eq!(check(&f), Deny);
    }
    #[test]
    fn consumer_only() {
        assert_eq!(
            evaluate(&Example, Action::Correct(Scope::Consumer), &facts()),
            Repair(Scope::Consumer)
        );
    }
}
