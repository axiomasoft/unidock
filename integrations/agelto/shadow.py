"""Opt-in Agelto comparison, no XML access, publication, correction or training.

The two historical mappings are distinct from a saved line total. All source
references below are relative to the D18 record's member, expressed as absolute
XML paths and attributes. An absent value never means zero.
"""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, localcontext, ROUND_DOWN, ROUND_HALF_UP
import re


METHOD = "agelto-gsfx-shadow/1"
CENT = Decimal(".01")
STEP = Decimal("1e-10")
POSITION = r"/Document\[1\]/Chapters\[1\]/Chapter\[[1-9][0-9]*\]/Position\[[1-9][0-9]*\]"
RESOURCE = r"Resources\[[1-9][0-9]*\]/(Mat|Mch|Equipment|Work|Tzr|Tzm)\[[1-9][0-9]*\]"


@dataclass(frozen=True)
class Evidence:
    value: Decimal | str
    sources: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Comparison:
    address: dict
    member: int
    path: str
    fields: dict[str, Evidence]
    profile: str
    checks: dict[str, bool]
    omitted_resources: tuple[str, ...]
    method: str = METHOD


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def number(raw):
    # Closed decimal grammar. This profile never executes Quantity@Fx.
    require(isinstance(raw, str) and len(raw) <= 32 and
            re.fullmatch(r"[+-]?(?:[0-9]+(?:[.,][0-9]+)?|[.,][0-9]+)(?:[Ee][+-]?[0-9]{1,2})?", raw.strip()), "unsupported decimal")
    exponent = raw.lower().partition("e")[2]
    require(not exponent or abs(int(exponent)) <= 50, "exponent limit")
    return Decimal(raw.strip().replace(",", "."))


def money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def price(path, attributes):
    # GsfxXmlParser::priceValue. ZM is not a fourth additive component.
    present = {k for k, v in attributes.items() if v.strip()}
    for key in ("Value", "PZ"):
        if key in present:
            return Evidence(number(attributes[key]), ((path, key),))
    parts = [k for k in ("OZ", "EM", "MT") if k in present]
    require(parts, "unsupported price")
    value = sum(number(attributes[k]) for k in parts)
    if parts != ["MT"]:
        combined = sum((number(attributes[k]) for k in parts if k != "MT"), Decimal(0))
        value = money((combined.quantize(STEP, rounding=ROUND_DOWN) +
                       (number(attributes["MT"]) if "MT" in parts else 0)).quantize(STEP, rounding=ROUND_DOWN))
    return Evidence(value, tuple((path, key) for key in parts))


def direct(nodes, name):
    hits = [entry for rel, entry in nodes.items() if re.fullmatch(name + r"\[[1-9][0-9]*\]", rel)]
    require(len(hits) <= 1, "duplicate price or total")
    return hits[0] if hits else None


def profiles(nodes, fields):
    current = direct(nodes, "PriceCurr")
    total = direct(nodes, "Total")
    if current:
        p = price(*current)
        fields["legacy"] = p
        fields["native"] = Evidence(money(p.value), p.sources)
        return "position", ()
    if total and "Total" in total[1]:
        fields["native"] = Evidence(money(number(total[1]["Total"])), ((total[0], "Total"),))
        return "summary", ()
    if direct(nodes, "PriceBase"):
        return "base_only", ()
    terms, sources, omitted = [], [], []
    rates = defaultdict(list)
    for rel, entry in nodes.items():
        parent, _, tag = rel.rpartition("/")
        if parent and re.fullmatch(r"PriceCurr\[[1-9][0-9]*\]", tag):
            rates[parent].append(entry)
    for rel, (path, attrs) in nodes.items():
        resource = re.fullmatch(RESOURCE, rel)
        if not resource or resource[1] == "Work":
            continue
        require(len(rates[rel]) <= 1, "duplicate resource price")
        rate = next(iter(rates[rel]), None)
        if not rate or not attrs.get("Quantity"):
            omitted.append(path)
            continue
        unit = price(*rate)
        sources.extend(((path, "Quantity"), *unit.sources))
        terms.append(number(attrs["Quantity"]) * unit.value)
    if not terms:
        return "unresolved", tuple(omitted)
    # GoldRowExtractor truncates products and the sum. Native keeps the
    # product precision and rounds the final sum half away from zero.
    subtotal = sum(x.quantize(STEP, rounding=ROUND_DOWN) for x in terms)
    fields["legacy"] = Evidence(subtotal.quantize(CENT, rounding=ROUND_DOWN), tuple(sources))
    fields["native"] = Evidence(money(sum(terms)), tuple(sources))
    return "resources", tuple(omitted)


def reconcile(nodes, fields, profile):
    checks = {}
    if "legacy" in fields and "native" in fields:
        checks["same_rounding"] = fields["legacy"].value == fields["native"].value
    for rel, (path, attrs) in nodes.items():
        if not re.fullmatch(r"Itog\[[1-9][0-9]*\]/ItogRes\[[1-9][0-9]*\]/Itog\[[1-9][0-9]*\]/Itog\[[1-9][0-9]*\]", rel):
            continue
        key = attrs.get("DataType")
        if key in ("OT", "OTM", "EM", "MAT", "TotalPos", "Nacl", "Plan", "TotalWithNP") and "TotalCurr" in attrs:
            require(key not in fields, "ambiguous saved amount")
            fields[key] = Evidence(number(attrs["TotalCurr"]), ((path, "TotalCurr"), (path, "DataType")))
    if "TotalWithNP" not in fields:
        return checks
    actual = fields["TotalWithNP"].value
    if "legacy" in fields:
        checks["same_as_legacy"] = fields["legacy"].value == actual
    if profile == "position" and "quantity" in fields:
        amount = fields["legacy"]
        qty = fields["quantity"]
        fields["extended"] = Evidence(money(qty.value * amount.value), qty.sources + amount.sources)
        checks["extended"] = actual == fields["extended"].value
    if {"OT", "TotalPos", "Nacl", "Plan"} <= fields.keys():
        components = [fields[k] for k in ("OT", "OTM", "EM", "MAT") if k in fields]
        checks["components"] = sum(x.value for x in components) == fields["TotalPos"].value
        checks["overheads"] = sum(fields[k].value for k in ("TotalPos", "Nacl", "Plan")) == actual
    return checks


