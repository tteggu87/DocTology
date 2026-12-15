---
status: Active
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Studio v2 문서 대화 LangGraph 진행 및 검색 채널 소요 시간 시각화

## 목표

Studio v2 문서 대화(`WikiChatGraph`)가 답변을 준비하는 동안 내부 5노드 LangGraph의 진행 상태, 단계별·검색 채널별 결과와 소요 시간(`ms`/`s`), 실시간 문서 읽기 및 LLM 대기(첫 토큰 지연·429/페이싱 재시도·빈 응답 복구)를 실시간으로 시각화하고, 첫 답변 토큰이 도착하면 본문 읽기에 집중할 수 있도록 자동으로 접히는 UI를 구현한다.

## 설계 경계

- 외부 프론트엔드 라이브러리나 빌드 파이프라인을 추가하지 않는다. Strict CSP(`innerHTML`/`outerHTML`/`.style.` 금지)를 유지한다.
- `SearchResult`의 값 동등성(`search() == search()`)을 깨지 않도록 채널 소요 시간은 `SearchResult.channel_timings` (`compare=False`)로 분리한다.
- SQLite `usage_json`에는 검증된 숫자/불리언 `timings`만 저장하고 후보 목록·문서 본문은 영속화하지 않는다.
- 준비 중 사용자가 `<summary>`를 수동으로 토글한 경우 자동 접힘이 사용자 선택을 덮어쓰지 않는다.

## 구현 항목

1. **검색 채널별 소요 시간 계측** ([`studio/core/retrieval.py`](../../studio/core/retrieval.py))
   - `UnifiedRetrieval.search()`에서 `onnx`, `fts`, `scan`, `fusion` 채널별 결과 건수·상태 플래그·`durationMs`를 측정해 `SearchResult.channel_timings`에 기록.
2. **LLM 대기·재시도 상태 콜백** ([`studio/core/llm.py`](../../studio/core/llm.py))
   - `LLMRequest.status_callback`을 통해 클라이언트 RPM/TPM 페이싱 대기(`rate_limit_wait`), HTTP 429 재시도(`rate_limit`), 5xx/연결 재시도(`retry`) 대기 초와 시도 횟수를 전달.
3. **5노드 LangGraph 실시간 SSE 계측** ([`studio/graphs/chat_graph.py`](../../studio/graphs/chat_graph.py))
   - `classify_query`, `hybrid_retrieve`, `read_and_expand`, `synthesize_answer`, `verify_citations` 각 노드의 `node_end`에 `durationMs`와 단계 메타 기록.
   - `hybrid_retrieve`에 `inventory` 채널 소요 시간과 `SearchResult.channel_timings` 결합 전달.
   - `read_and_expand`에 선택적 `emit` 콜백을 연결해 문서 1건 읽을 때마다 `durationMs`, `index`, `planned`를 실시간 스트리밍.
   - `synthesize_answer`에서 첫 토큰 대기(`waiting_first_token`), 빈 스트림 복구(`recovering_empty`) `llm_status` 이벤트와 `ttftMs` 기록.
4. **숫자 소요 시간 영속화** ([`studio/core/store.py`](../../studio/core/store.py))
   - `_usage_summary()`에서 `timings` (`totalMs`, `ttftMs`, `nodes`, `channels`)를 허용 키·비음수 정수·불리언 기준으로 정제해 저장, 대화 재열기 시 복원.
5. **접이식 LangGraph 진행 카드 UI** ([`studio/web/chat.js`](../../studio/web/chat.js), [`studio/web/styles.css`](../../studio/web/styles.css))
   - 준비 중 `<details class="chat-dag-trace" open>`으로 5노드 카드, 0.1초 실시간 타이머, 검색 채널별 결과·소요 시간 칩(병목 채널 강조), 실시간 읽기/LLM 대기 로그 표시.
   - 첫 답변 토큰 도착 시 자동 접힘(`open = false`)으로 1줄 요약 바 전환; 실패/중지 시에는 원인 노드를 볼 수 있도록 유지.

## 검증 기준

- 단위 및 프론트엔드 회귀 테스트: [`tests/test_studio_v2_chat_dag_trace.py`](../../tests/test_studio_v2_chat_dag_trace.py)
- 전체 Studio v2 테스트 스위트, `node --check studio/web/*.js`, `ruff check`, `python3 scripts/manage_skills.py check`, Repo Docs 검증 0 오류·0 경고.

## 결과

- 구현 및 Codex 읽기 전용 리뷰 후속 수정 완료:
  - 컨테이너 폭 반응형 5노드 그리드(`repeat(auto-fit, minmax(126px, 1fr))`), 질문 전송 및 성장 카드 하단 스크롤 유지, 선행 공백 스트림 버퍼링 후 복구 TTFT 계측, 근거 부족 시 `첫 토큰` 미표시, 레이트리밋 대기 연장 재통지 및 `resumed` 복귀, 대화 전환 GET 실패 시 중단 카드 `stopped` 전환, 미설정 ONNX 비활성 판별, `null` 채널 방어, `read_and_expand` 읽기 도중 취소 재확인 및 콜백 격리, `_usage_summary` JS 안전 정수 상한(`2^53 - 1`)을 모두 반영했다.
  - `test_studio_v2_chat_dag_trace.py` 9/9, `test_studio*.py` 전체, `node --check`, `ruff check`, `manage_skills.py check`, Repo Docs 0 오류·0 경고로 검증.
