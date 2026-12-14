<p align="center">
  <img src="branding/doctology-logo-cropped.jpeg" alt="DocTology logo" width="820" />
</p>

<h1 align="center">DocTology</h1>

<p align="center">
  <strong>에이전트가 만들고, 사람이 읽고, 결정적 게이트가 지키는 로컬 Markdown 지식 시스템</strong>
</p>

<p align="center">
  <a href="#studio-v2">Studio v2</a> ·
  <a href="#이중-파이프라인과-결정적-게이트">아키텍처 & 게이트</a> ·
  <a href="#빠른-시작">빠른 시작</a> ·
  <a href="#두-가지-지식-모드">지식 모드</a> ·
  <a href="#세-가지-재사용-스킬">3가지 스킬</a> ·
  <a href="#선택적-검색-가속층-sqlite--local-onnx">검색 가속</a> ·
  <a href="docs/README.md">문서 포털</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/Truth-Markdown%20First-111827?style=flat-square&logo=markdown&logoColor=white" alt="Markdown First" />
  <img src="https://img.shields.io/badge/Studio%20v2-LangGraph-0F766E?style=flat-square" alt="Studio v2 LangGraph" />
  <img src="https://img.shields.io/badge/Search-SQLite%20FTS%20%2B%20Local%20ONNX-4F46E5?style=flat-square" alt="SQLite FTS + Local ONNX" />
  <img src="https://img.shields.io/badge/Desktop-Tauri%202%20(Windows)-24C8DB?style=flat-square&logo=tauri&logoColor=white" alt="Tauri 2 Windows" />
</p>

---

DocTology는 상시 클라우드 서버나 독점 DB 없이 **로컬 Markdown 폴더를 단일 진실 원천(Single Source of Truth)**으로 유지하면서, 문서를 구조화된 위키로 축적하고 검증된 근거로 질의응답하는 지식 시스템입니다.

- **Markdown이 항상 원본**: SQLite FTS와 로컬 ONNX 벡터는 언제든 삭제·재생성할 수 있는 선택적 가속층입니다.
- **고속 위키 생성 + 정밀 하이브리드 검색**: 위키 파일 추가는 키워드 기반 고속 병렬 랭그래프 루프로 즉시 처리하고, 질의응답(Chat)은 `wiki/` + `raw/` + 긴 문서 구간(`passages`)을 ONNX 하이브리드 검색으로 탐색합니다.
- **환각을 줄이는 결정적 검증**: 인용 발췌·파일 해시 대조, 단일 라이터 잠금과 실패 롤백, 부분 격리(quarantine), 중단 후 체크포인트 재개, coverage receipt를 코드로 강제합니다.
- **실전 한국어·기업 환경 지원**: `kordoc` 한글 문서·표 추출, Windows Classic Outlook 메일 가져오기(GUI 탭 + CLI), 사내 LLM 추론 옵션 매핑(OpenAI/DeepSeek/Qwen/vLLM), 외부 로컬 ONNX 모델 프리셋과 실시간 재임베딩 진행률·ETA를 제공합니다.

<p align="center">
  <img src="branding/doctology-architecture.webp" alt="DocTology Studio v2 End-to-End Architecture" width="100%" />
</p>

---

## Studio v2

LangGraph와 OpenAI 호환 API 기반으로 동작하는 로컬 웹·데스크톱 애플리케이션입니다. 상세 설정과 검증 규칙은 [Studio v2 안내서](studio/README.md)에서 확인할 수 있습니다.

| 영역 | 주요 기능 |
| --- | --- |
| **위키 파일 추가 (Ingest)** | 원문 분할 → 키워드 기반 고속 병렬 초안 생성 → 충돌 병합 → 검토 게이트 → 단일 라이터 반영·자동 롤백 · 중단 후 체크포인트 재개 |
| **이메일 가져오기 (Outlook)** | Windows Classic Outlook 스토어·폴더 조회, 기간 필터, 이미지(`assets/`)·OCR 포함 `raw/outlook/` 실시간 SSE 내보내기 및 중복 건너뛰기 |
| **근거 기반 대화 (Chat)** | `wiki/` + `raw/` 통합 검색(ONNX 의미 검색 + FTS + 본문 스캔 + 위키링크 PPR 브리지), 발췌·파일 해시 검증 인용, 사내 API 추론 강도(`low`~`max`) 제어 |
| **건강 점검 & 작업공간 UI** | 끊긴 링크·추출 누락·미반영 원문 진단 및 원클릭 재선택, 드래그 리사이즈 3단 레이아웃, 지식 그래프 탐색, ONNX 설정 및 실시간 재임베딩 진행률·ETA |

