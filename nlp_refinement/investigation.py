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


def request_symbols(candidate, documents):
    names = symbols(candidate["statement"] + " " + candidate["evidence"])
    for document in documents.values():
        names.update(symbols(document["text"]))
    return names


def requests_for(row, candidate, documents):
    requests = row.get("requests")
    if not isinstance(requests, list) or len(requests) > 4:
        raise TurnError("invalid-investigation-request", request_error="array-or-limit")
    names = request_symbols(candidate, documents)
    for index, request in enumerate(requests):
        if not isinstance(request, dict) or set(request) != {"kind", "symbol", "question"}:
            reason = "fields"
        elif request["kind"] not in KINDS:
            reason = "kind"
        elif not isinstance(request["symbol"], str) or not IDENTIFIER.fullmatch(request["symbol"]):
            reason = "symbol-format"
        elif request["symbol"] not in names:
            reason = "symbol-unbound"
        elif (not isinstance(request["question"], str) or not request["question"].strip()
              or len(request["question"]) > 500):
            reason = "question"
        else:
            continue
        raise TurnError("invalid-investigation-request", request_error=reason, request_index=index)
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


OPTION = re.compile(r"(?<![\w-])--([A-Za-z][A-Za-z0-9_-]*)(?![\w-])", re.ASCII)


def options(text):
    return {name.replace("-", "_"): "--" + name for name in OPTION.findall(text)
            if IDENTIFIER.fullmatch(name.replace("-", "_")) and not SENSITIVE.search(name)}


def name_rank(path, hint):
    """Only rank already admitted files. Never open a path supplied by a model."""
    if not hint:
        return 2
    if "/" in path and path in hint:
        return 0
    name = path.rsplit("/", 1)[-1]
    if name in hint and re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(name) + r"(?![A-Za-z0-9_-])", hint):
        return 1
    return 2


def linked_uses(lines, uses):
    """Rank local call edges between option users. These are search leads only."""
    if len(uses) < 2:
        return uses
    seen, ambiguous, wanted = set(), set(), set(uses)
    bound, calls = {}, {}
    current = None
    for i, line in enumerate(lines):
        if not line or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            definition = DEFINITION.match(line.removeprefix("async "))
            current = definition[1] if definition else None
            if current in seen:
                ambiguous.add(current)
            if current:
                seen.add(current)
        elif current:
            if i in wanted:
                bound.setdefault(current, i)
            calls.setdefault(current, set()).update(re.findall(r"(?<![.\w])([A-Za-z_]\w*)\s*\(", line))
    for name in ambiguous:
        bound.pop(name, None)
    links = []
    for name, start in bound.items():
        targets = (calls.get(name, set()) & bound.keys()) - {name}
        if targets:
            links.append((-len(targets), start, sorted(bound[t] for t in targets)))
    priority = {}
    for _, index, targets in sorted(links):
        priority[index] = None
        priority.update(dict.fromkeys(targets))
    return [*priority, *(i for i in uses if i not in priority)]


def declaration_windows(lines):
    """Give adjacent flags identical source coordinates for shared deduplication."""
    windows = {}
    group = []
    for i, line in enumerate(lines):
        if "--" not in line or not OPTION.search(line):
            continue
        if group and (i != group[-1] + 1 or i - group[0] > 6):
            group = []
        group.append(i)
        windows[i] = group
    return windows


def option_hits(files, option, symbol, hint=""):
    """Look across the whole eligible index before ranking declarations and consumers."""
    literal = re.compile(r"(?<![\w-])" + re.escape(option) + r"(?![\w-])", re.ASCII)
    field = re.compile(r"(?:\.|\[\s*['\"])" + re.escape(symbol) + r"\b")
    matches = []
    for kind, src in files:
        if symbol not in src["text"] and option not in src["text"]:
            continue
        lines = src["text"].split("\n")
        literals = {i for i, line in enumerate(lines) if literal.search(line)}
        uses = [i for i, line in enumerate(lines) if field.search(line)]
        if not literals and not uses:
            continue
        path = src["relative_path"]
        rank = (kind == "test", name_rank(path, hint), not (literals and uses), not literals,
                path.count("/"), path)
        matches.append((rank, lines, sorted(literals), uses, kind, src))
    for _, lines, literals, uses, kind, src in sorted(matches, key=lambda entry: entry[0]):
        if kind == "source" and literals and src["relative_path"].endswith(".py"):
            uses = linked_uses(lines, uses)
        windows = declaration_windows(lines) if literals else {}
        covered = set()
        for indexes, after in ((literals, 7), (uses, 30)):
            for index in indexes:
                if index in covered:
                    continue
                start, end = max(0, index - 6), min(len(lines), index + after)
                if indexes is literals and index in windows:
                    group = windows[index]
                    left, right = max(0, group[0] - 6), min(len(lines), group[-1] + after)
                    if len("\n".join(lines[left:right])) <= MAX_EXCERPT_CHARS:
                        start, end = left, right
                if len(lines) - end <= 12:
                    end = len(lines)
                if len("\n".join(lines[start:index + 1])) > MAX_EXCERPT_CHARS:
                    start = index
                while end > index + 1 and len("\n".join(lines[start:end])) > MAX_EXCERPT_CHARS:
                    end -= 1
                covered.update(range(start, end))
                yield (src["relative_path"], start, end), dict(
                    src, text="\n".join(lines[start:end]), kind=kind, discovered=True,
                    first_line=start + 1, last_line=end)