def compare(item):
    """Pure comparison. The caller must authorize the snapshot for every use."""
    address, row = item["address"], item["value"]
    require(address["v"] == 1 and row.get("tag") == "Position" and "nodes_v1" in row, "unsupported snapshot")
    require(address["part"] == f"part{row['member'] + 1}" and
            address["ref"] == f"{address['part']}-row{row['row']}" and
            address["selector"] == {"kind": "record", "path": [str(row["row"])]}, "record mismatch")
    root, attrs = row["path"], row["attributes"]
    require(re.fullmatch(POSITION, root), "position path")
    fields, nodes = {}, {}
    for key, name in (("Number", "source_position_number"), ("Caption", "name"), ("Units", "unit")):
        if key in attrs:
            fields[name] = Evidence(attrs[key], ((root, key),))
    if "Caption" in row["chapter_attributes"]:
        parent = root.rsplit("/", 1)[0]
        fields["header"] = Evidence(row["chapter_attributes"]["Caption"], ((parent, "Caption"),))
    quantity = (root, "Quantity", attrs.get("Quantity"))
    for i, node in enumerate(row["quantities"], 1):
        require(node["path"] == f"{root}/Quantity[{i}]", "quantity path")
        if "Result" in node["attributes"]:
            quantity = node["path"], "Result", node["attributes"]["Result"]
    if quantity[2]:
        fields["quantity"] = Evidence(number(quantity[2]), (quantity[:2],))
    for node in row["nodes_v1"]:
        path = node["path"]
        rel = path.removeprefix(root + "/")
        require(path != rel and rel not in nodes and re.fullmatch(r"[A-Za-z][A-Za-z0-9]*\[[1-9][0-9]*\]"
                r"(?:/[A-Za-z][A-Za-z0-9]*\[[1-9][0-9]*\])*", rel), "foreign or repeated node")
        nodes[rel] = path, node["attributes"]
    with localcontext() as ctx:
        # 32 characters per factor, up to ±50 exponent, plus the
        # bounded number of terms in one D18 record.
        ctx.prec = 352
        profile, omitted = profiles(nodes, fields)
        checks = reconcile(nodes, fields, profile)
    return Comparison(address, row["member"], root, fields, profile, checks, omitted)


def shadow(read, receipt, address, *, enabled=False):
    """One exact host.read via an injected D18 client. No fallback on denial."""
    if enabled is not True:
        return None
    require(receipt["state"] == "accepted" and receipt["rev"] == address["rev"], "foreign revision")
    result = read(receipt, {"address": address})
    require(result["state"] == "item" and result["item"]["address"] == address and
            all(result[k] == address[k] for k in ("rev", "snap", "space")), "point read mismatch")
    return compare(result["item"])


class ShadowQueue:
    """In-memory shadow comparison queue (disabled by default; never publishes to legacy)."""

    def __init__(self, *, enabled=False):
        self.enabled = bool(enabled)
        self._jobs = {}
        self.outcomes = {}

    def enqueue(self, delivery_key, receipt, address, occurrence_chain=()):
        """Idempotently enqueue one shadow comparison keyed by delivery_key."""
        require(isinstance(delivery_key, str) and delivery_key, "delivery key")
        chain = tuple(occurrence_chain)
        if delivery_key in self._jobs:
            existing = self._jobs[delivery_key]
            if (existing["receipt"], existing["address"], existing["chain"]) != (receipt, address, chain):
                self.outcomes[delivery_key] = dict(state="conflict", result=None)
                return "conflict"
            return "duplicate"
        self._jobs[delivery_key] = dict(receipt=receipt, address=address, chain=chain)
        return "enqueued"

    def rollback(self):
        """Immediately halt future shadow reads without touching legacy publication."""
        self.enabled = False

    def process(self, read, authorize, status_check=None):
        """Drain pending shadow jobs with per-chain authorization and lost-response reconciliation."""
        for key, job in list(self._jobs.items()):
            if key in self.outcomes:
                continue
            if not self.enabled:
                self.outcomes[key] = dict(state="skipped_disabled", result=None)
                continue
            if not authorize(job["chain"]):
                self.outcomes[key] = dict(state="denied", result=None)
                continue
            if status_check is not None:
                prior = status_check(key)
                if prior == "accepted_reconciled":
                    self.outcomes[key] = dict(state="reconciled", result=None)
                    continue
                if prior == "conflict":
                    self.outcomes[key] = dict(state="conflict", result=None)
                    continue
            try:
                comp = shadow(read, job["receipt"], job["address"], enabled=True)
            except (TimeoutError, ConnectionError):
                self.outcomes[key] = dict(state="unknown_pending_reconcile", result=None)
                continue
            self.outcomes[key] = dict(state="compared", result=comp)
        return dict(self.outcomes)
