"""Exercise the frozen backend in a disposable vault. No real models or API keys."""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.request import Request, urlopen

from build_backend import EXE, NAME, ROOT, verify


def tiny_model(folder: Path) -> dict:
    """Produce a temporary, external CPU fixture, never bundled."""
    import onnx
    from onnx import helper, TensorProto
    from tokenizers import Tokenizer, models, pre_tokenizers

    folder.mkdir()
    tokenizer = Tokenizer(models.WordLevel({"[UNK]": 0, "local": 1}, unk_token="[UNK]"))
    tokenizer.pre_tokenizer = pre_tokenizers.WhitespaceSplit()
    tokenizer.save(str(folder / "tokenizer.json"))
    graph = helper.make_graph(
        [helper.make_node("Gather", ["weights", "input_ids"], ["tokens"])], "fixture",
        [helper.make_tensor_value_info("input_ids", TensorProto.INT64, ["batch", "width"])],
        [helper.make_tensor_value_info("tokens", TensorProto.FLOAT, ["batch", "width", 2])],
        [helper.make_tensor("weights", TensorProto.FLOAT, [2, 2], [1, 0, 0, 1])],
    )
    onnx.save_model(helper.make_model(graph, ir_version=8, opset_imports=[helper.make_opsetid("", 13)]),
                    folder / "external.onnx")
    return {"modelPath": str(folder / "external.onnx"), "tokenizerPath": str(folder / "tokenizer.json")}


def smoke(bundle: Path) -> None:
    verify(bundle)
    with tempfile.TemporaryDirectory(prefix="studio test ") as tmp, ThreadPoolExecutor(1) as reader:
        work = Path(tmp).resolve()
        root = work / "한글 위키"
        pages = root / "wiki" / "concepts"
        pages.mkdir(parents=True)
        (pages / "one.md").write_text("# local\n\nalpha", encoding="utf-8")
        env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE",
                                         "LOCALAPPDATA", "APPDATA") if k in os.environ}
        env["PATH"] = str(work)
        env["STUDIO_SMOKE_TRACE"] = "1"
        subprocess.run([bundle / (NAME + EXE), "--check-runtime"], cwd=work, env=env, timeout=60, check=True)
        process = subprocess.Popen([str(bundle / (NAME + EXE)), "--root", str(root), "--port", "0", "--desktop"],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=work, env=env)
        try:
            line = reader.submit(process.stdout.readline).result(timeout=60).decode("utf-8").strip()
            match = re.fullmatch(r"DocTology Studio v2 \(wiki\) listening on (http://127\.0\.0\.1:\d+)", line)
            if not match:
                raise RuntimeError(f"Unexpected startup line {line!r}")
            base = match[1]
            with urlopen(base + "/", timeout=15) as response:
                assert b"DocTology" in response.read()
            with urlopen(base + "/api/v2/session", timeout=15) as response:
                token = json.load(response)["token"]

            def request(path, body=None):
                data = json.dumps({"expectedRoot": str(root), **body}).encode() if body is not None else None
                req = Request(base + "/api/v2/" + path, data=data,
                              headers={"Content-Type": "application/json", "X-Studio-Token": token})
                with urlopen(req, timeout=60) as response:
                    return json.load(response)

            with urlopen(base + "/lint_actions.js", timeout=15) as response:
                assert b"lintSelection" in response.read()
            assert request("llm/reasoning", {"model": "Qwen3-8B"})["reasoningFormat"] == "qwen"
            start = request("onnx/config")
            assert not start["configured"], "Fresh vault unexpectedly has an embedding model"
            assert start["status"]["packages"]["allReady"], start["status"]["packages"]
            assert request("health")["extraction"]["kordoc"].startswith("kordoc-4.")
            internal = bundle / "_internal"
            hwpx = subprocess.check_output([
                internal / "node" / ("node" + EXE), "--input-type=module", "-e",
                "import {pathToFileURL} from 'node:url';"
                "const {markdownToHwpx} = await import(pathToFileURL(process.argv[1]).href);"
                "process.stdout.write(Buffer.from(await markdownToHwpx('# local test')));",
                internal / "studio/node_modules/kordoc/dist/index.js",
            ], env=env, cwd=work, timeout=30)
            upload = request("files/upload", {"name": "외부 문서.hwpx", "contentBase64": base64.b64encode(hwpx).decode()})
            assert upload.get("extractionStatus") == "complete", upload
            request("onnx/config", tiny_model(work / "외부 모델"))
            result = request("onnx/reindex", {"passages": True})
            assert result.get("status") == "ready" and result["dimensions"] == 2, result
            assert result["schemaCreated"], "The fresh wiki should prepare SQLite automatically"
            assert request("retrieval/status")["onnx"]["available"]
            repeat = request("onnx/reindex", {"passages": True})
            assert repeat["status"] == "ready" and not repeat["schemaCreated"], repeat
        finally:
            process.stdin.close()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                raise
            finally:
                process.stdout.close()
        if process.returncode != 0:
            raise RuntimeError(f"Backend stopped with code {process.returncode}")
    verify(bundle)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "desktop/backend")
    smoke(parser.parse_args().output.resolve(strict=True))
    print("Frozen app, local parser, external ONNX, SQLite and EOF shutdown passed.")
