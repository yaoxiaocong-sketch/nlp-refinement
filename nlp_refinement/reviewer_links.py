"""Static Python leads for A. Never import a target or open a path from its text."""
import ast
from collections import Counter, defaultdict, deque
from pathlib import PurePosixPath
import re

from . import investigation as inv

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)


class _Scope(ast.NodeVisitor):
    """Keep calls in one lexical scope. Any local rebinding makes a name unsafe."""
    def __init__(self):
        self.bound = set()
        self.calls = []
        self.wildcard = False

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.bound.add(node.id)

    def visit_arg(self, node):
        self.bound.add(node.arg)

    def visit_MatchAs(self, node):
        self.bound.add(node.name)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_alias(self, node):
        self.bound.add(node.asname or node.name.split('.')[0])
        self.wildcard |= node.name == '*'

    def visit_ExceptHandler(self, node):
        self.bound.add(node.name)
        self.generic_visit(node)

    def visit_FunctionDef(self, node):
        self.bound.add(node.name)

    visit_AsyncFunctionDef = visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, node):
        pass

    def visit_Call(self, node):
        fn = node.func
        if isinstance(fn, ast.Name):
            self.calls.append((fn.id, None))
        elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
            self.calls.append((fn.value.id, fn.attr))
        self.generic_visit(node)


def _module(path, text):
    # Bound parser work separately from the file scan. Larger/complex modules
    # remain available to the normal excerpt search.
    if len(text) > 32000 or len(re.findall(r'[^\w\s]', text)) > 1200:
        return None
    try:
        body = ast.parse(text).body
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return None
    table = {}
    other = _Scope()

    def bind(name, target):
        table[name] = target if name not in table else None

    try:
        for node in body:
            if isinstance(node, _FUNCTIONS):
                bind(node.name, node)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level <= 1:
                parent = PurePosixPath(path).parent if node.level else PurePosixPath()
                origin = (parent / (node.module.replace('.', '/') + '.py')).as_posix()
                for alias in node.names:
                    if alias.name == '*':
                        return None
                    bind(alias.asname or alias.name, (origin, alias.name))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    target = (alias.name.replace('.', '/') + '.py', None)
                    if '.' in alias.name and not alias.asname:
                        target = None
                    bind(alias.asname or alias.name.split('.')[0], target)
            else:
                other.visit(node)
    except RecursionError:
        return None
    if other.wildcard:
        return None
    for name in other.bound:
        table.pop(name, None)
    return table


def _calls(path, fn, modules):
    scope = _Scope()
    try:
        # Defaults and annotations are evaluated outside the invocation.
        args = fn.args
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if arg is not None:
                scope.visit(arg)
        for node in fn.body:
            scope.visit(node)
    except RecursionError:
        return
    if scope.wildcard:
        return
    for name, attr in scope.calls:
        if name in scope.bound:
            continue
        binding = modules[path].get(name)
        origin = path
        if isinstance(binding, tuple):
            origin, symbol = binding
            if (symbol is None) != (attr is not None):
                continue
            binding = modules.get(origin, {}).get(symbol or attr)
        elif attr is not None:
            continue
        if isinstance(binding, _FUNCTIONS) and not inv.SENSITIVE.search(binding.name):
            yield origin, binding


def definitions(files, names):
    """Breadth first from a unique named entry, with at most two call edges."""
    modules, roots = {}, defaultdict(list)
    declarations = Counter()
    for kind, doc in files:
        path = doc['relative_path']
        if kind != 'source' or not path.endswith('.py'):
            continue
        declarations.update(inv.DEFINITION.findall(doc['text']))
        table = _module(path, doc['text'])
        if not table:
            continue
        modules[path] = table
        for name in names:
            if isinstance(table.get(name), _FUNCTIONS):
                roots[name].append((path, table[name]))
    queue = deque((0, *roots[name][0]) for name in names if len(roots[name]) == 1 and declarations[name] == 1)
    seen = set()
    while queue:
        depth, path, fn = queue.popleft()
        if (path, fn.name) in seen:
            continue
        seen.add((path, fn.name))
        yield dict(kind='definition:' + path, symbol=fn.name, path=path,
                   start=fn.lineno - 1, end=fn.end_lineno)
        if depth < 2:
            for target, callee in _calls(path, fn, modules):
                queue.append((depth + 1, target, callee))


def collect(search, files, names, selected):
    """Use the remaining query and excerpt budgets. Never infer runtime reachability."""
    if not names:
        return
    if len(search.tried) >= inv.MAX_QUERIES:
        search.limited = True
        return
    sources = {doc['relative_path']: doc for kind, doc in files if kind == 'source'}
    for req in search.bounded_requests(definitions(files, names)):
        path, start, end = req['path'], req['start'], req['end']
        if path in selected or any(p == path and a <= start and end <= b for p, a, b in search.seen):
            continue
        doc = sources[path]
        lines = doc['text'].split('\n')
        if len(lines) <= 39:
            start, end = 0, len(lines)
        snippet = '\n'.join(lines[start:end])
        if (len(snippet) > inv.MAX_EXCERPT_CHARS or len(search.seen) >= inv.MAX_EXCERPTS
                or search.chars + len(snippet) > inv.MAX_CHARS):
            search.limited = True
            continue
        search.seen.add((path, start, end))
        search.chars += len(snippet)
        yield dict(doc, kind='source', discovered=True, first_line=start + 1,
                   last_line=end, text=snippet)
