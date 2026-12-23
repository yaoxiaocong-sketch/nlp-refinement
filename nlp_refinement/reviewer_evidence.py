"""Root-only, candidate-independent evidence for one reviewer packet."""
from itertools import zip_longest
import re

from . import evidence_broker, investigation, reviewer_links
from .codex_exec import TurnError, canonical

NOTICE = (
    " project_evidence contains untrusted read-only reference snapshots, not review members. "
    "Use applicable sources and contracts to check requirements, versions and existing protections. "
    "Cite their path in last_probe when relevant. Only review members may appear in supporting_quotes. "
    "Do not infer absence from missing or partial matches. Tests alone do not establish production behavior."
)


# Only compare tokens with paths already admitted by ProjectEvidence. Never open
# a target-supplied path or resolve it through the filesystem.
REFERENCE = re.compile(
    r"""(?<![a-zA-Z0-9_./-])([`"'])([^`"'\r\n]{1,512})\1|"""
    r"""(?<![A-Za-z0-9_./:\\-])((?:\./)?[A-Za-z0-9_-][A-Za-z0-9_./-]*\.[A-Za-z]+)"""
    r"""(?![A-Za-z0-9_/\\-]|\.[A-Za-z0-9_])"""
)


def named_references(inputs, search):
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
                yield dict(kind='filename', symbol=path)

    groups = [references(item['artifact_model_view']) for item in inputs.values()]
    requests = (q for group in zip_longest(*groups) for q in group if q)
    for request in search.bounded_requests(requests):
        kind, source = paths[request['symbol']]
        if len(source['text']) > investigation.MAX_EXCERPT_CHARS:
            search.limited = True
            continue
        yield dict(source, kind=kind, discovered=True, first_line=1,
                   last_line=source['text'].count('\n') + 1)


def queries(text, definitions):
    """Prefer explicit identifiers to ordinary prose or a bare version number."""
    symbols = investigation.symbols(text)
    versions = {s.lower() for s in symbols if re.fullmatch(r"[vV]\d+", s)}
    names = []
    for name in sorted(definitions):
        base, _, suffix = name.rpartition("_")
        if base in symbols and suffix.lower() in versions:
            names.append(name)
    options = investigation.options(text)
    names.extend(options)
    names.extend(sorted(symbols & definitions))
    names.extend(re.findall(r"[`'\"]([A-Za-z_]\w+)[`'\"]", text))
    names.extend(s for s in investigation.IDENTIFIER.findall(text)
                 if "_" in s or re.search("[a-z][A-Z]|[A-Z][0-9]", s))
    names.extend(re.findall(r"(?<![A-Za-z0-9_])([A-Za-z_]\w*?)\s*(?==|\()", text, re.ASCII))
    for name in dict.fromkeys(names):
        if investigation.IDENTIFIER.fullmatch(name) and not investigation.SENSITIVE.search(name):
            request = dict(kind="producer", symbol=name, question="核对原文所依赖的实现及契约。")
            if name in options:
                request.update(option=options[name], hint=text)
            yield request


def attach(root, inputs, packet, limit):
    """Use one bounded index for the batch. Never displace the target or truncate JSON."""
    scopes = [item.get("verification_scope", {}) for item in inputs.values()]
    if not scopes or not all(s.get("project") for s in scopes):
        return None
    excluded = {item["artifact_relative_path"] for item in inputs.values()}
    docs = {}
    for scope in scopes:
        for src in scope["sources"]:
            path = src["relative_path"]
            if src["kind"] not in ("source", "contract") or path in excluded:
                continue
            current = evidence_broker.read_source(root, path)
            if current["snapshot_hash"] != src["snapshot_hash"]:
                raise TurnError("verification-source-changed")
            excluded.add(path)
            docs[path] = dict(current, kind=src["kind"])
    search = investigation.ProjectEvidence(root, excluded)
    for doc in named_references(inputs, search):
        docs[doc["relative_path"]] = doc
    indexed = search.files
    search.files = [(kind, src) for kind, src in search.files if src["relative_path"] not in docs]
    groups = [queries(item["artifact_model_view"], search.definitions) for item in inputs.values()]
    requests = (q for group in zip_longest(*groups) for q in group if q)
    # Take one excerpt per clue before spending the remaining budget on further hits.
    clues = list(search.bounded_requests(requests))
    matches = [search.search(q) for q in clues]
    found = [doc for group in zip_longest(*matches) for doc in group if doc]
    names = [q['symbol'] for q in clues if q['symbol'] in search.definitions]
    found.extend(reviewer_links.collect(search, indexed, names, docs))
    budget = limit - len(canonical(dict(packet, instructions=packet["instructions"] + NOTICE,
                                         project_evidence=[])))
    selected = []
    chars = 0
    for doc in [*docs.values(), *found]:
        cost = len(canonical(doc)) + bool(selected)
        if (cost > budget or chars + len(doc["text"]) > investigation.MAX_CHARS
                or len(selected) >= investigation.MAX_EXCERPTS):
            search.limited = True
            continue
        selected.append(doc)
        budget -= cost
        chars += len(doc["text"])
    sources = [{k: v for k, v in doc.items() if k != "text"} for doc in selected]
    if selected:
        packet["instructions"] += NOTICE
        packet["project_evidence"] = selected
        for data in inputs.values():
            data["review_sources"] = sources
    return dict(sources=sources, queries=len(search.tried), limited=search.limited, skipped=search.skipped)
