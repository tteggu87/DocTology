---
title: DocTology repository memory
type: meta
status: active
updated: 2026-12-11
---

# Repository memory index

Canonical reading starts at the [documentation portal](../../docs/README.md), [current state](../../docs/CURRENT_STATE.md), and [repository map](../../docs/repo-map/README.md).

This wiki is derived repository memory. It contains no personal corpus and does not override code, tests, `AGENTS.md`, or current docs.

Current structural evidence is indexed from the [documentation portal](../../docs/README.md); this repository keeps the reusable SQLite absorption record canonical under `docs/evidence/` rather than duplicating it as an ignored local analysis page.

Current decision memory includes  [LLM Wiki loop runtime ownership](../decisions/loop-runtime-ownership.md), backed by [ADR-0001](../../docs/adr/ADR-0001-loop-runtime-ownership.md).

Current Studio ownership is [ADR-0004](../../docs/adr/ADR-0004-studio-runtime-separation.md): repository `runtime/` and `dashboard/` own the approved application layout, while the three skills remain reusable. Verification is pending.

## 핵심 개념 (Concepts)

- 2026-12-11: [LangGraph 오케스트레이션과 Wiki Query 아키텍처](../concepts/langgraph-and-wiki-query.md) — Wiki Query 코어(`UnifiedRetrieval` + `rank_sleek_v3`), Studio v2 LangGraph 3종 그래프(`WikiChatGraph`·`WikiIngestGraph`·`WikiLintGraph`), 외부 에이전트용 `llm-wiki-query` 스킬 간의 3층 역할 분리·호출 흐름·설계 경계 정리.

- 2026-12-11: [Studio v2 WikiIngestGraph v2 업그레이드 설계안](../analyses/2026-12-11-studio-v2-ingest-graph-v2-design.md) — 기존 위키 페이지 안전 병합(`base_target_hashes` 낙관적 락), `wiki/_meta/{index,log,ingest_reports}` 자동 동기화, `revise` 피드백 루프, 비차단 인덱스 갱신 3단계 로드맵.

## 외부 기술 조사 노트

- 2026-11-28: [DRAM 하이브리드 본딩 기술 조사](../sources/2026-11-28-dram-hybrid-bonding.md) — HBM, Cell-Peri 분리, W2W/D2W, 공정·수율·장비 및 로드맵. 대화 기반의 비정본 참고 노트이며 외부 원문 재검증은 별도 과제다.

## Wiki Studio 작업 이어받기

[대시보드 배경·설계 이유·구현·검증 범위·다음 판단](../decisions/local-wiki-studio.md)부터
읽고, 연결된 ADR과 검증 기록을 확인한다. 대화·감시·병렬 준비·폴더 선택·검색 관측·리팩토링을 무엇을·어떻게·왜 했는지와 재발 방지 원칙을 정리했다. 현재 프로젝트 문서 읽기 모드와 별도 LLM Wiki의 원문 작업 모드를 구분한다.
