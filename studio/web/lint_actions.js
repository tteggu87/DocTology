// Lint reports may predate a source change, an extraction failure or an ingest.
// Navigation is safe without a digest. Selection always needs a fresh board.
const sourceStatus = new Map([
  ["unprocessed_source", "new"],
  ["stale_source", "changed"],
  ["source_needs_review", "needs_review"],
]);

const reviewHints = new Map([
  ["extraction_required", "위키 파일 추가에서 원본 파일을 가져와 본문을 추출하세요."],
  ["extraction_incomplete", "원본과 추출 결과를 확인하고 다시 추출한 뒤 점검하세요."],
  ["source_unavailable", "원문 위치와 읽기 권한을 확인한 뒤 다시 점검하세요."],
]);

const pageHints = new Map([
  ["missing_h1", "본문 맨 위에 ‘# 제목’을 추가한 뒤 다시 점검하세요."],
  ["broken_link", "이 문서에서 링크가 가리키는 파일 경로를 수정하세요."],
  ["broken_wikilink", "이 문서의 위키 링크를 실제 문서 이름에 맞게 수정하세요."],
  ["unindexed_page", "위키 색인에 이 문서로 가는 링크를 추가하세요."],
  ["orphan_page", "관련된 다른 위키 문서에서 이 문서로 링크를 걸어 주세요."],
]);

function under(path, root) {
  return typeof path === "string" && path.startsWith(root + "/") &&
    !/[\\:\x00-\x1f]/.test(path) &&
    path.split("/").every(part => part.trim() && !part.startsWith("."));
}

export function lintAction(issue, mode) {
  const { code, path, target, sourceSha256 } = issue;
  if (mode === "wiki" && under(path, "raw")) {
    if (sourceStatus.has(code)) {
      if (/^sha256:[a-f0-9]{64}$/.test(sourceSha256) && /\.(md|markdown|txt|json|yaml|yml)$/i.test(path)) {
        return { kind: "ingest", label: "위키 파일 추가", path,
          hint: "이 원문을 선택합니다. 내용을 확인한 뒤 직접 시작하세요." };
      }
      return { kind: "review", label: "원문 확인", path,
        hint: "점검 당시의 원문을 확인할 수 없습니다. 다시 점검하세요." };
    }
    if (reviewHints.has(code)) {
      return { kind: "review", label: "원문 확인", path, hint: reviewHints.get(code) };
    }
  }
  if (pageHints.has(code) && under(path, "wiki") && path.endsWith(".md")) {
    if (code === "unindexed_page" && ["wiki/index.md", "wiki/_meta/index.md"].includes(target)) {
      return { kind: "document", label: "색인 열기", path: target, hint: pageHints.get(code) };
    }
    // Broken links can point outside the workspace. Open their referring page.
    return { kind: "document", label: "문서 열기", path, hint: pageHints.get(code) };
  }
  const hint = code === "missing_index"
    ? "wiki/index.md를 만들고 주요 문서 링크를 추가한 뒤 다시 점검하세요."
    : "파일을 직접 확인한 뒤 다시 점검하세요.";
  return { kind: "manual", label: "", path: "", hint };
}

export function lintSelection(issues, sources, mode = "wiki") {
  const current = new Map(sources.map(source => [source.path, source]));
  const paths = [];
  const seen = new Set();
  for (const issue of issues) {
    const { code, path, sourceSha256 } = issue;
    if ((!sourceStatus.has(code) && !reviewHints.has(code)) || seen.has(path)) continue;
    seen.add(path);
    const source = current.get(path);
    if (lintAction(issue, mode).kind !== "ingest" || !source ||
        source.status !== sourceStatus.get(code) || source.sha256 !== sourceSha256 ||
        source.extractionIssues?.length || source.size === 0) continue;
    paths.push(path);
  }
  return { paths, skipped: seen.size - paths.length };
}
