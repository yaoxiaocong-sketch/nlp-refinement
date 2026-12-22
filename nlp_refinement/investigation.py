"""Bounded, read-only project searches for the foreground defect verifier."""
from itertools import zip_longest
import os
from pathlib import Path
import re
import stat

from .artifact_inventory import _HARD_EXCLUDED_DIRECTORIES, _HARD_EXCLUDED_FILENAMES
from .codex_exec import TurnError, safe_strings
from .evidence_broker import EXTENSIONS, read_source

MAX_ROUNDS = 3
MAX_FILES = 512
MAX_BYTES = 8_000_000
MAX_EXCERPTS = 16
MAX_QUERIES = 16
MAX_CHARS = 48_000
MAX_EXCERPT_CHARS = 6500
KINDS = ("producer", "callers", "contract", "tests")
IDENTIFIER_BODY = r"[A-Za-z_][A-Za-z_0-9]{1,79}"
IDENTIFIER = re.compile(r"(?<![A-Za-z_0-9])" + IDENTIFIER_BODY + r"(?![A-Za-z_0-9])")
DEFINITION = re.compile(r"\b(?:def|function|func|fn)\s+([A-Za-z_]\w*)\s*\(")
RETURN_CALL = re.compile(r"\breturn\s+(?:await\s+)?(?:[A-Za-z_]\w*\.)*([A-Za-z_]\w*)\s*\(")
SENSITIVE = re.compile(r"secret|credential|private[-_]?key|password|passwd|token|api[-_]?key|^env\b", re.I)
TEST = re.compile(r"(^|[._/-])(tests?|specs?|fixtures?|examples?|samples?|__tests__)([._/-]|$)", re.I)
SKIP = _HARD_EXCLUDED_DIRECTORIES | {"vendor", "target", "coverage", "out", "generated", "Pods"}


def allowed(name):
    return not name.startswith(".") and not SENSITIVE.search(name) and name.isprintable()


def file_kind(path):
    file = Path(path)
    if file.name in _HARD_EXCLUDED_FILENAMES or not allowed(file.name):
        return None
    extension = file.suffix.lower()
    if extension in EXTENSIONS["source"]:
        return "test" if TEST.search(path) or file.stem.endswith(("Test", "Tests", "Spec")) else "source"
    if extension in EXTENSIONS["contract"] and not TEST.search(path):
        if re.search(r"(^|[._/-])(contracts?|schemas?|openapi|swagger|api|interfaces?)([._/-]|$)", path, re.I):
            return "contract"
    return None


def symbols(text):
    return set(IDENTIFIER.findall(text))


def requests_for(row, candidate, documents):
    requests = row.get("requests")
    if not isinstance(requests, list) or len(requests) > 4:
        raise TurnError("invalid-investigation-request")
    names = symbols(candidate["statement"] + " " + candidate["evidence"])
    for document in documents.values():
        names.update(symbols(document["text"]))
    for request in requests:
        if (not isinstance(request, dict) or set(request) != {"kind", "symbol", "question"}
                or request["kind"] not in KINDS or not isinstance(request["symbol"], str)
                or not IDENTIFIER.fullmatch(request["symbol"]) or request["symbol"] not in names
                or not isinstance(request["question"], str) or not request["question"].strip()
                or len(request["question"]) > 500):
            raise TurnError("invalid-investigation-request")
    return requests


def version_gap(evidence, citations, documents):
    """Do not accept a different version's declaration as the sole producer evidence."""
    rule = symbols(evidence)
    versions = {s.lower() for s in rule if re.fullmatch(r"[vV][0-9]+", s)}
    if len(versions) != 1:
        return None
    version = next(iter(versions))
    mixed, precise = set(), set()
    for citation in citations:
        source = documents[citation["document"]]
        if not source.get("discovered") or source["kind"] != "source":
            continue
        if citation["use"] not in ("trigger", "counterevidence"):
            continue
        variants = {}
        for name in DEFINITION.findall(citation["quote"]):
            base, _, suffix = name.rpartition("_")
            if base in rule and re.fullmatch(r"[vV][0-9]+", suffix):
                variants.setdefault(base, set()).add(suffix.lower())
        for base, cited in variants.items():
            (precise if cited == {version} else mixed).add(base)
    if mixed - precise:
        return f"需单独引用 {min(mixed - precise)}_{version} 的生产逻辑，核对当前版本的返回值。"
    return None


def fallback(candidate, documents, definitions):
    # Prefer identifiers in the quoted rule, then symbols introduced by a producer.
    text = candidate["evidence"] + " " + candidate["statement"]
    names = [name for name in sorted(symbols(text)) if "_" in name or re.search("[a-z][A-Z]", name)]
    names.extend(re.findall(r"[`'\"]([A-Za-z_]\w+)[`'\"]", text))
    # A missing key may never occur in the producer. Follow named interfaces
    # without turning every ordinary word in the claim into a project query.
    names.extend(sorted(symbols(text) & definitions))
    # Match a version spelled out by the reviewed rule to an actual declaration.
    # Never invent a binding from the newest version or the verifier's guess.
    rule = symbols(candidate["evidence"])
    versions = {s.lower() for s in rule if re.fullmatch(r"[vV][0-9]+", s)}
    if versions:
        variants = []
        for name in definitions:
            base, _, suffix = name.rpartition("_")
            if base in rule and suffix.lower() in versions:
                variants.append(name)
        names[:0] = sorted(variants)
    for doc in documents.values():
        if doc.get("discovered") and doc["kind"] == "source":
            names.extend(DEFINITION.findall(doc["text"]))
            names.extend(name for name in RETURN_CALL.findall(doc["text"]) if name in definitions)
    if not names:
        names.extend(sorted(symbols(candidate["evidence"]), key=lambda s: (-len(s), s))[:4])
    return [{"kind": "producer", "symbol": name, "question": "核对字段来源、调用点和相关约束。"}
            for name in dict.fromkeys(names) if IDENTIFIER.fullmatch(name)]


