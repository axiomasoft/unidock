// -*- mode: Bluespec; -*-
// Formal specification for unidock core safety (8 invariants) and liveness (3 properties).
// Synchronized with migrations/pg19/001..020 via tools/security/check_spec_sync.py.

module core_safety {
  pure val SPEC_MIGRATION_VERSION: int = 20

  type JobState = str
  type AttemptState = str
  type ReplicaState = str

  // One in-progress snapshot with a representative run-less job per revision.
  // Analysis jobs and their billable attempts are modelled separately below.
  type Build = { state: str, job: str, jobEpoch: int, sealEpoch: int, revokeEpoch: int }
  pure val initialBuild: Build =
    { state: "building", job: "ready", jobEpoch: 1, sealEpoch: 0, revokeEpoch: 0 }
  var builds: str -> Build
  var epoch: int
  var ready: bool
  var jobState: str -> JobState
  var jobFence: str -> int
  var attemptState: str -> AttemptState
  var attemptFence: str -> int
  var externalCharges: str -> int
  var revokedRevs: Set[str]
  var readEpochs: Set[{ rev: str, readEpoch: int }]
  var readEvents: Set[{ rev: str, readEpoch: int, revokeEpoch: int }]
  var heads: str -> str
  var headHistory: List[{ rev: str, fromSnap: str, toSnap: str, promotedEvent: bool }]
  var outbox: Set[str]
  var delivered: Set[str]
  var acked: Set[str]
  var findings: Set[{ snap: str, node: str, partialInfluence: bool }]
  var exposedOutputs: Set[{ snap: str, node: str }]
  var holds: str -> int
  var replicas: str -> ReplicaState
  var maxObservedFence: str -> int
  var prunedSnaps: Set[str]
  var snapOutbox: Set[{ ev: str, snap: str }]

  val Jobs = Set("j1", "j2")
  val Revs = Set("r1", "r2")
  val Snaps = Set("s1", "s2", "s_next")
  val Nodes = Set("n1", "n2")
  val Blobs = Set("b1")
  val Events = Set("e1", "e2", "e3")

  action init = all {
    builds' = Map("r1" -> initialBuild, "r2" -> initialBuild),
    epoch' = 1,
    ready' = true,
    jobState' = Map("j1" -> "ready", "j2" -> "ready"),
    jobFence' = Map("j1" -> 1, "j2" -> 1),
    attemptState' = Map("j1" -> "not_sent", "j2" -> "not_sent"),
    attemptFence' = Map("j1" -> 0, "j2" -> 0),
    externalCharges' = Map("j1" -> 0, "j2" -> 0),
    revokedRevs' = Set(),
    readEpochs' = Set(),
    readEvents' = Set(),
    heads' = Map("r1" -> "s1", "r2" -> "s2"),
    headHistory' = [],
    outbox' = Set(),
    delivered' = Set(),
    acked' = Set(),
    findings' = Set(),
    exposedOutputs' = Set(),
    holds' = Map("b1" -> 0),
    replicas' = Map("b1" -> "held"),
    maxObservedFence' = Map("j1" -> 1, "j2" -> 1),
    prunedSnaps' = Set(),
    snapOutbox' = Set(),
  }

  // The two analysis jobs are submitted at init. Unlike unfinished read
  // jobs they never transfer to a later epoch. See fs.claim in 016.
  pure val analysisEpoch = Map("j1" -> 1, "j2" -> 1)

