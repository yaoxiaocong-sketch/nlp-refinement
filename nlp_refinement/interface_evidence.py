"""Plan bounded lookups of related CLI options in already admitted sources."""
from itertools import islice
import re

from . import investigation as inv

_FIELD = re.compile(r"(?:\.|\[\s*['\"])([A-Za-z_]\w*)\b", re.ASCII)


def clusters(lines, hits):
    """Combine nearby references without joining disjoint source spans."""
    start = end = None
    for i in hits:
        left, right = max(0, i - 4), min(len(lines), i + 12)
        if start is not None and left <= end and len("\n".join(lines[start:right])) <= inv.MAX_EXCERPT_CHARS:
            end = right
            continue
        if start is not None:
            yield start, end
        start, end = left, right
    if start is not None:
        yield start, end


def ranked_spans(lines, names):
    # A field access alone cannot establish which option produced it.
    # Keep both the declarations and the strongest consumption leads.
    refs = {}
    for i, line in enumerate(lines):
        flags = names.intersection(inv.options(line)) if '--' in line else set()
        fields = names.intersection(_FIELD.findall(line))
        if flags or fields:
            refs[i] = flags, fields
    ranked = []
    for start, end in clusters(lines, refs):
        flags, fields = set(), set()
        for i in range(start, end):
            if i in refs:
                flags.update(refs[i][0])
                fields.update(refs[i][1])
        ranked.append((-len(fields), -len(flags), start, end))
    return [(start, end) for _, _, start, end in sorted(ranked)]


def groups(files, hints):
    flags = {flag for text in hints for flag in inv.options(text).values()}
    if not flags:
        return
    matches = []
    for kind, doc in files:
        if kind != 'source' or '--' not in doc['text']:
            continue
        names = {k for k, v in inv.options(doc['text']).items() if v in flags}
        if not names:
            continue
        path = doc['relative_path']
        explicit = min(inv.name_rank(path, hint) for hint in hints)
        consumers = names.intersection(_FIELD.findall(doc['text']))
        rank = (explicit, -len(names), -len(consumers), path.count('/'), path)
        matches.append((rank, names, doc))
    covered = set()
    for rank, names, doc in sorted(matches):
        if names <= covered and rank[0] != 0:
            continue
        covered.update(names)
        spans = ranked_spans(doc['text'].split('\n'), names)
        yield dict(kind='interface', symbol=doc['relative_path'], spans=spans, breadth=len(names))


def collect(search, inputs):
    hints = [d['artifact_model_view'] for d in inputs.values()]
    # Share the original budget with named dependencies, calls and other symbols.
    requests = islice(groups(search.files, hints), inv.MAX_QUERIES // 2)
    owners = sorted(search.bounded_requests(requests), key=lambda x: -x['breadth'])
    streams = [iter(search.search(owner)) for owner in owners]
    remaining = inv.MAX_EXCERPTS // 2
    while streams:
        active = []
        for stream in streams:
            if not remaining:
                search.mark_limit('interface-share')
                return
            doc = next(stream, None)
            if doc is not None:
                yield doc
                remaining -= 1
                active.append(stream)
        streams = active
