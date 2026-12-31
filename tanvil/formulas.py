"""Workspace formula templates. Substitution is lexical and never evaluates Python."""
import ast
from functools import lru_cache
import keyword
import re

from . import expr

_LIMIT = 256 << 10
_PRIMITIVES = (expr._INPUTS | expr._WINDOWS | expr._UNARY | expr._CALLS | expr._PAIRS |
               expr._TERNARY | {"feature", "cs_neutralize"})
_RESERVED = _PRIMITIVES | {n for n, _, _ in expr._PRESETS} | {"nan", "inf", "infinity"}


def _expand(tree, definitions):
    templates = {n: (p, s) for n, p, s in (*expr._PRESETS, *definitions)}

    class Expand(ast.NodeTransformer):
        bindings = {}
        stack = ()
        calls = 0

        def visit_Name(self, node):
            # Arguments have already been expanded in the caller's lexical scope.
            return self.bindings.get(node.id, node)

        def visit_Call(self, node):
            if not isinstance(node.func, ast.Name) or node.keywords:
                raise ValueError("unsupported factor call")
            name = node.func.id
            node.args = [self.visit(x) for x in node.args]
            if name not in templates:
                return node
            params, body = templates[name]
            self.calls += 1
            if name in self.stack or len(self.stack) >= 16 or self.calls > 64:
                raise ValueError(f"recursive or excessive formula expansion: {name}")
            if len(params) != len(node.args):
                raise ValueError(f"{name} requires {len(params)} arguments")
            outer = self.bindings
            self.bindings = dict(zip(params, node.args))
            self.stack += (name,)
            result = self.visit(expr._parse(body).body)
            self.stack, self.bindings = self.stack[:-1], outer
            return result

    try:
        expand = Expand()
        result = expr._bounded(expand.visit(tree))
        if expand.calls and len(ast.unparse(result)) > 2048:
            raise ValueError("expanded factor exceeds 2048 characters")
        return result
    except RecursionError as exc:
        raise ValueError("excessive formula expansion") from exc


def _identifier(name):
    if (not isinstance(name, str) or not re.fullmatch("[A-Za-z][A-Za-z0-9_]{0,47}", name)
            or keyword.iskeyword(name) or name.lower() in _RESERVED):
        raise ValueError("invalid or reserved formula identifier")
    return name


@lru_cache(maxsize=4)
def _checked(definitions):
    for name, params, body in definitions:
        tree = expr._parse(body)
        functions = {n.func for n in ast.walk(tree) if isinstance(n, ast.Call)}
        variables = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n not in functions}
        if len(set(params)) != len(params) or set(params) - variables:
            raise ValueError(f"duplicate or unused parameter in {name}")
        # Two is both a valid window (including paired windows) and a numeric operand.
        expr._compile_text(f"{name}({','.join('2' for _ in params)})", definitions)
    return definitions


def _validate(entries):
    if not isinstance(entries, dict) or len(entries) > 128:
        raise ValueError("expected up to 128 custom formulas")
    rows = []
    for name, item in entries.items():
        if not isinstance(item, dict) or item.keys() != {"parameters", "expression"}:
            raise ValueError("invalid formula entry")
        params, body = item["parameters"], item["expression"]
        if (not isinstance(params, (tuple, list)) or len(params) > 16
                or not isinstance(body, str) or not 1 <= len(body) <= 2048):
            raise ValueError("invalid formula parameters or body")
        rows.append((_identifier(name), tuple(map(_identifier, params)), body))
    return _checked(tuple(rows))


def _read(root):
    from ._local_json import read_json
    from ._workspace import _inspect
    path = root / "formulas.json"
    if not _inspect(path):
        return {}
    doc = read_json(path, _LIMIT)
    if (not isinstance(doc, dict) or doc.keys() != {"schema_version", "formulas"}
            or type(doc["schema_version"]) is not int or doc["schema_version"] != 1):
        raise ValueError("invalid formula registry")
    return doc["formulas"]


class FormulaRegistry:
    """Named factors use zero parameters. All formulas are called with parentheses."""

    def __init__(self, workspace):
        from ._workspace import Workspace
        self._ws = Workspace(workspace)

    def compile(self, expression):
        from ._workspace import _formula_snapshot
        return expr._compile(expression, _formula_snapshot(self._ws.root))

    def list(self, name=None):
        from ._workspace import _formula_snapshot
        custom = _formula_snapshot(self._ws.root)
        rows = [dict(name=n, parameters=list(p), expression=s, builtin=n in _RESERVED)
                for n, p, s in (*expr._PRESETS, *custom) if name is None or n == name]
        return dict(primitives=sorted(_PRIMITIVES), formulas=rows)

    def register(self, name, expression, parameters=()):
        return self._update(name, dict(expression=expression, parameters=parameters))

    def remove(self, name):
        return self._update(name, None)

    def _update(self, name, item):
        from ._local_json import write_json
        from ._workspace import _inspect, _workspace_lock
        _identifier(name)
        root = self._ws.root
        if _inspect(root,directory=True) is None:
            if item is None:
                raise ValueError("unknown custom formula")
            _validate({name:item})
        with _workspace_lock(root, create=True):
            self._ws.check()
            entries = _read(root)
            _validate(entries)
            if item is None:
                if name not in entries:
                    raise ValueError("unknown custom formula")
                del entries[name]
            else:
                if name in entries:
                    raise ValueError("formula already registered")
                entries[name] = item
            _validate(entries)
            write_json(root / "formulas.json", dict(schema_version=1, formulas=entries), limit=_LIMIT)
            return dict(name=name, registered=item is not None)