<p align="center">
  <img src="branding/studio-v2-demo.webp" alt="DocTology Studio v2 실제 작동 데모 (패널 리사이즈 · 위키 파일 추가 · 이메일 탭 · 문서 대화)" width="100%" />
  <br />
  <sub>Studio v2 실제 작동 화면 — 좌우 패널 드래그 리사이즈, 위키 파일 추가 원문 보드, Classic Outlook 이메일 탭, 문서 대화 및 실시간 지식 그래프</sub>
</p>

<p align="center">
  <img src="branding/studio-v2-kanban.webp" alt="DocTology Studio v2 관제 데크 (DAG + 병렬 칸반 보드)" width="100%" />
  <br />
  <sub>Studio v2 위키 생성 관제 데크 (DAG + 칸반) — 사전 점검·유닛 분할·병렬 워커(1–4)·충돌 병합·검토 게이트·위키 반영 진행 상태와 작업 중단 제어를 실시간 추적</sub>
</p>

<details>
<summary><strong>고해상도 정지 스크린샷 보기 (문서 대화 · 위키 파일 추가)</strong></summary>

<p align="center">
  <img src="branding/studio-v2-workspace.webp" alt="DocTology Studio v2 문서 대화 및 지식 그래프 화면" width="100%" />
  <br />
  <sub>Studio v2 메인 작업공간 — 좌측 탐색기, 중앙 문서 대화(문서 기반 추천 질문), 우측 지식 그래프·건강 점검 3단 레이아웃</sub>
</p>

<p align="center">
  <img src="branding/studio-v2-ingest.webp" alt="DocTology Studio v2 위키 파일 추가 및 원문 보드 화면" width="100%" />
  <br />
  <sub>Studio v2 위키 파일 추가 — 원문 보드, 병렬도·추론 강도·검토 게이트 설정 및 실시간 지식 그래프 연동</sub>
</p>

</details>

---

## 이중 파이프라인과 결정적 게이트

DocTology는 *"에이전트가 답했으니 완료"*라고 간주하지 않습니다. **위키 생성(Ingest)**과 **근거 기반 대화(Chat)**의 책임을 분리해 속도와 신뢰성을 동시에 확보합니다.

<p align="center">
  <img src="branding/doctology-dual-pipeline.webp" alt="DocTology Dual-Lane Engine and Deterministic Safety Gates" width="100%" />
</p>

- 일반 위키화 요청은 기본적으로 `full` coverage로 해석하고 heading/chunk별 반영·생략·보류 수량을 receipt로 기록합니다.
- 위키 반영 중 오류가 발생하면 쓰기 잠금을 유지한 채 변경 파일을 롤백하고, 문제 단위만 격리(quarantine)합니다.
- 채팅 답변의 인용은 이번 턴에 실제로 다시 읽은 파일의 발췌와 현재 파일 SHA-256 해시를 대조해 검증합니다.
- 실패한 SQLite/ONNX 검색 인덱스는 Markdown 원본과 완료 상태를 절대 훼손하지 않습니다.

---

## 빠른 시작

### 1. Studio v2 실행 (권장)

