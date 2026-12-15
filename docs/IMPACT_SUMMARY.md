---
status: Active
source_of_truth: false
last_updated: 2026-12-15
superseded_by: N/A
---

# Impact summary

## Changed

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

The [portal](README.md) routes to the [current state](CURRENT_STATE.md) and the [repository map](repo-map/README.md). The [distribution manager](../scripts/manage_skills.py) installs the three complete skill trees. The [retrieval implementation](../.agents/skills/repo-docs-intelligence-bootstrap/scripts/repo_docs_retrieval.py) owns SQLite indexing and queries. The [wiki reading index](../wiki/_meta/index.md) links to canonical docs.

## Remaining Drift

The repository-wide Ruff check reports 112 pre-existing violations in seven legacy dashboard test files. Studio and Outlook lint checks pass.

Flat ADRs and other documented legacy locations remain supported. Derived retrieval candidates still require a canonical Markdown read. Drift detection covers registered entrypoints, local Markdown links in current-state and repo-map docs, module coverage, and recorded live legacy dependencies. The harness template is available for project adoption.

## Validator Summary

Verification covers the distribution inventory, the Repo Docs and distribution tests, the full unit suite, and the read-only dogfood inventory. The live CLI checks exercise orientation, drift detection, and the finalization and receipt-verification pair. The exact Git change list is supplied to the validator, which requires zero errors and warnings for finalization and verifies the receipt against the final file contents.
