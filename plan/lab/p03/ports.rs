// Проверка формы публичного API без зависимостей. Без реализации и подключения к сервисам.
#![allow(dead_code)]
use std::{
    io::{Read, Seek},
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};
pub type Id = String;
pub type Hash = [u8; 32];
pub type Result<T> = std::result::Result<T, Fault>;
pub struct Context<'a> {
    pub deadline: Instant,
    pub stop: &'a AtomicBool,
    pub limits: Limits,
    pub trace: Id,
}
pub struct Limits {
    pub bytes: u64,
    pub expanded: u64,
    pub records: u64,
    pub depth: u16,
    pub rss: u64,
    pub wall: Duration,
}
pub enum Fault {
    Denied,
    Unsupported(Id),
    BadSchema,
    Conflict,
    Stale,
    Corrupt,
    Limit(Id),
    Cancelled,
    LostLease,
    Busy(Duration),
    Storage,
    Unavailable,
    UnknownCommit(Id),
    NeedsReview(Id),
}
pub struct ExternalRef {
    pub kind: Id,
    pub object_key: Id,
    pub version_key: Id,
    pub occurrence: Id,
}
pub struct OriginStep {
    pub kind: Id,
    pub id: Id,
    pub version: Id,
    pub ordinal: u32,
    pub inventory: Id,
}
pub struct HostCommand {
    pub delivery_key: Id,
    pub external: ExternalRef,
    pub version_no: u64,
    pub origin: Vec<OriginStep>,
    pub acl: Id,
    pub bytes: u64,
    pub sha: Hash,
}
pub struct BoundSource {
    space: Id,
    source: Id,
    peer: Id,
}
pub struct Accepted {
    pub doc: Id,
    pub rev: Id,
    pub request_sha: Hash,
    pub replica_alive: bool,
}
pub trait Catalog {
    fn receive_bound(
        &self,
        permit: Permit,
        checked_copy: Pinned,
        command: &HostCommand,
        source: &BoundSource,
    ) -> Result<Accepted>;
}
pub struct SourceSpec {
    pub origin: Id,
    pub key: Id,
    pub expected: Option<(Hash, u64)>,
    pub handle: Id,
}
pub struct Stream<'a> {
    pub bytes: Box<dyn Read + Send + 'a>,
    pub revision_hint: Option<Id>,
    pub proof: Hash,
}
pub trait Source {
    fn open<'a>(&'a self, c: &Context<'_>, s: &SourceSpec) -> Result<Stream<'a>>;
}
pub struct Pinned {
    pub store: Id,
    pub object: Id,
    pub version: Id,
    pub sha: Hash,
    pub len: u64,
    pub retention: Id,
}
pub trait ReadSeek: Read + Seek {}
impl<T: Read + Seek> ReadSeek for T {}
pub trait OriginalStore {
    fn stage(&self, c: &Context<'_>, s: Stream<'_>, key: &Id) -> Result<Pinned>;
    fn verify(&self, c: &Context<'_>, p: &Pinned) -> Result<Hash>;
    fn open(&self, c: &Context<'_>, p: &Pinned) -> Result<Box<dyn ReadSeek + Send>>;
}
pub struct Address {
    pub space: Id,
    pub rev: Id,
    pub snap: Id,
    pub part: Id,
    pub anchor: Id,
    pub selector: Selector,
}
pub enum Selector {
    Cell(u32, u16),
    Page(u32, Id, Hash, Vec<[i64; 2]>),
    Member(u32),
    Bytes(u64, u64),
    Extension(Id, Vec<Id>),
}
pub enum Cache {
    Absent,
    Empty,
    Present(String),
    Invalid(String),
    Error(String),
    EmptyString,
}
pub enum SheetVisibility {
    Visible,
    Hidden,
    VeryHidden,
}
pub struct Visibility {
    pub sheet: SheetVisibility,
    pub row: bool,
    pub col: bool,
}
pub struct Cell {
    pub cell_type: Id,
    pub style: Option<u32>,
    pub master_cell: Option<Id>,
    pub master_anchor: Option<Id>,
    pub visibility: Visibility,
    pub sst_index: Option<u64>,
    pub merge_origin: Option<Id>,
    pub at: Address,
    pub raw: Id,
    pub formula: Option<String>,
    pub attrs: Vec<(String, String)>,
    pub cache: Cache,
}
pub struct Frame {
    pub schema: Hash,
    pub bytes: Vec<u8>,
}
pub struct Lease {
    pub job: Id,
    pub owner: Id,
    pub fence: i64,
    pub epoch: i64,
}
pub enum Yield {
    Part(Frame),
    Block(Frame, Box<dyn Read + Send>),
    Gap(Frame),
    End(Hash),
}
pub struct ProbeInput(pub Frame);
pub struct ProbeResult(pub Frame);
pub trait Reader {
    fn descriptor(&self) -> Frame;
    fn probe(
        &self,
        c: &Context<'_>,
        evidence: &ProbeInput,
        staged: &mut dyn ReadSeek,
    ) -> Result<ProbeResult>;
    fn manifest(&self) -> Frame;
    fn visit(
        &self,
        c: &Context<'_>,
        input: &mut dyn ReadSeek,
        resume: Option<&Frame>,
        emit: &mut dyn FnMut(Yield) -> Result<()>,
    ) -> Result<Hash>;
}
pub enum Action {
    Inventory,
    Read,
    Original,
    Index,
    Analyze,
    Export(Id),
    Publish,
    Audit,
    Revoke,
}
pub struct VerifiedHostGrant {
    proof: Hash,
    nonce: Id,
    watermark: Id,
    attempt: Id,
    operation: Id,
    slot: Option<u16>,
    expires: Instant,
}
pub struct Permit {
    // Только core. Для arm и каждого шага передачи D18 обязательно свежее доказательство.
    host_grant_token: Option<VerifiedHostGrant>,
    epoch: i64,
    bundle: Hash,
    expires: Instant,
    action: Action,
    actor: Id,
}
pub trait PolicyGate {
    fn require(
        &self,
        c: &Context<'_>,
        actor: &Id,
        action: Action,
        inputs: &[Address],
        bundle: Hash,
    ) -> Result<Permit>;
}
pub trait BlockStore {
    fn commit(
        &self,
        c: &Context<'_>,
        l: &Lease,
        p: &Permit,
        head: Frame,
        data: &mut dyn Read,
    ) -> Result<Id>;
    fn read(&self, c: &Context<'_>, p: &Permit, a: &Address) -> Result<Frame>;
    fn seal(&self, c: &Context<'_>, p: &Permit, snap: &Id, proof: Hash) -> Result<Id>;
}
pub struct Ticket {
    pub attempt: Id,
    pub key: Id,
    pub remote: Option<Id>,
    pub connection: Id,
}
#[derive(Copy, Clone)]
pub enum PayloadKind {
    OriginalPinned,
    DerivedPixels,
    DerivedGrid,
    DerivedText,
}
#[derive(Copy, Clone)]
pub struct GrantScope {
    pub whole_allowed: bool,
    pub attachments_allowed: bool,
    pub grant_box: Option<[i64; 4]>,
    pub proof: Hash,
}
impl GrantScope {
    fn check(self, kind: PayloadKind, crop: Option<[i64; 4]>) -> Result<()> {
        let allowed = match (kind, crop) {
            (PayloadKind::OriginalPinned, None) => self.whole_allowed && self.attachments_allowed,
            (PayloadKind::DerivedPixels, Some([x, y, r, b])) => self
                .grant_box
                .is_some_and(|[l, t, u, v]| l <= x && x < r && r <= u && t <= y && y < b && b <= v),
            (PayloadKind::DerivedText | PayloadKind::DerivedGrid, None) => true,
            _ => false,
        };
        if allowed { Ok(()) } else { Err(Fault::Denied) }
    }
}
pub struct Asset {
    source: Pinned,
    grant_scope: GrantScope,
    kind: PayloadKind,
}
impl Asset {
    fn checked(
        source: Pinned,
        scope: GrantScope,
        kind: PayloadKind,
        crop: Option<[i64; 4]>,
    ) -> Result<Self> {
        scope.check(kind, crop)?;
        Ok(Self {
            source,
            grant_scope: scope,
            kind,
        })
    }
}
pub struct Authorized {
    permit: Permit,
    ticket: Ticket,
    packet: Frame,
    assets: Vec<Asset>,
    cap: u128,
    unit: Id,
}
impl Authorized {
    pub fn packet(&self) -> (&Ticket, &Frame, &[Asset], u128, &str) {
        (
            &self.ticket,
            &self.packet,
            &self.assets,
            self.cap,
            &self.unit,
        )
    }
}
pub enum Step {
    Upload(u16),
    Call,
    Cleanup(u16),
}
pub struct StepPermit {
    attempt: Id,
    step: Step,
    permit: Permit,
    journal_proof: Hash,
    until: Instant,
}
pub trait StepJournal {
    fn before(&mut self, c: &Context<'_>, t: &Ticket, step: Step, sha: Hash) -> Result<StepPermit>;
    fn observed(&mut self, c: &Context<'_>, p: StepPermit, receipt: Frame) -> Result<()>;
}
pub enum Dispatch {
    NotSent(Hash),
    Accepted(Ticket),
    Finished(Frame, Option<Id>),
    Unknown(Ticket, Id),
}
pub enum Observation {
    Pending,
    Absent,
    Terminal(Frame, Option<Id>),
    Ambiguous,
}
pub enum Cancel {
    Refused,
    Requested,
    Stopped(Hash),
    Unknown,
}
pub trait Executor {
    fn capabilities(&self, c: &Context<'_>) -> Result<Frame>;
    fn submit(&self, c: &Context<'_>, once: Authorized, log: &mut dyn StepJournal) -> Dispatch;
    fn inspect(&self, c: &Context<'_>, t: &Ticket) -> Result<Observation>;
    fn cancel(&self, c: &Context<'_>, t: &Ticket) -> Result<Cancel>;
}
pub trait ReceiptStore {
    fn reserve(&self, c: &Context<'_>, l: &Lease, spec: &Frame, p: &Permit) -> Result<Ticket>;
    fn arm(&self, c: &Context<'_>, l: &Lease, p: Permit, t: Ticket) -> Result<Authorized>;
    fn record(&self, c: &Context<'_>, id: &Id, d: Dispatch) -> Result<Hash>;
    fn abandon(&self, c: &Context<'_>, id: &Id, reason: &Id, proof: Hash) -> Result<()>;
    fn adjust(&self, c: &Context<'_>, id: &Id, delta: i128, proof: Hash) -> Result<()>;
    fn settle(&self, c: &Context<'_>, id: &Id, amount: Option<u128>, proof: Hash) -> Result<()>;
}
pub trait Processor {
    fn describe(&self) -> Frame;
    fn plan(
        &self,
        c: &Context<'_>,
        chunk: &Frame,
        emit: &mut dyn FnMut(Frame) -> Result<()>,
    ) -> Result<()>;
    fn check(&self, c: &Context<'_>, task: &Frame, reply: &Frame) -> Result<Frame>;
}
pub trait Consumer {
    fn apply_once(&self, c: &Context<'_>, event: &Frame, p: &Permit) -> Result<Frame>;
}
pub trait Library {
    fn host_ingest(
        &self,
        ctx: &Context<'_>,
        src: &BoundSource,
        cmd: HostCommand,
        data: &mut dyn Read,
    ) -> Result<Accepted>;
    fn host_status(
        &self,
        ctx: &Context<'_>,
        src: &BoundSource,
        cmd: &HostCommand,
    ) -> Result<Option<Accepted>>;
    fn resolve_external(
        &self,
        ctx: &Context<'_>,
        src: &BoundSource,
        key: &ExternalRef,
    ) -> Result<(Id, Id)>;
    fn origin_of(
        &self,
        ctx: &Context<'_>,
        src: &BoundSource,
        rev: &Id,
    ) -> Result<(ExternalRef, Vec<OriginStep>)>;

    fn request(
        &self,
        c: &Context<'_>,
        envelope: Frame,
        input: Option<&mut dyn Read>,
        output: &mut dyn FnMut(Frame) -> Result<()>,
    ) -> Result<Frame>;
}
pub fn object_safety(
    _: &dyn Source,
    _: &dyn Reader,
    _: &dyn Provider,
    _: &dyn Processor,
    _: &dyn Consumer,
) {
}

// Адаптер заранее выбирает проверенный маршрут, без загрузки и без создания попытки.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Route {
    Native,
    Grid,
    Text,
    Pixels,
}
#[derive(Debug, PartialEq, Eq)]
pub enum Preparation {
    Ready(Route, Hash),
    Need(Route),
    Gap(&'static str),
}
pub struct Request {
    pub bytes: u64,
    pub grant_scope: GrantScope,
    pub crop_box: Option<[i64; 4]>,
    pub needs_pixels: bool,
    pub exact_grid: bool,
    pub text_ready: bool,
    pub rows: u64,
    pub cells_ready: bool,
    pub pixels_ready: bool,
    pub profile: Hash,
}
pub struct Capabilities {
    pub pinned: Hash,
    pub native: bool,
    pub native_pixels: bool,
    pub native_exact_grid: bool,
    pub row_limit: Option<u64>,
    pub can_image: bool,
    pub can_text: bool,
    pub max_bytes: u64,
}
pub trait Provider: Executor {
    fn prepare(
        &self,
        ctx: &Context<'_>,
        request: &Request,
        allowed: &Capabilities,
    ) -> Result<Preparation>;
}
// Минимальная различающая модель выбора одного предмета. Каждый следующий вариант проверяется заново.
pub fn route(q: &Request, c: &Capabilities) -> Preparation {
    use {Preparation::*, Route::*};
    if q.profile != c.pinned {
        return Gap("uncertified");
    }
    if q.bytes > c.max_bytes {
        return Gap("split_required");
    }
    if q.grant_scope.whole_allowed
        && q.grant_scope.attachments_allowed
        && c.native
        && (!q.needs_pixels || c.native_pixels)
        && (!q.exact_grid || (c.native_exact_grid && c.row_limit.is_some_and(|n| q.rows <= n)))
    {
        return Ready(Native, c.pinned);
    }
    if q.needs_pixels && q.exact_grid {
        return Gap("plan_two_layers");
    }
    if q.needs_pixels {
        if q.grant_scope
            .check(PayloadKind::DerivedPixels, q.crop_box)
            .is_err()
        {
            return Gap("outside_grant");
        }
        if !c.can_image {
            return Gap("no_image");
        }
        return if q.pixels_ready {
            Ready(Pixels, c.pinned)
        } else {
            Need(Pixels)
        };
    }
    if !c.can_text {
        return Gap("no_text");
    }
    if q.exact_grid && !q.cells_ready {
        return Need(Grid);
    }
    if q.exact_grid {
        return Ready(Grid, c.pinned);
    }
    if q.text_ready {
        Ready(Text, c.pinned)
    } else {
        Need(Text)
    }
}
#[test]
fn capability_boundary() {
    use {Preparation::*, Route::*};
    let mut q = Request {
        text_ready: false,
        bytes: 42,
        grant_scope: GrantScope {
            whole_allowed: true,
            attachments_allowed: true,
            grant_box: Some([0, 0, 100, 100]),
            proof: [1; 32],
        },
        crop_box: Some([0, 0, 100, 100]),
        needs_pixels: false,
        exact_grid: true,
        rows: 1001,
        cells_ready: false,
        pixels_ready: false,
        profile: [0; 32],
    };
    let mut c = Capabilities {
        pinned: q.profile,
        native: true,
        native_pixels: true,
        native_exact_grid: false,
        row_limit: Some(1000),
        can_image: false,
        can_text: true,
        max_bytes: 50,
    };
    assert_eq!(route(&q, &c), Need(Grid));
    q.cells_ready = true;
    assert_eq!(route(&q, &c), Ready(Grid, q.profile));
    c.native_exact_grid = true;
    assert_eq!(route(&q, &c), Ready(Grid, q.profile));
    q.rows = 1000;
    assert_eq!(route(&q, &c), Ready(Native, q.profile));
    q.needs_pixels = true;
    q.exact_grid = false;
    q.grant_scope.whole_allowed = false;
    assert_eq!(route(&q, &c), Gap("no_image"));
    c.can_image = true;
    assert_eq!(route(&q, &c), Need(Pixels));
    q.pixels_ready = true;
    assert_eq!(route(&q, &c), Ready(Pixels, q.profile));
    q.bytes = 51;
    assert_eq!(route(&q, &c), Gap("split_required"));
    q.profile = [1; 32];
    assert_eq!(route(&q, &c), Gap("uncertified"));
}

#[test]
fn disclosure() {
    let scope = GrantScope {
        whole_allowed: false,
        attachments_allowed: false,
        grant_box: Some([0, 0, 100, 100]),
        proof: [1; 32],
    };
    assert!(scope.check(PayloadKind::OriginalPinned, None).is_err());
    for n in [32, 180] {
        assert!(
            scope
                .check(PayloadKind::DerivedPixels, Some([0, 0, 100 + n, 100]))
                .is_err()
        );
    }
}
