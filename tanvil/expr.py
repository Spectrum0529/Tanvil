"""Bounded factor syntax shared by string and operator expressions."""
import ast
from dataclasses import dataclass, field
from functools import lru_cache, partialmethod
import hashlib
import json
import math
from numbers import Integral, Real
from operator import index

_INPUTS = {"open", "high", "low", "close", "hfq", "volume", "dollar_volume"}
_WINDOWS = {"momentum", "volatility", "sma", "lag", "delta", "ts_min", "ts_max", "ts_sum", "ts_zscore", "ts_rank", "ema",
            "ts_std", "ts_var", "ts_argmax", "ts_argmin", "ts_decay_linear", "ts_skew"}
_PAIRS = {"ts_corr", "ts_cov"}
_TERNARY = {"clip", "where"}
_UNARY = {"neg", "abs", "log", "log1p", "sqrt", "exp", "sign", "cs_rank", "cs_zscore", "cs_demean"}
_OPERATORS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/", ast.Pow: "pow", ast.Gt: ">", ast.Lt: "<",
              ast.GtE: ">=", ast.LtE: "<=", ast.Eq: "==", ast.NotEq: "!=", ast.BitAnd: "&", ast.BitOr: "|"}
_CALLS = {"fillna", "pow", "min", "max", "signed_power", "cs_regress"}
_BINARY = {*_OPERATORS.values(), *_CALLS}
_PRESETS = (("reversal", ("n",), "-momentum(n)"), ("reversal_5", (), "reversal(5)"))
_COMMUTE = {"+", "*", "==", "!=", "&", "|", "min", "max", *_PAIRS}


def _integer_value(value):
    # Some durations register as Integral and convert to ticks via int().
    try:
        return index(value)
    except TypeError as exc:
        raise ValueError("expected an integer operand") from exc


def _window(value, low=1):
    if isinstance(value, Integral) and not isinstance(value, bool):
        size = _integer_value(value)
        if low <= size <= 100000:
            return size
    raise ValueError(f"window must be an integer in [{low}, 100000]")


def _constant(value):
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError("constant is too large") from exc
    if not math.isfinite(number):
        raise ValueError("constant must be finite")
    return repr(number)


def _source(x):
    if isinstance(x, Expr):
        return x.source
    if isinstance(x, Real) and not isinstance(x, bool):
        return _constant(_integer_value(x) if isinstance(x, Integral) else x)
    raise ValueError("expected a factor or numeric operand")


@dataclass(frozen=True, eq=False)
class Expr:
    # Let NumPy scalars defer to reflected operators before a timestamp can
    # turn into its tick count. Match ndarray priority to preserve array dispatch.
    __array_priority__ = 0.
    source: str

    def __post_init__(self):
        if not isinstance(self.source, str) or len(self.source) > 2048:
            raise ValueError("factor expression exceeds 2048 characters")

    def __str__(self):
        return self.source

    def __bool__(self):
        raise TypeError("factor expressions have no scalar truth value")

    def __getattr__(self, name):
        if name in _WINDOWS:
            return lambda window: Expr(f"{name}({self.source},{_window(window)})")
        if name in _PAIRS:
            return lambda y, w: _pair(name, self, y, w)
        if name in _CALLS:
            return lambda other: getattr(F, name)(self, other)
        if name in _UNARY:
            return lambda: Expr(f"{name}({self.source})")
        raise AttributeError(name)

    def __neg__(self):
        return Expr(f"-({self.source})")

    def __abs__(self):
        return self.abs()

    def _binary(self, op, other, *, reverse=False):
        left, right = self.source, _source(other)
        if reverse:
            left, right = right, left
        return Expr(f"({left}){op}({right})")

    __add__ = partialmethod(_binary, "+")
    __sub__ = partialmethod(_binary, "-")
    __mul__ = partialmethod(_binary, "*")
    __truediv__ = partialmethod(_binary, "/")
    __pow__ = partialmethod(_binary, "**")
    __rpow__ = partialmethod(_binary, "**", reverse=True)
    __gt__ = partialmethod(_binary, ">")
    __lt__ = partialmethod(_binary, "<")
    __ge__ = partialmethod(_binary, ">=")
    __le__ = partialmethod(_binary, "<=")

    def clip(self, lo, hi):
        return F.clip(self, lo, hi)

    def fillna(self, value):
        return F.fillna(self, value)

    def cs_neutralize(self, name):
        return F.cs_neutralize(self, name)

    __and__ = partialmethod(_binary, "&")
    __rand__ = partialmethod(_binary, "&", reverse=True)
    __or__ = partialmethod(_binary, "|")
    __ror__ = partialmethod(_binary, "|", reverse=True)
    ne = partialmethod(_binary, "!=")
    eq = partialmethod(_binary, "==")
    __radd__ = partialmethod(_binary, "+", reverse=True)
    __rsub__ = partialmethod(_binary, "-", reverse=True)
    __rmul__ = partialmethod(_binary, "*", reverse=True)
    __rtruediv__ = partialmethod(_binary, "/", reverse=True)


