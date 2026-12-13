# `llm-wiki-query` Query Mode Routing

Choose the narrowest read-only command that answers the user's question:

1. **General question or multi-entity comparison** -> `ask --repo-root <vault> --query "<question>" --json`
   - Uses `Mean-IDF Adaptive Gate` (pure ONNX vector backbone for natural language; lexical blend for code/identifiers).
   - Reserves 0-1 `graph_bridge` slot when local PPR confidence ratio `>= 0.15`.
   - Applies `SCR-Lite` for multi-entity comparisons and reports `metadata.missingEntities` deterministically.
2. **What links to or from page X?** -> `neighbors --repo-root <vault> --path <rel_path> --direction both --json`
3. **How are concept A and concept B connected?** -> `path --repo-root <vault> --from-path <rel_a> --to-path <rel_b> --max-hops 3 --json`
4. **Verify exact wording or hash of known files** -> `evidence --repo-root <vault> --paths <rel...> --json`
5. **Check whether SQLite FTS / ONNX vectors are ready** -> `status --repo-root <vault> --json`

The local operator reads the resolved model and tokenizer paths from the bootstrap binding and accepts older configuration names. Check the ONNX status and the per-query `metadata.onnxUsed` separately. A ready index does not guarantee a semantic hit for every query. The Markdown size limit applies to source files. SQLite indexes are opened read-only and can exceed that limit. Each query builds one link lookup for its scoped inventory, preserving ambiguous stems.