# Only compare tokens with paths already admitted by ProjectEvidence. Never open
# a target-supplied path or resolve it through the filesystem.
REFERENCE = re.compile(
    r"""(?<![a-zA-Z0-9_./-])([`"'])([^`"'\r\n]{1,512})\1|"""
    r"""(?<![A-Za-z0-9_./:\\-])((?:\./)?[A-Za-z0-9_-][A-Za-z0-9_./-]*\.[A-Za-z]+)"""
    r"""(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])"""
)


def named_index(search):
    paths, leaves = {}, {}
    for kind, source in search.files:
        if kind not in ('source', 'contract'):
            continue
        path = source['relative_path']
        paths[path] = (kind, source)
        leaf = path.rsplit('/', 1)[-1]
        leaves[leaf] = path if leaf not in leaves else None
    complete = not search.limited and not search.skipped

    def references(text):
        for match in REFERENCE.finditer(text):
            name = match[2] or match[3]
            if '/' in name:
                path = name.removeprefix('./')
            else:
                path = leaves.get(name) if complete else None
            if path in paths:
                yield path

    return paths, references


def initial_queries(candidates, documents, search):
    """Give each candidate a turn before spending the shared query budget."""
    groups = []
    paths, resolve = named_index(search)
    for candidate in candidates:
        text = candidate["statement"] + " " + candidate["evidence"]
        queries = [dict(kind="producer", symbol=name, option=flag, hint=text,
                        question="核对命令参数对应的处理分支和已有保护。")
                   for name, flag in options(text).items()]
        # A module need not mention its own filename. Keep file and symbol
        # lookups independent so a later producer query can still find callers.
        # The quoted action and the reference can be in separate sentences.
        target = documents.get("target", {}).get("text", "")
        for name in dict.fromkeys((*resolve(text), *resolve(target))):
            queries.append(dict(kind="named-" + paths[name][0], symbol=name, hint=text,
                                question="核对原文明示的来源及适用范围。"))
        groups.append(queries + fallback(candidate, documents, search.definitions))
    for group in zip_longest(*groups):
        yield from (request for request in group if request is not None)


