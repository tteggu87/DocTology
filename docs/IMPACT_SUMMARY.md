---
status: Active
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Impact summary

## Changed

Repo Docs hardening makes receipt verification read-only, aligns structural
drift checks, tightens harness and retrieval boundaries, and protects the
previous skill copy during failed installation. The affected code, regression
tests, and documentation are listed below.

- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_query.ps1`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_yaml.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `scripts/manage_skills.py`
- `tests/test_distribution.py`
- `tests/test_repo_docs_cli.py`
- `tests/test_repo_docs_intelligence_validator.py`
- `tests/test_repo_docs_retrieval.py`
- `wiki/_meta/log.md`

## Previous Studio v2 Vision OCR

[Studio v2 Vision OCR](plans/2026-12-15-studio-v2-vision-llm-ocr.md) adds dedicated or inherited model credentials and shared rate limits for matching connections. Intake and Outlook use the selected provider. Wiki transcriptions can be reused from the local cache. Extraction checks include the active engine.

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/plans/2026-12-15-studio-v2-vision-llm-ocr.md`
- `docs/plans/README.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `studio/README.md`
- `studio/__main__.py`
- `studio/api/documents.py`
- `studio/api/intake.py`
- `studio/api/routes_outlook.py`
- `studio/api/routes_settings.py`
- `studio/api/server.py`
- `studio/core/extractors.py`
- `studio/core/llm.py`
- `studio/core/local_ocr.py`
- `studio/core/safe_files.py`
- `studio/core/vision_ocr.py`
- `studio/web/app.js`
- `studio/web/index.html`
- `studio/web/outlook.js`
- `studio/web/styles.css`
- `tests/test_studio_v2_llm_settings.py`
- `tests/test_studio_v2_vision_ocr.py`
- `wiki/_meta/log.md`

## Previous Studio v2 source planning

Studio v2 now plans whole documents up to 64 KiB and uses the same byte limit for change previews. Large documents retain per-source draft positions and bounded outlines. Multiple drafts for one page trigger semantic synthesis. See the [implementation plan and test results](plans/2026-12-15-studio-v2-coarse-ingest-units.md).

- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/plans/2026-12-15-studio-v2-coarse-ingest-units.md`
- `docs/plans/README.md`
- `docs/repo-map/MODULES.md`
- `docs/repo-map/SYMBOL_GRAPH.md`
- `studio/core/impact.py`
- `studio/core/units.py`
- `studio/graphs/ingest_graph.py`
- `tests/test_outlook_to_markdown.py`
- `tests/test_studio_v2_incremental.py`
- `tests/test_studio_v2_ingest_cancel.py`
- `tests/test_studio_v2_ingest_graph.py`
- `tests/test_studio_v2_ingest_onnx_retrieval.py`
- `tests/test_studio_v2_loom_stream.py`
- `tests/test_studio_v2_multiformat.py`
- `tests/test_studio_v2_source_impact.py`
- `tests/test_studio_v2_source_status.py`
- `tests/test_studio_v2_structure.py`
- `wiki/_meta/log.md`

## Previous Repo Docs CLI work

Option C adds the [standard-library Repo Docs Agent CLI](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py) for context compilation, change classification, drift detection, and completion gates. The bundled [optional harness](../.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml) supplies checks and benchmark examples for projects to adapt. The CLI delegates scaffold, retrieval, validation and dogfood behavior to the owning scripts. The existing validator continues to own the completion receipt. The [CLI regression suite](../tests/test_repo_docs_cli.py) runs commands with Python site packages disabled. The [maintenance log](../wiki/_meta/log.md) records the new workflow.

- `.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/assets/intelligence/harness.template.yaml`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/retrieval-and-templates.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/bootstrap_repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_dogfood.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_yaml.py`
- `.agents/skills/repo-docs-intelligence-bootstrap/scripts/validate_repo_docs_intelligence.py`
- `docs/CURRENT_STATE.md`
- `docs/IMPACT_SUMMARY.md`
- `docs/SKILLS_INTEGRATION.md`
- `docs/repo-map/ENTRYPOINTS.md`
- `docs/repo-map/MODULES.md`
- `tests/test_distribution.py`
- `tests/test_repo_docs_cli.py`
- `wiki/_meta/log.md`

## Checked Not Changed

The [portal](README.md) and [wiki reading index](../wiki/_meta/index.md) still route to the current docs. The [skill](../.agents/skills/repo-docs-intelligence-bootstrap/SKILL.md) and [AGENTS template](../.agents/skills/repo-docs-intelligence-bootstrap/assets/AGENTS.template.md) retain their 255- and 68-line layouts. The [shared search SQL](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_search.sql) and [traversal SQL](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_traverse.sql) remain the native query contracts.

## Remaining Drift

The repository-wide Ruff check reports 112 pre-existing violations in seven legacy dashboard test files. Studio and Outlook lint checks pass.

Flat ADRs and other documented legacy locations remain supported. Derived retrieval candidates still require a canonical Markdown read. See the [workflow guide](../.agents/skills/repo-docs-intelligence-bootstrap/references/workflow-guide.md) for optional harness adoption.

## Validator Summary

The full gate seals the exact Git change list with zero validator errors or warnings. Read-only verification checks the same list and fingerprint against the final file contents. Coverage includes the distribution inventory, focused Repo Docs tests, the full unit suite, and the read-only dogfood inventory.