def initial_queries(candidates, documents, definitions):
    """Give each candidate a turn before spending the shared query budget."""
    groups = []
    for candidate in candidates:
        text = candidate["evidence"] + " " + candidate["statement"]
        flags = re.findall(r"(?<![\w-])--([A-Za-z][A-Za-z0-9_-]*)", text)
        queries = [{"kind": "producer", "symbol": flag.replace("-", "_"),
                    "question": "核对命令参数对应的处理分支和已有保护。"}
                   for flag in flags if IDENTIFIER.fullmatch(flag.replace("-", "_"))]
        groups.append(queries + fallback(candidate, documents, definitions))
    for group in zip_longest(*groups):
        yield from (request for request in group if request is not None)


class ProjectEvidence:
    """Index eligible text once per investigation. Only matching excerpts leave the root."""

    def __init__(self, root, excluded):
        self.files = []
        self.tried = set()
        self.definitions = set()
        self.limited = False
        self.skipped = 0
        self.seen = set()
        self.chars = 0
        total = 0
        visited = 0

        def inaccessible(error):
            self.skipped += 1

        for directory, dirs, files, fd in os.fwalk(root, follow_symlinks=False, onerror=inaccessible):
            dirs[:] = sorted(d for d in dirs if allowed(d) and d not in SKIP)
            parent = Path(directory).relative_to(root)
            for name in sorted(files):
                path = (parent / name).as_posix()
                kind = file_kind(path)
                if not kind or path in excluded:
                    continue
                visited += 1
                if visited > MAX_FILES:
                    self.limited = True
                    return
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        self.skipped += 1
                        continue
                    total += info.st_size
                    if total > MAX_BYTES:
                        self.limited = True
                        return
                    safe_strings(path)
                    source = read_source(root, path)
                except (OSError, ValueError):
                    self.skipped += 1
                    continue
                self.files.append((kind, source))
                if kind == "source":
                    self.definitions.update(DEFINITION.findall(source["text"]))

    def bounded_requests(self, requests):
        for request in requests:
            key = (request["kind"], request["symbol"])
            if key in self.tried:
                continue
            if len(self.tried) >= MAX_QUERIES:
                self.limited = True
                break
            self.tried.add(key)
            yield request

    def collect(self, requests, documents, log):
        for request in self.bounded_requests(requests):
            refs = []
            for doc in self.search(request):
                ref = f"project{len(documents)}"
                documents[ref] = doc
                refs.append(ref)
            log.append(dict(request, documents=refs))

    def search(self, request):
        symbol = request["symbol"]
        pattern = re.compile(r"\b" + re.escape(symbol) + r"\b")
        preferred = {"contract": "contract", "tests": "test"}.get(request["kind"], "source")
        hits = []
        for kind, source in self.files:
            if symbol not in source["text"]:
                continue
            lines = source["text"].split("\n")
            last = -1
            for index, line in enumerate(lines):
                if index <= last or not pattern.search(line):
                    continue
                start = max(index - 20, 0)
                end = min(index + 19, len(lines))
                location = (source["relative_path"], start, end)
                if request["kind"] == "callers":
                    if re.search(r"\b(?:def|func|function)\s+" + re.escape(symbol) + r"\b", line):
                        continue
                    if not re.search(r"\b" + re.escape(symbol) + r"\s*\(", line):
                        continue
                excerpt = "\n".join(lines[start:end])
                if len(excerpt) > MAX_EXCERPT_CHARS:
                    excerpt = line
                    start, end = index, index + 1
                    location = (source["relative_path"], start, end)
                last = end - 1
                if location in self.seen:
                    continue
                if len(excerpt) > MAX_EXCERPT_CHARS:
                    self.limited = True
                    continue
                is_import = line.lstrip().startswith(("import ", "from "))
                hits.append(((kind != preferred, is_import), location, dict(source, text=excerpt, kind=kind,
                             discovered=True, first_line=start + 1, last_line=end)))
                if len(hits) >= 64:
                    self.limited = True
                    break
            if len(hits) >= 64:
                break
        # Reserve room for subsequent caller/contract queries even for a frequently tested field.
        if len(hits) > 4:
            self.limited = True
        for _, location, doc in sorted(hits, key=lambda hit: hit[0])[:4]:
            # Interleaved reviewer searches can have overlapping pending hits.
            if location in self.seen:
                continue
            if len(self.seen) >= MAX_EXCERPTS or self.chars + len(doc["text"]) > MAX_CHARS:
                self.limited = True
                continue
            self.seen.add(location)
            self.chars += len(doc["text"])
            yield doc