def _feature_name(name):
    if not isinstance(name, str) or not name:
        raise ValueError("expected a feature name")
    return name


def _pair(name, x, y, w):
    return Expr(f"{name}({_source(x)},{_source(y)},{_window(w, 2)})")


class _Fields:
    def where(self, cond, a, b):
        return Expr(f"where({_source(cond)},{_source(a)},{_source(b)})")

    def fillna(self, x, value):
        return Expr(f"fillna({_source(x)},{_source(value)})")

    def clip(self, x, lo, hi):
        return Expr(f"clip({_source(x)},{_source(lo)},{_source(hi)})")

    def ema(self, x, w=None):
        return self.hfq.ema(x) if w is None else Expr(f"ema({_source(x)},{_window(w)})")

    def ts_corr(self, x, y, w):
        return _pair("ts_corr", x, y, w)

    def ts_cov(self, x, y, w):
        return _pair("ts_cov", x, y, w)

    def cs_neutralize(self, x, name):
        return Expr(f"cs_neutralize({_source(x)},{_feature_name(name)!r})")

    def __getattr__(self, name):
        if name in _INPUTS:
            return Expr(name)
        if name in _CALLS:
            return lambda x, y: Expr(f"{name}({_source(x)},{_source(y)})")
        if name in _UNARY:
            return lambda x: Expr(f"{name}({_source(x)})")
        if name in _WINDOWS:
            return lambda x, w: Expr(f"{name}({_source(x)},{_window(w)})")
        raise AttributeError(name)

    def feature(self, name):
        return Expr(f"feature({_feature_name(name)!r})")


F = _Fields()


@dataclass(frozen=True)
class Factor:
    code: tuple
    digest: str
    lookback: int = field(default=0, compare=False, repr=False)


def _digest(code):
    return hashlib.sha256(json.dumps(code, separators=(",", ":")).encode()).hexdigest()


def _arity(op):
    if op in _UNARY or op in _WINDOWS or op == "cs_neutralize":
        return 1
    if op in _BINARY or op in _PAIRS:
        return 2
    if op in _TERNARY:
        return 3
    raise ValueError("unknown factor instruction")


def _display(code):
    """Show a checked postfix program. This is a label, never an input to execution."""
    stack = []
    for op, arg in code:
        if op in _INPUTS:
            stack.append(op)
        elif op == "constant":
            stack.append(arg)
        elif op == "feature":
            stack.append(f"feature({json.dumps(arg, ensure_ascii=False)})")
        else:
            size = _arity(op)
            args = stack[-size:]
            del stack[-size:]
            if op in _BINARY and op not in _CALLS:
                stack.append(f"({args[0]} {op} {args[1]})")
            elif op == "neg":
                stack.append("-" + args[0])
            else:
                if op in _WINDOWS and args == ["hfq"]:
                    args.clear()
                if arg:
                    args.append(json.dumps(arg, ensure_ascii=False) if op == "cs_neutralize" else arg)
                stack.append(f"{op}({', '.join(args)})")
    return stack[0]


def _canonical(program):
    # Only commute complete operands. Never reassociate floating point operations.
    if len(program) > 256:
        raise ValueError("factor program exceeds 256 nodes")
    stack = []
    for op, arg in program:
        extra = 0
        if op in _WINDOWS or op in _PAIRS:
            if not arg.isascii() or not arg.isdecimal():
                raise ValueError("invalid window")
            w = _window(int(arg), 2 if op in _PAIRS else 1)
            if arg != str(w):
                raise ValueError("noncanonical window")
            extra = w - int(op not in {"momentum", "lag", "delta", "volatility"})
        elif op in ("feature", "cs_neutralize"):
            _feature_name(arg)
        elif op == "constant":
            if arg != _constant(arg):
                raise ValueError("noncanonical constant")
        elif arg:
            raise ValueError("unexpected factor argument")
        if op in _INPUTS or op in ("feature", "constant"):
            stack.append(([(op, arg)], 0))
            continue
        count = _arity(op)
        if len(stack) < count:
            raise ValueError("missing factor operand")
        parts = stack[-count:]
        del stack[-count:]
        if op in _COMMUTE and parts[1][0] < parts[0][0]:
            parts.reverse()
        code, lookback = parts[0]
        for right, bars in parts[1:]:
            code.extend(right)
            lookback = max(lookback, bars)
        code.append((op, arg))
        stack.append((code, lookback + extra))
    if len(stack) != 1:
        raise ValueError("invalid factor program")
    code = tuple(stack[0][0])
    return code, _digest(code), stack[0][1]


