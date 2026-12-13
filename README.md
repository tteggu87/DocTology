<p align="center">
  <img src="branding/doctology-logo-cropped.jpeg" alt="DocTology logo" width="820" />
</p>

# DocTology

LangGraph 기반 [Studio v2 실행 및 검증 안내](studio/README.md)에서 설치 방법과 기존 Wiki Studio와의 차이를 확인할 수 있습니다.

> 에이전트가 만들고, 사람이 읽고, 결정적 게이트가 지키는 Markdown 지식 시스템.

DocTology는 상시 서버를 요구하는 지식 플랫폼이 아닙니다. 핵심은 세 가지
재사용 에이전트 스킬입니다. 이 스킬들로 **사람이 읽는 LLM Wiki**와
**에이전트가 읽는 Repo Docs**를 만들고 계속 관리합니다. Markdown이 항상
원본이며, SQLite는 필요할 때만 켜는 삭제·재생성 가능한 검색 인덱스입니다.

## 두 가지 사용 방식

| | 사람을 위한 LLM Wiki | 에이전트를 위한 Repo Docs |
| --- | --- | --- |
| 목적 | 자료를 출처·개념·엔티티·프로젝트로 연결해 읽고 탐색 | 코드와 문서, 결정, 계획, 근거의 현재 상태를 명확하게 유지 |
| 링크 | Obsidian `[[wikilink]]` | GitHub·IDE 호환 상대 Markdown 링크 |
| 주요 화면 | `wiki/_meta/index.md`, 연결된 위키 페이지 | `docs/README.md`, 현재 상태, ADR, plan, evidence, repo map |
| 기계 계약 | YAML frontmatter와 coverage receipt | `AGENTS.md`, 상태 frontmatter, validator, 선택적 YAML intelligence |
| 검색 | 선택적 wiki/raw SQLite FTS와 wiki ONNX 벡터 | 파생 SQLite FTS와 Markdown 링크 탐색 |
| 보는 방법 | 일반 Markdown 또는 Obsidian 앱 | GitHub, IDE, 일반 Markdown 도구 |

두 방식은 목적에 따라 링크 문법도 다르게 사용합니다. LLM Wiki는 자유로운
지식 탐색을 위해 wikilink를 쓰고, Repo Docs는 코드·문서의 정확한 경로를
가리키기 위해 표준 Markdown 링크를 씁니다.

## 세 가지 스킬

| Skill | 역할 |
| --- | --- |
| [`llm-wiki-bootstrap`](.agents/skills/llm-wiki-bootstrap/SKILL.md) | `raw/`, `wiki/`, `AGENTS.md`를 갖춘 Obsidian-first 위키를 생성하고 SQLite 사용 여부를 선택합니다. |
| [`llm-wiki-loop`](.agents/skills/llm-wiki-loop/SKILL.md) | raw 원문을 빠짐없이 읽어 기존 개념·엔티티와 연결하고, 스킬 내부의 coverage·procedure·batch 게이트로 위키를 인증합니다. |
| [`repo-docs-intelligence-bootstrap`](.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md) | 코드 저장소에 현재 문서, ADR·plan·evidence, repo map, 에이전트 계약, 검증기를 함께 구축하고 변화에 맞춰 갱신합니다. |

## 가장 쉬운 시작

먼저 세 스킬을 설치하거나 동기화합니다.

```bash
python3 scripts/manage_skills.py check
python3 scripts/manage_skills.py install
```

기본 설치 위치는 `~/.codex/skills`입니다. 다른 위치에는 `--target PATH`,
변경 미리보기에는 `--dry-run`을 사용할 수 있습니다. `SKILL.md`만 따로
복사하지 말고 각 스킬 디렉터리 전체를 사용해야 스크립트와 검증기가 함께
동작합니다.

### 사람이 읽는 위키 만들기

새 위키는 스킬만 실행하면 됩니다.

```text
llm-wiki-bootstrap
```

실행하면 만들 위치와 SQLite 사용 여부를 묻고 위키 작업공간을 만듭니다. 이후 생성된 위키의 `raw/`에 Markdown 원문을 넣고, 그 위키 폴더에서 필요한 범위만 요청하세요.

```text
llm-wiki-loop로 raw 폴더 전체를 위키화해줘.
```

파일 하나만 처리할 수도 있습니다.

```text
llm-wiki-loop로 raw/inbox/xxx.md 위키화해줘.
```

일반 위키화 요청은 자동으로 원문 전체를 확인하고 검증 절차를 거칩니다. 결과는 `wiki/`에 쌓이며 Obsidian이나 일반 Markdown 도구에서 바로 읽을 수 있습니다.

### 에이전트가 읽는 저장소 문서 만들기

코드 저장소 안에서 다음처럼 요청합니다.

```text
repo-docs-intelligence-bootstrap 스킬로 이 저장소의 현재 구조와 문서를
코드 기준으로 정리하고 검증까지 완료해줘.
```

에이전트는 live code와 테스트를 먼저 확인하고 `AGENTS.md`, 현재 상태,
아키텍처, repo map과 필요한 ADR·plan·evidence를 연결합니다. 검증기는 문서
역할, 상태값, 링크, 변경 영향과 선택적 YAML 계약의 일관성을 확인합니다.

## SQLite는 선택적 가속층

LLM Wiki 부트스트랩에서 직접 선택할 수 있습니다.

```bash
python3 ~/.codex/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py \
  /absolute/path/to/wiki --sqlite on

python3 ~/.codex/skills/llm-wiki-bootstrap/scripts/bootstrap_llm_wiki.py \
  /absolute/path/to/wiki --sqlite off
```