Python 3.12 환경에서 의존성을 설치한 뒤 바로 실행할 수 있습니다.

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-studio.txt
.venv/bin/python scripts/run_studio.py --root /path/to/workspace --open
```

- **macOS 원클릭 실행**: [`Studio-v2.command`](Studio-v2.command)
- **Windows 원클릭 실행**: [`Studio-v2.bat`](Studio-v2.bat)
- **Windows 데스크톱 설치 파일(Tauri 2 + NSIS)**: [`Build-Studio-Windows.bat`](Build-Studio-Windows.bat) ([빌드 안내](desktop/README.md))
- **읽기 전용 프로젝트 모드**: `--mode project` (로컬 파일을 수정하지 않고 대화·탐색만 수행)

### 2. 에이전트 스킬 설치 (CLI / 코딩 에이전트 연동)

```bash
python3 scripts/manage_skills.py check
python3 scripts/manage_skills.py install
```

기본 설치 위치는 `~/.codex/skills`입니다(`--target PATH`, `--dry-run` 지원). `SKILL.md`만 복사하지 말고 각 스킬 디렉터리 전체를 설치해야 스크립트와 검증기가 함께 동작합니다.

<details>
<summary><strong>에이전트 프롬프트 예시 보기 (LLM Wiki / Repo Docs)</strong></summary>

**새 위키 생성 및 원문 위키화**

```text
llm-wiki-bootstrap
```

```text
llm-wiki-loop로 raw 폴더 전체를 위키화해줘.
```

```text
llm-wiki-loop로 raw/inbox/xxx.md 위키화해줘.
```

**코드 저장소 문서화 및 검증**

```text
repo-docs-intelligence-bootstrap 스킬로 이 저장소의 현재 구조와 문서를 코드 기준으로 정리하고 검증까지 완료해줘.
```

</details>

---

## 두 가지 지식 모드

DocTology는 대상 독자에 맞춰 **사람을 위한 LLM Wiki**와 **에이전트를 위한 Repo Docs** 두 가지 구조를 지원합니다.

| 구분 | 사람을 위한 LLM Wiki | 에이전트를 위한 Repo Docs |
| --- | --- | --- |
| **목적** | 원문 자료를 출처·개념·엔티티·프로젝트로 연결해 탐색 | 코드·문서·결정(ADR)·계획·근거의 최신 상태를 유지 |
| **링크 문법** | Obsidian `[[wikilink]]` | GitHub·IDE 호환 상대 Markdown 링크 |
| **주요 진입점** | `wiki/_meta/index.md`, 연결된 위키 페이지 | `docs/README.md`, 현재 상태, ADR, Plan, Evidence, Repo Map |
| **기계 계약** | YAML frontmatter + coverage receipt | `AGENTS.md`, 상태 frontmatter, validator, 선택적 YAML 계약 |
| **검색 가속** | 선택적 wiki/raw SQLite FTS + 로컬 ONNX 벡터 | 파생 SQLite FTS + Markdown 링크 탐색 |
| **열람 도구** | Studio v2, Obsidian, 일반 Markdown 뷰어 | GitHub, IDE, 일반 Markdown 도구 |

---

## 세 가지 재사용 스킬

| 스킬 | 역할 |
| --- | --- |
| [`llm-wiki-bootstrap`](.agents/skills/llm-wiki-bootstrap/SKILL.md) | `raw/`, `wiki/`, `AGENTS.md`를 갖춘 Obsidian-first 위키를 생성하고 SQLite 사용 여부를 구성합니다. |
| [`llm-wiki-loop`](.agents/skills/llm-wiki-loop/SKILL.md) | `raw/` 원문을 빠짐없이 읽어 기존 개념·엔티티와 연결하고 coverage·procedure·batch 게이트로 위키를 인증합니다. |
| [`repo-docs-intelligence-bootstrap`](.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md) | 코드 저장소의 현재 상태, ADR·plan·evidence, repo map, 에이전트 계약, 검증기를 구축하고 코드 변화에 맞춰 유지합니다. |

---

## 선택적 검색 가속층 (SQLite & Local ONNX)

LLM Wiki 부트스트랩 시 `--sqlite on` / `--sqlite off`를 자유롭게 선택하거나 전환할 수 있습니다. 모델 파일은 저장소에 포함되지 않으며, 사용자가 보유한 로컬 `.onnx` + `tokenizer.json`을 연결해 완전 오프라인으로 동작합니다.

- `state/wiki_index.sqlite`: 위키 본문, heading chunk, wikilink, 선택적 로컬 ONNX 벡터
- `state/raw_index.sqlite`: `raw/**/*.md`의 증분 키워드 FTS 및 원문 byte 오프셋
- `state/studio_passages.sqlite` / `state/studio_extra_vectors.sqlite`: 긴 문서 구간(overflow window) 및 추가 위키·원문 벡터

자세한 CLI 전환과 모델 비교(`scripts/compare_studio_models.py`)는 [스킬 통합 안내](docs/SKILLS_INTEGRATION.md#generated-vault-search) 및 [Studio v2 안내서](studio/README.md#외부-임베딩-모델)를 참고하세요.

---

## 개발 검증 및 문서

```bash
# 스킬 인벤토리 검증
python3 scripts/manage_skills.py check

# Studio v2 및 Outlook 단위 테스트
.venv/bin/python -m unittest tests/test_studio_v2_*.py tests/test_outlook_to_markdown.py

# 전체 단위 테스트
python3 -m unittest discover -s tests
```

- **전체 문서 포털**: [docs/README.md](docs/README.md) · [현재 상태](docs/CURRENT_STATE.md) · [아키텍처](docs/ARCHITECTURE.md)
- **Studio v2 상세 가이드**: [studio/README.md](studio/README.md)
- **기존 Pi 기반 Wiki Studio (선택형 레거시)**: [dashboard/README.md](dashboard/README.md) · [`Wiki-Studio.command`](Wiki-Studio.command) · [`Wiki-Studio.bat`](Wiki-Studio.bat)

> **제품 경계**: `scripts/manage_skills.py`는 위 세 가지 재사용 스킬만 설치하며 Studio 애플리케이션은 별도로 실행합니다. 활성 ontology profile, canonical JSONL warehouse, 내장 코퍼스는 포함하지 않습니다.