def compile_factor(expression="momentum(20)", *, workspace=None):
    """Compile causal DSL, optionally expanding one workspace's immutable library snapshot."""
    if workspace is None:
        return _compile(expression, ())
    from .formulas import FormulaRegistry
    return FormulaRegistry(workspace).compile(expression)


def _compile(expression, definitions):
    if isinstance(expression, Factor):
        code = expression.code
        if (not isinstance(expression.digest, str) or not isinstance(code, (list, tuple))
                or len(code) > 256 or any(not isinstance(item, tuple) or len(item) != 2
                or not all(isinstance(s, str) for s in item) for item in code)):
            raise ValueError("invalid serialized factor")
        try:
            return Factor(*_checked_factor(tuple(code), expression.digest))
        except TypeError as exc:
            raise ValueError("invalid serialized factor") from exc
    if isinstance(expression, Expr):
        expression = expression.source
    if not isinstance(expression, str) or len(expression) > 2048:
        raise ValueError("expected a factor expression of up to 2048 characters")
    return Factor(*_compile_text(expression, definitions))


@lru_cache(maxsize=128)
def _checked_factor(code, digest):
    if _digest(code) != digest:
        raise ValueError("factor digest does not match its program")
    return _canonical(code)


def _bounded(tree):
    for i, _ in enumerate(ast.walk(tree)):
        if i >= 256:
            raise ValueError("factor AST exceeds 256 nodes")
    return tree


def _parse(expression):
    try:
        return _bounded(ast.parse(expression.strip(), mode="eval"))
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("invalid factor syntax") from exc


def _emit(program, node):
    match node:
        case ast.Constant(value=value) if type(value) in (int, float):
            instruction = "constant", _constant(value)
        case ast.Name(id=name):
            if name.lower() in ("nan", "inf", "infinity"):
                raise ValueError("constant must be finite")
            instruction = (name, "") if name in _INPUTS else ("feature", name)
        case ast.Call(func=ast.Name(id=name), args=args, keywords=[]):
            match name, args:
                case "feature", [ast.Constant(value=feature)]:
                    instruction = "feature", _feature_name(feature)
                case "cs_neutralize", [x, ast.Constant(value=group)]:
                    _emit(program, x)
                    instruction = name, _feature_name(group)
                case _, [x, y, ast.Constant(value=w)] if name in _PAIRS:
                    _emit(program, x)
                    _emit(program, y)
                    instruction = name, str(_window(w, 2))
                case _, operands if (name in _CALLS and len(operands) == 2
                                     or name in _TERNARY and len(operands) == 3):
                    for operand in operands:
                        _emit(program, operand)
                    instruction = name, ""
                case _, [*inputs, window] if name in _WINDOWS and len(inputs) <= 1:
                    if not isinstance(window, ast.Constant) or type(window.value) is not int or not 1 <= window.value <= 100000:
                        raise ValueError("window must be an integer in [1, 100000]")
                    if inputs:
                        _emit(program, inputs[0])
                    else:
                        program.append(("hfq", ""))
                    instruction = name, str(window.value)
                case _, [operand] if name in _UNARY:
                    _emit(program, operand)
                    instruction = name, ""
                case _:
                    raise ValueError("unsupported factor call")
        case (ast.BinOp(left=left, op=op, right=right)
              | ast.Compare(left=left, ops=[op], comparators=[right])) if type(op) in _OPERATORS:
            _emit(program, left)
            _emit(program, right)
            instruction = _OPERATORS[type(op)], ""
        case ast.UnaryOp(op=ast.USub(), operand=operand):
            _emit(program, operand)
            instruction = "neg", ""
        case _:
            raise ValueError("unsupported factor expression")
    program.append(instruction)


@lru_cache(maxsize=128)
def _compile_text(expression, definitions=()):
    program = []
    tree = _parse(expression)
    if definitions or any(name in expression for name, _, _ in _PRESETS):
        from .formulas import _expand
        tree = _expand(tree, definitions)
    _emit(program, tree.body)
    return _canonical(program)
