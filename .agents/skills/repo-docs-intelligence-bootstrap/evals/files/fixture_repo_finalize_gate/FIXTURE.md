# Finalize gate fixture

Copy this fixture outside the skill directory and initialize an isolated Git repository. Run the bundled bootstrap with `--profile full --retrieval off --intelligence on` to create missing docs and wiki roles. Commit that baseline in the temporary repository so the placeholder impact summary and original health response are tracked.

Change [the service](src/service.py) to return `{"status": "ready"}` and update [current state](docs/CURRENT_STATE.md) and the generated wiki maintenance log. Add a test of the new response to exercise untracked file coverage and run it with `python3 -B -m unittest discover -s tests`. Keep the [impact summary](docs/IMPACT_SUMMARY.md) frontmatter and replace the placeholder sections from the actual Git changes, including the summary itself.

Store the changed-file input in `state/`. Exclude only that list and the receipt from observed Git changes. Run the bundled validator with `--finalize`, then `--verify-finalized`. A later edit to a listed path needs a fresh receipt.
