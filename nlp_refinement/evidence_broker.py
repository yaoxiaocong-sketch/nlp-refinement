"""Root-only evidence selection. Never import or execute target files."""
from pathlib import Path
import re

from .codex_exec import TurnError, canonical, decode, digest, safe_strings
from .tui_workflow import read_current_artifact_bytes


EXTENSIONS = {
    "source": {".py", ".js", ".ts", ".tsx", ".swift", ".go", ".rs", ".java", ".rb"},
    "contract": {".json", ".yaml", ".yml", ".toml", ".md", ".proto"},
    "test": {".py", ".js", ".ts", ".tsx", ".swift", ".go", ".rs", ".java", ".rb"},
    "requirement": {".md", ".txt"},
}
MAX_BYTES = 128_000
DEFECT_V1 = "defect-observation/v1"
DEFECT_V2 = "defect-observation/v2"
CROSS_V1 = "cross-observation/v1"
RECEIPT_TYPES = {"--verify-receipt": (DEFECT_V1, DEFECT_V2), "--evidence": (CROSS_V1,)}


def read_source(root, path):
    _, raw = read_current_artifact_bytes(root, path)
    text = raw.decode("utf-8")
    if not text.strip() or "\x00" in text:
        raise TurnError("invalid-verification-source")
    safe_strings(text)
    return {"relative_path": path, "snapshot_hash": digest(raw), "text": text}


def select(root, selections, receipt_path):
    if len(selections) > 8:
        raise TurnError("verification-source-limit")
    sources = []
    total = 0
    for selection in selections:
        kind, _, path = selection.partition(":")
        parts = path.split("/")
        if (Path(path).suffix.lower() not in EXTENSIONS.get(kind, ())
                or any(not part or part.startswith(".") for part in parts)
                or re.search(r"secret|credential|private[-_]?key|password|token", path, re.I)
                or any(s["relative_path"] == path for s in sources)):
            raise TurnError("invalid-verification-source")
        safe_strings(path)
        source = read_source(root, path)
        total += len(source["text"].encode())
        if total > MAX_BYTES:
            raise TurnError("verification-source-limit")
        sources.append({"kind": kind, "relative_path": path, "snapshot_hash": source["snapshot_hash"]})
    receipt = None
    if receipt_path:
        if not receipt_path.is_absolute() or receipt_path.is_symlink():
            raise TurnError("invalid-verification-receipt")
        receipt_path = receipt_path.resolve(strict=True)
        if (receipt_path.is_relative_to(root) or not receipt_path.is_file()
                or receipt_path.stat().st_size > 32_000):
            raise TurnError("invalid-verification-receipt")
        _, raw = read_current_artifact_bytes(Path("/"), str(receipt_path)[1:])
        if len(raw) > 32_000:
            raise TurnError("invalid-verification-receipt")
        receipt = decode(raw)
        fields = {"schema", "target", "snapshot_hash", "source_snapshots", "version", "conditions",
                  "observed_input", "observed_result", "kind"}
        if isinstance(receipt, dict) and receipt.get("schema") == DEFECT_V2:
            fields.update({"run_id", "component", "runtime_sha256", "interface_result", "persisted_result"})
            if not re.fullmatch("[0-9a-f]{64}", str(receipt.get("runtime_sha256", ""))):
                raise TurnError("invalid-runtime-digest")
        elif not isinstance(receipt, dict) or receipt.get("schema") != DEFECT_V1:
            raise TurnError("invalid-verification-receipt")
        if (set(receipt) != fields
                or not all(isinstance(receipt[k], str) and receipt[k].strip() for k in fields - {"source_snapshots"})
                or receipt["kind"] not in ("owner-observation", "isolated-experiment")
                or receipt["source_snapshots"] != {s["relative_path"]: s["snapshot_hash"] for s in sources}):
            raise TurnError("invalid-verification-receipt")
        safe_strings(receipt)
    return {"sources": sources, "receipt": receipt}


def history(store, run_id, item, selection):
    """Match only primary owner receipts. A reused copy must not extend the original's lifetime."""
    sources = {s["relative_path"]: s["snapshot_hash"] for s in selection["sources"]}
    found = {}
    for prior_id, scope in store.retained_observations(run_id):
        receipt = scope.get("receipt")
        if not receipt or receipt["schema"] != DEFECT_V2:
            continue
        if (receipt["target"] != item["relative_path"] or receipt["snapshot_hash"] != item["snapshot_hash"]
                or receipt["source_snapshots"] != sources or receipt["version"] != selection["history_version"]
                or receipt["runtime_sha256"] != selection["runtime_hash"]):
            continue
        identity = digest(canonical(receipt).encode())
        found.setdefault(identity, {"source_run": prior_id, "receipt": receipt})
        if len(found) > 4:
            raise TurnError("verification-history-ambiguous")
    return list(found.values())


def bind(store, batch, selection):
    receipt = selection["receipt"]
    if receipt and not any(item["relative_path"] == receipt["target"] and
                           item["snapshot_hash"] == receipt["snapshot_hash"] for item in batch["items"]):
        raise TurnError("verification-receipt-target-mismatch")
    for item in batch["items"]:
        run_id = item["child_run_id"]
        observation = receipt if receipt and receipt["target"] == item["relative_path"] else None
        scope = {"sources": selection["sources"], "receipt": observation, "project": selection.get("project", False)}
        if selection.get("history_version"):
            scope["history"] = history(store, run_id, item, selection)
            scope["history_version"] = selection["history_version"]
            scope["runtime_hash"] = selection["runtime_hash"]
        store.save_phase(run_id, "verification-scope", scope)


def documents(root, scope):
    for source in scope["sources"]:
        current = read_source(root, source["relative_path"])
        if current["snapshot_hash"] != source["snapshot_hash"]:
            raise TurnError("verification-source-changed")
        yield dict(current, kind=source["kind"])
    observations = list(scope.get("history", []))
    if scope["receipt"]:
        observations.append({"receipt": scope["receipt"]})
    for entry in observations:
        receipt = entry["receipt"]
        identity = digest(canonical(receipt).encode())
        for field in ("observed_input", "interface_result", "persisted_result", "observed_result"):
            if field not in receipt:
                continue
            text = receipt[field]
            metadata = {key: receipt[key] for key in ("component", "runtime_sha256", "run_id") if key in receipt}
            if "source_run" in entry:
                metadata["source_run"] = entry["source_run"]
            yield {"kind": receipt["kind"], "version": receipt["version"], "field": field,
                   "conditions": receipt["conditions"], "text": text, "snapshot_hash": digest(text.encode()),
                   "observation_id": identity, **metadata}
