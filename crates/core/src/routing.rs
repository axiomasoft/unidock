//! Choose a registered reader before allocating a job. Placement never
//! authorizes data transfer. The execution boundary must recheck the grant.
use crate::local::{Input, Plan, Profile};
use std::collections::BTreeMap;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub enum Placement {
    Here,
    Worker,
    Provider,
}

pub struct Route {
    pub method: String,
    pub operation: String,
    pub profile: Profile,
    pub placement: Placement,
    pub memory_mib: u64,
    pub cpu_ms: u64,
    pub gpu: bool,
    pub cost_usd8: Option<u64>,
    pub admitted: bool,
}

#[derive(Default)]
pub struct Budget {
    pub memory_mib: u64,
    pub cpu_ms: u64,
    pub gpu: bool,
    pub spend_usd8: u64,
    pub worker_grant: bool,
    pub provider_grant: bool,
}

pub struct Policy {
    pub operations: BTreeMap<String, String>,
    pub documents: BTreeMap<(String, String), String>,
    pub regions: BTreeMap<(String, String), String>,
}

impl Policy {
    /// An explicit but unavailable selection yields a gap. Never retry
    /// through a different processor automatically.
    pub fn choose<'a>(
        &self,
        catalog: &'a [Route],
        operation: &str,
        input: &Input,
        budget: &mut Budget,
    ) -> Result<&'a Route, &'static str> {
        let route = self.resolve(catalog, operation, input, budget)?;
        budget.reserve(route)?;
        Ok(route)
    }

    fn resolve<'a>(
        &self,
        catalog: &'a [Route],
        operation: &str,
        input: &Input,
        budget: &Budget,
    ) -> Result<&'a Route, &'static str> {
        let method = self
            .regions
            .get(&(operation.into(), input.region()))
            .or_else(|| {
                self.documents
                    .get(&(operation.into(), input.address.rev.clone()))
            })
            .or_else(|| self.operations.get(operation))
            .ok_or("no_route")?;
        let mut candidates = catalog
            .iter()
            .filter(|c| &c.method == method && c.operation == operation);
        let route = candidates.next().ok_or("missing_handler")?;
        if candidates.next().is_some() || !route.admitted {
            return Err("unverified_handler");
        }
        match route.placement {
            Placement::Worker if !budget.worker_grant => return Err("remote_denied"),
            Placement::Provider if !budget.provider_grant => return Err("provider_denied"),
            _ => (),
        }
        Ok(route)
    }

    /// Build a local plan and an auditable decision per region. Never silently
    /// substitute a local profile for an IPC or external route.
    pub fn local_plan(
        &self,
        plan: &mut Plan,
        catalog: &[Route],
        budget: &mut Budget,
    ) -> BTreeMap<String, Result<String, &'static str>> {
        let mut decisions = BTreeMap::new();
        for input in plan.windows.iter().flat_map(|w| &w.targets) {
            let route = self.resolve(catalog, "read", input, budget).and_then(|r| {
                if r.placement == Placement::Here {
                    budget.reserve(r)?;
                    Ok(r)
                } else {
                    Err("separate_job")
                }
            });
            plan.regions.insert(
                input.region(),
                route.map_or(Profile::Unavailable, |r| r.profile),
            );
            decisions.insert(input.region(), route.map(|r| r.method.clone()));
        }
        decisions
    }
}

impl Budget {
    fn reserve(&mut self, route: &Route) -> Result<(), &'static str> {
        let cost = route.cost_usd8.ok_or("unknown_cost")?;
        if route.gpu && !self.gpu
            || route.memory_mib > self.memory_mib
            || route.cpu_ms > self.cpu_ms
            || cost > self.spend_usd8
        {
            return Err("limit");
        }
        self.cpu_ms -= route.cpu_ms;
        self.spend_usd8 -= cost;
        Ok(())
    }
}
