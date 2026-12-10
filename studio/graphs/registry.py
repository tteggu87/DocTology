"""Plugin-style graph registry for Studio v2 workflows."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class GraphSpec:
    id: str
    title: str
    description: str
    allowed_modes: tuple[str, ...]
    writes_wiki: bool
    runner_factory: Callable[..., Any]

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "allowedModes": list(self.allowed_modes),
            "writesWiki": self.writes_wiki,
        }


class GraphRegistry:
    """Registry allowing new LangGraph/step workflows to plug into Studio v2."""

    def __init__(self) -> None:
        self._specs: dict[str, GraphSpec] = {}

    def register(self, spec: GraphSpec) -> None:
        if not spec.id or spec.id in self._specs:
            raise ValueError(f"Invalid or duplicate graph id: {spec.id!r}")
        self._specs[spec.id] = spec

    def get(self, graph_id: str) -> GraphSpec:
        if graph_id not in self._specs:
            raise KeyError(f"Unknown graph id: {graph_id!r}")
        return self._specs[graph_id]

    def list_specs(self, *, mode: str | None = None) -> list[dict[str, Any]]:
        items = []
        for spec in self._specs.values():
            if mode is not None and mode not in spec.allowed_modes:
                continue
            items.append(spec.to_public_dict())
        return items

    @classmethod
    def default(
        cls,
        chat_factory: Callable[..., Any],
        ingest_factory: Callable[..., Any] | None = None,
        lint_factory: Callable[..., Any] | None = None,
    ) -> "GraphRegistry":
        registry = cls()
        registry.register(
            GraphSpec(
                id="wiki_chat",
                title="위키 Q&A",
                description="하이브리드 읽기 전용 검색 및 인용 해시 검증 대화 그래프",
                allowed_modes=("wiki", "project"),
                writes_wiki=False,
                runner_factory=chat_factory,
            )
        )
        if ingest_factory is not None:
            registry.register(
                GraphSpec(
                    id="wiki_ingest",
                    title="위키 인제스트",
                    description="단위 분할·병렬 드래프트·사람 검토(interrupt)·순수 파이썬 게이트 검증 위키 반영 그래프",
                    allowed_modes=("wiki",),
                    writes_wiki=True,
                    runner_factory=ingest_factory,
                )
            )
        if lint_factory is not None:
            registry.register(
                GraphSpec(
                    id="wiki_lint",
                    title="위키 건강 점검",
                    description="깨진 링크·고아 문서·색인 누락·변경 원문을 점검하는 읽기 전용 감사 그래프",
                    allowed_modes=("wiki", "project"),
                    writes_wiki=False,
                    runner_factory=lint_factory,
                )
            )
        return registry
