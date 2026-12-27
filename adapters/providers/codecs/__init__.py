"""Pluggable wire codec registry for HTTP VLM and CLI provider protocols."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, runtime_checkable

from adapters.providers.codecs.anthropic import Anthropic
from adapters.providers.codecs.cli import Agy, Codex, Hub
from adapters.providers.codecs.gemini import Gemini
from adapters.providers.codecs.openai import Compatible, Responses


@runtime_checkable
class WireCodec(Protocol):
    """Protocol implemented by all wire codecs (OpenAI, Anthropic, Gemini, CLI, Hub)."""

    codec_id: str
    path: str

    def prepare(self, model: str, packet: Any, files: Sequence[str] = ()) -> dict[str, Any]: ...

    def parse(self, body: dict[str, Any]) -> Any: ...


class CodecRegistry:
    """Explicit registry mapping codec_id -> WireCodec; rejects silent overwrites."""

    def __init__(self) -> None:
        self._codecs: dict[str, WireCodec] = {}

    def register(self, codec: WireCodec, *, codec_id: str | None = None, replace: bool = False) -> None:
        cid = (codec_id if codec_id is not None else getattr(codec, "codec_id", "")).strip()
        if not cid:
            raise ValueError("empty_codec_id")
        if cid in self._codecs and not replace:
            raise ValueError(f"duplicate_codec_id:{cid}")
        self._codecs[cid] = codec

    def get(self, codec_id: str) -> WireCodec:
        if codec_id not in self._codecs:
            raise KeyError(f"unregistered_codec:{codec_id}")
        return self._codecs[codec_id]

    def list_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._codecs))

    def as_dict(self) -> dict[str, WireCodec]:
        return dict(self._codecs)


def default_codec_registry() -> CodecRegistry:
    """Return the built-in wire codec registry (OpenAI, Anthropic, Gemini, CLI, Hub)."""
    reg = CodecRegistry()
    reg.register(Responses(), codec_id="responses")
    reg.register(Compatible(), codec_id="compatible")
    reg.register(Anthropic(), codec_id="anthropic")
    reg.register(Gemini(), codec_id="gemini")
    reg.register(Codex(), codec_id="codex")
    reg.register(Agy(), codec_id="agy")
    reg.register(Hub(), codec_id="hub-codex")
    reg.register(Hub(), codec_id="hub-agy")
    return reg


CHANNELS: dict[str, WireCodec] = default_codec_registry().as_dict()

__all__ = [
    "CHANNELS",
    "Agy",
    "Anthropic",
    "CodecRegistry",
    "Codex",
    "Compatible",
    "Gemini",
    "Hub",
    "Responses",
    "WireCodec",
    "default_codec_registry",
]
