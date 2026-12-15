# Bootstrap and retrieval fixture

The [package manifest](package.json) registers `catalog-tool` at [its script](bin/tool.js). The repository also has a [legacy flat ADR](docs/ADR_001_LEGACY.md) with the phrase `append-only catalog`.

Use a temporary copy outside the skill directory. Use the bundled bootstrap with `--profile full --retrieval on --intelligence on`. Compare the legacy ADR's bytes before and after bootstrap and inspect `detected_legacy.flat_adrs` in the report. Document the registration in `docs/CURRENT_STATE.md` and `docs/repo-map/ENTRYPOINTS.md`. Add a link to the legacy ADR from the generated docs portal without moving the record.

With the installed retrieval script, run `rebuild`, `status`, `search --mode literal "append-only catalog"`, `traverse docs/README.md --hops 1`, and `doctor`. Reopen the returned Markdown and verify the phrase and portal link.