class ProjectEvidence:
    """Index eligible text once per investigation. Only matching excerpts leave the root."""

    def __init__(self, root, excluded):
        self.files = []
        self.tried = set()
        self.definitions = set()
        self.limited = False
        self.limits = set()
        self.skipped = 0
        self.seen = set()
        self.chars = 0
        self.deferred = []
        self.pending_hits = {}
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
                    self.mark_limit("files")
                    return
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        self.skipped += 1
                        continue
                    total += info.st_size
                    if total > MAX_BYTES:
                        self.mark_limit("bytes")
                        return
                    safe_strings(path)
                    source = read_source(root, path)
                except (OSError, ValueError):
                    self.skipped += 1
                    continue
                self.files.append((kind, source))
                if kind == "source":
                    self.definitions.update(DEFINITION.findall(source["text"]))

    def mark_limit(self, reason):
        self.limited = True
        self.limits.add(reason)

    def bounded_requests(self, requests):
        queued = set()
        for request in requests:
            key = (request["kind"], request["symbol"])
            if key in self.pending_hits and key not in queued:
                queued.add(key)
                yield request
                continue
            if key in self.tried:
                continue
            if len(self.tried) >= MAX_QUERIES:
                self.mark_limit("queries")
                continue
            self.tried.add(key)
            yield request

    def collect_initial(self, requests, documents, log):
        """Leave one verifier request (up to four queries) room to follow new leads."""
        unique = {}
        for request in requests:
            unique.setdefault((request["kind"], request["symbol"]), request)
        plan = list(unique.values())
        cutoff = MAX_QUERIES - MAX_QUERIES // 4
        self.deferred = plan[cutoff:]
        self.collect(plan[:cutoff], documents, log, initial=True)

    def collect(self, requests, documents, log, *, initial=False):
        selected = list(self.bounded_requests(requests))
        entries = [dict({k: v for k, v in q.items() if k != "hint"}, documents=[]) for q in selected]
        log.extend(entries)

        def lookup(q):
            saved = self.pending_hits.pop((q["kind"], q["symbol"]), None)
            if saved:
                return self.emit(saved)
            return self.search(q, reserve=q if initial else None)

        # Interleave high-contention lookups, leaving the normal small packet order intact.
        if len(selected) * 4 > MAX_EXCERPTS or any("option" in q for q in selected):
            groups = [lookup(q) for q in selected]
            matches = ((i, doc) for group in zip_longest(*groups)
                       for i, doc in enumerate(group) if doc is not None)
        else:
            matches = ((i, doc) for i, q in enumerate(selected) for doc in lookup(q))
        for i, doc in matches:
            ref = f"project{len(documents)}"
            documents[ref] = doc
            entries[i]["documents"].append(ref)

    def search(self, request, *, reserve=None):
        symbol = request["symbol"]
        hint = request.get("hint", request.get("question", ""))
        if request["kind"] == "interface":
            for kind, source in self.files:
                if kind != "source" or source["relative_path"] != symbol:
                    continue
                lines = source["text"].split("\n")
                hits = []
                for start, end in request["spans"]:
                    excerpt = "\n".join(lines[start:end])
                    if len(excerpt) > MAX_EXCERPT_CHARS:
                        self.mark_limit("excerpt-size")
                        continue
                    hits.append(((), (symbol, start, end), dict(source, kind=kind, discovered=True,
                                text=excerpt, first_line=start + 1, last_line=end)))
                    if len(hits) > 4:
                        break
                yield from self.emit(hits, reserve)
                return
            return
        if request["kind"] in ("named-source", "named-contract"):
            # Only select pre-screened snapshots. Never resolve a supplied path.
            hits = []
            for kind, source in self.files:
                path = source["relative_path"]
                if request["kind"] != "named-" + kind or path != symbol:
                    continue
                rank = name_rank(path, hint)
                lines = source["text"].split("\n")
                start = 0
                while start < len(lines):
                    end, size = start, -1
                    while end < len(lines) and size + 1 + len(lines[end]) <= MAX_EXCERPT_CHARS:
                        size += 1 + len(lines[end])
                        end += 1
                    if end == start:
                        self.mark_limit("excerpt-size")
                        start += 1
                        continue
                    if size > 0:
                        key = (rank, path.count("/"), path, start != 0 and end != len(lines), start)
                        hits.append((key, (path, start, end), dict(source, kind=kind, discovered=True,
                                    text="\n".join(lines[start:end]), first_line=start+1, last_line=end)))
                        if len(hits) > 5:
                            hits.sort(key=lambda hit: hit[0])
                            hits.pop()
                    start = end
            yield from self.emit(hits, reserve)
            return
        if request.get("option"):
            hits = []
            matched = False
            for location, doc in option_hits(self.files, request["option"], symbol, hint):
                matched = True
                if len(doc["text"]) > MAX_EXCERPT_CHARS:
                    self.mark_limit("excerpt-size")
                elif not any(p == location[0] and a <= location[1] and b >= location[2]
                             for p, a, b in self.seen):
                    hits.append(((), location, doc))
                if len(hits) > 4:
                    break
            if matched:
                yield from self.emit(hits, reserve)
                return
        pattern = re.compile(r"\b" + re.escape(symbol) + r"\b")
        preferred = {"contract": "contract", "tests": "test"}.get(request["kind"], "source")
        hits = []
        for kind, source in self.files:
            if symbol not in source["text"]:
                continue
            rank = name_rank(source["relative_path"], hint)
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
                    self.mark_limit("excerpt-size")
                    continue
                is_import = line.lstrip().startswith(("import ", "from "))
                hits.append(((kind != preferred, rank, is_import), location, dict(source, text=excerpt, kind=kind,
                             discovered=True, first_line=start + 1, last_line=end)))
                # Scan beyond noisy prefixes while retaining only the best bounded candidates.
                if len(hits) > 5:
                    hits.sort(key=lambda hit: hit[0])
                    hits.pop()
        yield from self.emit(hits, reserve)

    def emit(self, hits, reserve=None):
        # Reserve room for subsequent caller/contract queries even for a frequently tested field.
        if len(hits) > 4:
            self.mark_limit("per-query")
        for _, location, doc in sorted(hits, key=lambda hit: hit[0])[:4]:
            # Interleaved reviewer searches can have overlapping pending hits.
            if location in self.seen:
                continue
            if reserve and (len(self.seen) >= MAX_EXCERPTS - MAX_EXCERPTS // 4
                            or self.chars + len(doc["text"]) > MAX_CHARS - MAX_CHARS // 4):
                key = (reserve["kind"], reserve["symbol"])
                if key not in self.pending_hits:
                    self.deferred.append(reserve)
                self.pending_hits.setdefault(key, []).append(((), location, doc))
                continue
            if len(self.seen) >= MAX_EXCERPTS or self.chars + len(doc["text"]) > MAX_CHARS:
                self.mark_limit("excerpts" if len(self.seen) >= MAX_EXCERPTS else "characters")
                continue
            self.seen.add(location)
            self.chars += len(doc["text"])
            yield doc
