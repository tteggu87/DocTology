---
title: Generated wiki ONNX upgrade and configuration verification
type: evidence
evidence_id: EVIDENCE-2026-12-04-ONNX-REMEDIATION
date: 2026-12-04
subject: Vector reuse across upgrades, bounded search and vault configuration
target_fingerprint: sha256:4c94c1555e9ca2a9cb8db2a08ea67eadde0c4a2d2a13c6d8740a33326db37dfd
related_plans:
  - ../plans/2026-12-04-onnx-review-remediation.md
---

# Generated wiki ONNX upgrade and configuration verification

## Claim and scope

A generated vault can update its retrieval helpers, regenerate incompatible
vectors once, and reuse compatible vectors on the next refresh. This record
checks the [review cases](../reviews/2026-12-04-skills-onnx-hardening.md)
on macOS arm64 using Python 3.14.3, SQLite 3.51.3, ONNX 1.23.2, ONNX Runtime
1.24.4 (CPU), tokenizers 0.22.2 and NumPy 2.5.5.

## Independent vector comparison

The two wiki documents contained `peach\n` and `comet comet comet\n`; the
query was `fruit`. The test graph gathers a two-component vector for each token
and takes its mean over the sequence. Vocabulary IDs in order are unknown,
padding, peach, comet and fruit. Their vectors were `[4,3]`, `[0,4]`,
`[2,0]`, `[0,2]`, and `[3,0]`. Expected results were computed directly from
these values and compared with float32 vectors read from SQLite.

| Generated CLI case | Observation |
| --- | --- |
| Upgrade a vault built by `bb00847` | The old short-document vector was approximately `[0.857493,0.514496]`. Updating the copied helpers and running `refresh` embedded both pages. Its short vector, the independently rebuilt vector, and the direct value were all `[1,0]`. A second refresh reused both. |
| Edit the short page and refresh only the changed chunk | Adding two trailing spaces changed the content hash while retaining the tokens. A first implementation produced `[1,0]` incrementally and approximately `[0.242536,0.970142]` on a clean rebuild. In the final implementation the incremental and clean vectors were both `[1,0]`, with one changed page recomputed and the other reused. |
| Change only the external tensor file | The graph bytes stayed fixed. The next refresh embedded two pages, reused zero, and returned peach first for `fruit`, matching a clean index. In the baseline the same replacement reused two stale rows and returned comet first. |
| Replace the graph or tokenizer in one process | In-place edits preserved size and mtime. A new operation identified the replacement bytes and matched an independently calculated SHA-256. |
| 101-page search | With 100 lexical pages ranked highest by cosine, `both` and `auto --limit 100` retained 100 lexical candidates plus the one remaining semantic page. Corrupting an otherwise excluded vector still failed semantic validation. |
| Configuration and SQLite off/on | An incorrect vault path failed before file creation. An admitted writer finished before disabling. A late cooperating writer failed with SQLite off. The lock database was removed, the saved JSON survived, and its prefix returned when SQLite was enabled again. |
| Raw-only query from a separate working directory | After raw rebuild the matching source appeared in the raw lane when selected wiki lanes had no hits. With semantic hits, the raw lane reported `not_needed`. |

The inline graph SHA-256 was `a7fbc4e933bbdb88555126757a046e97e131176ce6da3bd0b14734abee2d2de5`.
The external-data graph was `74a496b3b4927d75489730b526c6c264d6e1f558c3657c693eaa787a79ff938f`;
its initial shared weight file was `4a9b6236c0bf8f8ce94510168279a7ebfd47119cc5ce0e10f95da822065f4cd7`.
The tokenizer was `9f9a9cb31b4ad5a5fd06d936ac4d9c195fa615716f8d1ecfd3348b8b27e45908`.

Grouping by per-document encoding width also passed four generated CLI drives:
dynamic width, a declared but unused attention mask, a fixed `[2,5]` graph
with three documents and a one-row query, and a tokenizer with left padding
to a multiple of four. Fixed-shape graphs fill the final partial batch, return
only the real rows, and preserve document order. An older ONNX 1.17.0 and
protobuf 4.25.8 pair also parsed inline and external tensors.

## Local model checks

To reproduce the two-page ranking check, start with an empty wiki page
inventory in a disposable SQLite-enabled vault. Write the following two files
with a trailing newline.

```text
# House cat
A kitten purrs and hunts mice.
```

```text
# Spiral galaxy
Billions of stars orbit its center.
```

Put `# Field note\nfeline\n` in `raw/inbox/query.md` (each `\n` denotes a newline).
Run the raw rebuild, wiki rebuild, and `search "feline" --mode auto --raw-fallback --hops 0`.
Configure the selected model, refresh, and repeat the query with model environment
variables unset. E5 used the prefixes `query: ` and `passage: `; MiniLM used none.
Both real models returned the cat page first and the galaxy page second, with
zero lexical hits and 384-dimensional vectors. After `configure --clear`, the
raw candidate returned again.

| CPU model | Graph SHA-256 | Tokenizer SHA-256 |
| --- | --- | --- |
| dragonkue-koen-e5-tiny, model_O4.onnx | `8dd4551db5435efc2c3c724578569a8d6596df8f32447d1d109574c55b578234` | `a6dd38d692ac1caa6d5dbc195d92f1f978b5c74ec60e02ed15fdf04404742fe3` |
| all-MiniLM-L6-v2 | `4f148ba8ae9c2c7fbee4af2b132db8d06c6a6545b47fc83bbb98c3d22b8393e6` | `da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0` |

## Cost of complete model identification

Three fresh-process reuse-only refreshes used the two-page vault above. The
table gives median elapsed seconds and median process peak RSS in MiB from
`resource.getrusage`, with identical Python environments before and after.
Measurements are local observations and include interpreter startup. Loading
official graph metadata can materialize inline weights even though all file
digests use bounded streaming reads.

| Model (graph bytes) | Before, seconds / MiB | After, seconds / MiB |
| --- | --- | --- |
| E5 (74,893,112) | 0.093 / 32.7 | 0.155 / 201.0 |
| MiniLM (90,387,606) | 0.089 / 32.7 | 0.163 / 230.0 |

## Repository gates

- `python3 scripts/manage_skills.py check` confirmed all three self-contained skills.
- In an isolated copy with the optional packages installed, `python3 -m unittest discover -s tests` ran 484 tests: 483 passed and the opt-in external model test skipped.
- Rerunning `python3 -m unittest discover -s tests -p test_wiki_sqlite_semantic.py` with `WIKI_ONNX_MODEL` and `WIKI_TOKENIZER` set to the E5 artifacts passed all 42 tests, including that model test.
- The bundled Repo Docs validator with the delivery's changed-file list passed `--finalize` and `--verify-finalized` with zero errors and zero warnings. The Python suite continues to emit existing resource cleanup warnings.

## Limitations

The model measurements concern these CPU artifacts and fixtures. A model whose
output explicitly mixes examples across the batch does not define an independent
per-document embedding. SQLite transition serialization was exercised on macOS.
Windows locking and native filesystem behavior have not been driven on Windows.
Older helpers that lack the admission lock must finish before the first upgrade
or disabling transition.

## Target binding

The fingerprint covers all five Python files directly under the bootstrap skill's
`scripts/` directory and the `test_wiki_sqlite_index.py`,
`test_wiki_sqlite_retrieval.py` and `test_wiki_sqlite_semantic.py` regression
files in `tests/`. Sort by repository-relative POSIX path. For each, append the
UTF-8 path, a NUL byte and its 32-byte SHA-256 digest to a SHA-256 accumulator.
