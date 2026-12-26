"""Layer-0 OCR contract dataclasses and wire codec (zero imports from other adapters.ocr.*)."""

from adapters.ocr.contracts.assembly import (
    AssembledBlock,
    AssembledCell,
    AssembledPage,
    AssembledTable,
)
from adapters.ocr.contracts.cascade import CascadePolicy, CascadeScheme
from adapters.ocr.contracts.grid import (
    GateVerdict,
    GridProposal,
    Segment,
    StageTrace,
    TableGrid,
)
from adapters.ocr.contracts.page import (
    PageGeometryContext,
    PageObservationResult,
    SealCandidate,
)
from adapters.ocr.contracts.readings import (
    ArbitratedReading,
    CellCleanResult,
    CtcStats,
    ReadingCandidate,
    VerificationReceipt,
)
from adapters.ocr.contracts.wire import (
    OBSERVATION_KINDS_V1,
    OBSERVATION_KINDS_V2,
    WORD_BACKED_PROFILES,
    ObservationWireCodec,
)

__all__ = [
    "ArbitratedReading",
    "AssembledBlock",
    "AssembledCell",
    "AssembledPage",
    "AssembledTable",
    "CascadePolicy",
    "CascadeScheme",
    "CellCleanResult",
    "CtcStats",
    "GateVerdict",
    "GridProposal",
    "OBSERVATION_KINDS_V1",
    "OBSERVATION_KINDS_V2",
    "ObservationWireCodec",
    "PageGeometryContext",
    "PageObservationResult",
    "ReadingCandidate",
    "SealCandidate",
    "Segment",
    "StageTrace",
    "TableGrid",
    "VerificationReceipt",
    "WORD_BACKED_PROFILES",
]