  action Claim(j: str): bool = all {
    analysisEpoch.get(j) == epoch,
    ready,
    jobState.get(j) == "ready",
    jobState' = jobState.set(j, "leased"),
    jobFence' = jobFence.set(j, jobFence.get(j) + 1),
    maxObservedFence' = maxObservedFence.set(j, jobFence.get(j) + 1),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action Reserve(j: str): bool = all {
    ready,
    jobState.get(j) == "leased",
    attemptState.get(j) == "not_sent",
    attemptState' = attemptState.set(j, "reserved"),
    attemptFence' = attemptFence.set(j, jobFence.get(j)),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action Arm(j: str): bool = all {
    ready,
    jobState.get(j) == "leased",
    attemptState.get(j) == "reserved",
    externalCharges.get(j) == 0,
    attemptState' = attemptState.set(j, "armed"),
    jobState' = jobState.set(j, "reconcile"),
    externalCharges' = externalCharges.set(j, externalCharges.get(j) + 1),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobFence' = jobFence,
    attemptFence' = attemptFence,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  // Reap is strictly forbidden once armed (job moved to reconcile).
  action Reap(j: str): bool = all {
    jobState.get(j) == "leased",
    attemptState.get(j) == "reserved" or attemptState.get(j) == "not_sent",
    jobState' = jobState.set(j, "ready"),
    attemptState' = attemptState.set(j, "not_sent"),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobFence' = jobFence,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action Observe(j: str): bool = all {
    attemptState.get(j) == "armed",
    attemptState' = attemptState.set(j, "received"),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  // Authenticated read permitted only while gate is ready and revision is not revoked.
  action Read(r: str): bool = all {
    ready,
    not(revokedRevs.contains(r)),
    readEpochs' = readEpochs.union(Set({ rev: r, readEpoch: epoch })),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  // Revoking revision r bumps gate epoch and stamps all observed reads of r with revokeEpoch.
  action Revoke(r: str, ev: str): bool = all {
    not(revokedRevs.contains(r)),
    builds' = builds.set(r, { ...builds.get(r), revokeEpoch: epoch + 1 }),
    epoch' = epoch + 1,
    revokedRevs' = revokedRevs.union(Set(r)),
    readEvents' = readEvents.union(
      readEpochs
        .filter(x => x.rev == r)
        .map(x => { rev: x.rev, readEpoch: x.readEpoch, revokeEpoch: epoch + 1 })
    ),
    outbox' = outbox.union(Set(ev)),
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    readEpochs' = readEpochs,
    heads' = heads,
    headHistory' = headHistory,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action Promote(r: str, nextSnap: str, ev: str): bool = all {
    ready,
    not(revokedRevs.contains(r)),
    not(prunedSnaps.contains(nextSnap)),
    heads' = heads.set(r, nextSnap),
    headHistory' = headHistory.append({ rev: r, fromSnap: heads.get(r), toSnap: nextSnap, promotedEvent: true }),
    outbox' = outbox.union(Set(ev)),
    snapOutbox' = snapOutbox.union(Set({ ev: ev, snap: heads.get(r) })),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
  }

  action Hold(b: str): bool = all {
    replicas.get(b) == "held",
    holds' = holds.set(b, holds.get(b) + 1),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action ReleaseHold(b: str): bool = all {
    holds.get(b) > 0,
    holds' = holds.set(b, holds.get(b) - 1),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action ArmRetirement(b: str): bool = all {
    holds.get(b) == 0,
    replicas.get(b) == "held",
    replicas' = replicas.set(b, "retiring"),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action DeliverAndAck(ev: str): bool = all {
    outbox.contains(ev),
    delivered' = delivered.union(Set(ev)),
    acked' = acked.union(Set(ev)),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  // Output exposure is allowed only for snapshots free of partial-influence findings.
  action ExposeOutput(snap: str, node: str): bool = all {
    ready,
    findings.forall(f => not(f.partialInfluence and f.snap == snap)),
    exposedOutputs' = exposedOutputs.union(Set({ snap: snap, node: node })),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action ReportIssue(snap: str, node: str): bool = all {
    findings' = findings.union(Set({ snap: snap, node: node, partialInfluence: true })),
    exposedOutputs' = exposedOutputs.filter(o => o.snap != snap),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  // Safe snapshot compaction (migration 016): never prune head, open findings, or unacked outbox deliveries.
  action CompactSnapshot(s: str): bool = all {
    ready,
    Revs.forall(r => heads.get(r) != s),
    findings.forall(f => f.snap != s),
    snapOutbox.forall(se => se.snap != s or acked.contains(se.ev)),
    prunedSnaps' = prunedSnaps.union(Set(s)),
    builds' = builds,
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    outbox' = outbox,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    snapOutbox' = snapOutbox,
  }

  // 017 serializes these transitions with Revoke on the same global gate.
  action updateBuild(r: str, nextBuild: Build, emitted: Set[str]): bool = all {
    ready,
    builds.get(r).state == "building",
    builds' = builds.set(r, nextBuild),
    outbox' = outbox.union(emitted),
    epoch' = epoch,
    ready' = ready,
    jobState' = jobState,
    jobFence' = jobFence,
    attemptState' = attemptState,
    attemptFence' = attemptFence,
    externalCharges' = externalCharges,
    revokedRevs' = revokedRevs,
    readEpochs' = readEpochs,
    readEvents' = readEvents,
    heads' = heads,
    headHistory' = headHistory,
    delivered' = delivered,
    acked' = acked,
    findings' = findings,
    exposedOutputs' = exposedOutputs,
    holds' = holds,
    replicas' = replicas,
    maxObservedFence' = maxObservedFence,
    prunedSnaps' = prunedSnaps,
    snapOutbox' = snapOutbox,
  }

  action abortRevokedSnapshot(r: str, ev: str): bool = {
    val b = builds.get(r)
    all {
      revokedRevs.contains(r),
      updateBuild(r, { ...b, state: "failed", job: if (b.job == "done") "done" else "failed" }, Set(ev)),
    }
  }

  action transferSnapshotEpoch(r: str): bool = {
    val b = builds.get(r)
    all {
      not(revokedRevs.contains(r)),
      b.jobEpoch < epoch,
      b.job != "done",
      updateBuild(r, { ...b, job: "ready", jobEpoch: epoch }, Set()),
    }
  }

  action advanceReadJob(r: str): bool = {
    val b = builds.get(r)
    all {
      not(revokedRevs.contains(r)),
      b.jobEpoch == epoch,
      b.job == "ready" or b.job == "leased",
      updateBuild(r, { ...b, job: if (b.job == "ready") "leased" else "done" }, Set()),
    }
  }

  // A fresh seal permit can witness parts completed in an earlier epoch.
  action sealSnapshot(r: str, ev: str): bool = {
    val b = builds.get(r)
    all {
      not(revokedRevs.contains(r)),
      b.job == "done",
      updateBuild(r, { ...b, state: "sealed", sealEpoch: epoch }, Set(ev)),
    }
  }

  action progressDocument(r: str): bool = {
    nondet ev = Events.oneOf()
    any {
      advanceReadJob(r), transferSnapshotEpoch(r), abortRevokedSnapshot(r, ev), sealSnapshot(r, ev)
    }
  }

  // Finite projection for TLC. Other actions leave builds, revokedRevs and
  // epoch unchanged. Repeated acknowledgement permits stuttering even with
  // no runnable jobs. Both models use the same document transitions.
  action documentStep = {
    nondet r = Revs.oneOf()
    nondet ev = Events.oneOf()
    any { Revoke(r, ev), progressDocument(r), DeliverAndAck(ev) }
  }

  action step = any {
    documentStep,
    {
      nondet j = Jobs.oneOf()
      any { Claim(j), Reserve(j), Arm(j), Reap(j), Observe(j) }
    },
    {
      nondet r = Revs.oneOf()
      nondet ev = Events.oneOf()
      any { Read(r), Promote(r, "s_next", ev) }
    },
    {
      nondet b = Blobs.oneOf()
      any { Hold(b), ReleaseHold(b), ArmRetirement(b) }
    },
    {
      nondet s = Snaps.oneOf()
      nondet n = Nodes.oneOf()
      any { ExposeOutput(s, n), ReportIssue(s, "*"), CompactSnapshot(s) }
    },
  }

  // ---- 8 Safety Invariants ----

  val NoDoubleExternalCharge: bool =
    Jobs.forall(j =>
      externalCharges.get(j) <= 1 and
      not(attemptState.get(j) == "armed" and jobState.get(j) == "ready")
    )

  val NoReadAfterRevokeEpoch: bool =
    readEvents.forall(ev => ev.readEpoch < ev.revokeEpoch) and
    revokedRevs.forall(r =>
      builds.get(r).jobEpoch < builds.get(r).revokeEpoch and
      builds.get(r).sealEpoch < builds.get(r).revokeEpoch
    )

  val NoSilentHeadSwap: bool =
    headHistory.indices().forall(i => headHistory[i].promotedEvent)

  val NoEventLossBeforeAck: bool =
    outbox.forall(ev => acked.contains(ev) implies delivered.contains(ev))

  val NoLeakageOnPartialInfluence: bool =
    findings.forall(f =>
      f.partialInfluence implies exposedOutputs.forall(o => o.snap != f.snap)
    )

  val HoldAlwaysBlocksDelete: bool =
    Blobs.forall(b =>
      holds.get(b) > 0 implies (replicas.get(b) != "retiring" and replicas.get(b) != "removed")
    )

  val FenceMonotonicity: bool =
    Jobs.forall(j => jobFence.get(j) >= maxObservedFence.get(j))

  val PrunedNeverHeadOrUnacked: bool =
    prunedSnaps.forall(s =>
      Revs.forall(r => heads.get(r) != s) and
      snapOutbox.forall(se => se.snap != s or acked.contains(se.ev))
    )

  run staleClaimTest = init
    .then(Claim("j1"))
    .then(Revoke("r1", "e1"))
    .then(Claim("j2").fail())

  run revokeDuringLeaseTest = init
    .then(advanceReadJob("r1"))
    .then(advanceReadJob("r2"))
    .then(Revoke("r1", "e1"))
    .then(abortRevokedSnapshot("r1", "e2"))
    .then(transferSnapshotEpoch("r2"))
    .expect(builds.get("r1").state == "failed" and builds.get("r2").job == "ready")
    .then(advanceReadJob("r2"))
    .then(advanceReadJob("r2"))
    .then(sealSnapshot("r2", "e3"))
    .expect(builds.get("r2").sealEpoch == 2 and NoReadAfterRevokeEpoch)

  run revokeBeforeSealTest = init
    .then(advanceReadJob("r1"))
    .then(advanceReadJob("r1"))
    .then(advanceReadJob("r2"))
    .then(advanceReadJob("r2"))
    .then(Revoke("r1", "e1"))
    .then(abortRevokedSnapshot("r1", "e2"))
    .expect(builds.get("r1").state == "failed" and builds.get("r1").job == "done" and builds.get("r1").sealEpoch == 0)
    .then(sealSnapshot("r2", "e3"))
    .expect(builds.get("r2").jobEpoch == 1 and builds.get("r2").sealEpoch == 2 and NoReadAfterRevokeEpoch)

  // ---- 3 Liveness Properties ----

  // Two accepted revisions, finite revocations, a ready gate. A continuously
  // enabled build transition for each revision eventually runs. Stale jobs
  // with no transition are NOT assumed to progress by this fairness premise.
  temporal EventualDocumentTermination =
    Revs.forall(r =>
      progressDocument(r).weakFair(Set(builds)) implies
        always(builds.get(r).state == "building" implies
          eventually(builds.get(r).state == "sealed" or builds.get(r).state == "failed"))
    )

  temporal EventualReapPreArm =
    Jobs.forall(j =>
      always((jobState.get(j) == "leased" and attemptState.get(j) == "reserved")
        implies eventually(jobState.get(j) != "leased"))
    )

  temporal EventualEventDelivery =
    Events.forall(ev =>
      always(outbox.contains(ev) implies eventually(delivered.contains(ev) and acked.contains(ev)))
    )
}