`on`이면 두 인덱스가 서로 독립적으로 동작합니다.

- `state/wiki_index.sqlite`: 위키 본문, heading chunk, wikilink와 선택적 로컬 ONNX 벡터
- `state/raw_index.sqlite`: `raw/**/*.md`의 증분 lexical FTS와 원문 byte 위치

기본 검색은 위키 키워드 검색입니다. `--mode auto`는 설정된 ONNX 모델과
저장된 벡터가 있으면 의미 검색도 시도합니다. `--raw-fallback`은 요청한
위키 검색 결과가 모두 비었을 때 별도로 준비한 raw 인덱스를 조회합니다.
검색 결과를 근거로 쓸 때는 해당 Markdown 원문을 다시 엽니다.
[모델 설정과 raw 인덱스 준비 방법](docs/SKILLS_INTEGRATION.md#generated-vault-search)

기존 LLM Wiki에서 현재 부트스트랩의 `--force --sqlite off`를 실행하면 SQLite
도우미와 파생 인덱스가 제거되며, Markdown과 위키 로그, 저장된 ONNX 설정은
보존됩니다. [기존 위키의 SQLite 전환](docs/SKILLS_INTEGRATION.md#switch-sqlite-on-or-off-in-an-existing-vault)

Repo Docs의 파생 인덱스 역시 언제든 삭제·재생성할 수 있으며
문서의 진실 여부를 결정하지 않습니다. 인덱싱은 로컬 코드로 결정론적으로
수행되어 별도 LLM 토큰을 소비하지 않습니다.

## 게이트가 보장하는 것

DocTology는 “에이전트가 작성했으니 완료”라고 간주하지 않습니다.

- 일반 위키화 요청은 기본적으로 `full` coverage로 해석
- 원문 heading/chunk별 반영·제외·보류 수량을 receipt로 기록
- 누락된 단계, 오래된 검토, 미반영 원문, writer 충돌을 결정적으로 차단
- loop runtime은 스킬 내부에 한 번만 존재하며 대상 위키에는 run·receipt 결과만 기록
- 위키 변경이 끝나면 선택적 wiki SQLite를 자동 refresh
- Repo Docs는 validator가 현재 문서, 상태, 링크와 변경 영향의 drift를 검사
- 실패한 SQLite 검색 인덱스는 Markdown 완료 상태를 뒤집지 않음

게이트는 절차·구조·coverage를 강하게 보장합니다. 문장의 의미적 정확성과
페이지 통합 판단은 여전히 LLM의 책임이므로, 중요한 주장은 source와 canonical
문서를 다시 열어 검증하도록 계약되어 있습니다.

## 제품 경계

이 저장소의 제품 경계는 위 세 재사용 스킬과 선택형 [Wiki Studio](#선택형-wiki-studio) 애플리케이션입니다. `scripts/manage_skills.py`는 세 스킬만 설치하며 Studio 애플리케이션은 설치하지 않습니다. 활성 ontology profile,
canonical JSONL warehouse, GUI workbench 또는 내장 corpus는 없습니다. 더 복잡한
그래프·온톨로지 시스템이 필요해도 Markdown과 현재 스킬의 진실 경계를
대체하지 않는 별도 제품으로 추가하는 것을 원칙으로 합니다.

## 개발 검증

```bash
python3 scripts/manage_skills.py check
python3 -m unittest discover -s tests
```

구조, 데이터 흐름과 유지보수 방법은 [문서 포털](docs/README.md)에서 확인할
수 있습니다.

## 선택형 Wiki Studio

Wiki Studio는 필요할 때만 로컬에서 실행하는 보조 애플리케이션입니다. Python 3.11 이상이 설치되어 있으면 저장소 맨 위의 실행 파일을 더블클릭하세요.

![DocTology 프로젝트 문서를 읽기 전용으로 연결한 Wiki Studio 화면](branding/wiki-studio-project-mode.png)

*프로젝트 문서를 읽기 전용으로 연결해 대화, 추천 질문과 전체 지식 그래프를 함께 보여 주는 화면입니다.*

![원문 처리 단계와 검증 상태를 보여 주는 Wiki Studio 작업 칸반 예시](branding/wiki-studio-kanban-preview.png)

*원문별 대기·읽기/계획·작성·검증 상태와 처리량을 보여 주는 작업 칸반의 예시 미리보기입니다. 실제 실행 기록은 아닙니다.*

- **macOS:** [Wiki-Studio.command](Wiki-Studio.command)
- **Windows:** [Wiki-Studio.bat](Wiki-Studio.bat)

터미널에서 로컬 서버가 켜지고 기본 브라우저가 열립니다. 왼쪽 위 **위키 폴더 연결**에서 사용할 폴더를 선택하세요. 실행 파일만 따로 복사하지 말고 저장소 전체를 유지하세요. 종료할 때는 터미널에서 **Ctrl+C**를 누릅니다.

문서·그래프 열람은 Python만으로 가능합니다. AI 채팅과 위키 작성에는 **Pi 설치·인증**이 추가로 필요합니다. 설치나 모델 호출은 더블클릭만으로 시작하지 않습니다. 포트 충돌·브라우저 열기 실패·세부 옵션은 [실행 안내](dashboard/README.md#더블클릭으로-실행)를 참고하세요.

Pi의 기본 도구와 대화 문맥을 유지하는 선택형 실험 모드는 [Pi 기본 세션 안내](dashboard/README.md#pi-기본-세션-사용하기--실험)를 참고하세요. 대화 화면의 **대화 방식 설정**에서 선택하며 파일 변경이 가능합니다.
