"""Compile a deliberately small CQL grammar to SQLite expressions and bound values."""

import json
import math
import re
from dataclasses import dataclass, field

from lark import Lark, Transformer, UnexpectedInput
from lark.exceptions import VisitError

from .domain import LogError, span_ms

PARSER = Lark(r"""
start: expr "|" call | expr | "|"? call |
?expr: conjunction ("or"i conjunction)* -> either
?conjunction: term ("and"i? term)* -> both
?term: ("not"i | "!") term -> negate
     | "(" expr ")"
     | WORD OP value -> compare
     | ESCAPED_STRING -> phrase
     | "*" -> everything
call: WORD "(" [arg ("," arg)*] ")"
?arg: WORD "=" arg -> option
    | call | "[" arg ("," arg)* "]" -> items
    | value
?value: WORD -> bare
      | ESCAPED_STRING -> quoted
OP: "!=" | ">=" | "<=" | ">" | "<" | "="
WORD: /[a-zA-Z0-9_@#.*:+-]+/
%import common.ESCAPED_STRING
%import common.WS
%ignore WS
""", parser="lalr", maybe_placeholders=False)

INDEXED = {
    "@timestamp": "ts_ms", "#repo": "repo", "#service": "service", "#env": "env",
    "event_id": "event_id", "@rawstring": "rawstring", "host": "host", "level": "level",
    "trace_id": "trace_id", "error.type": "error_type", "error.location": "error_location",
    "message": "message",
}


@dataclass
class Call:
    name: str
    args: list


@dataclass
class Plan:
    where: str = "1"
    params: dict = field(default_factory=dict)
    aggregate: Call | None = None

    def bind(self, value: str | int | float) -> str:
        key = f"p{len(self.params)}"
        self.params[key] = value
        return ":" + key

    def column(self, name: str) -> str:
        if not isinstance(name, str) or not re.fullmatch(r"[@#]?[a-zA-Z_][\w.-]{0,127}", name):
            raise LogError("INVALID_QUERY", "expected a field name")
        if name in INDEXED:
            return INDEXED[name]
        path = self.bind(f'$."{name}"')
        return f"json_extract(attrs, {path})"


class Compiler(Transformer):
    def __init__(self):
        super().__init__()
        self.plan = Plan()

    def bare(self, nodes):
        return str(nodes[0])

    def quoted(self, nodes):
        return json.loads(nodes[0])

    def compare(self, nodes):
        name, op, value = nodes
        col = self.plan.column(str(name))
        if op in {"<", ">", "<=", ">="}:
            try:
                num = float(value)
                if not math.isfinite(num):
                    raise ValueError
            except ValueError as exc:
                raise LogError("INVALID_QUERY", "numeric comparison requires a finite number") from exc
            return f"(typeof({col}) IN ('integer','real') AND {col} {op} {self.plan.bind(num)})"
        if "*" in value:
            pattern = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_").replace("*", "%")
            return f"({col} {'NOT LIKE' if op == '!=' else 'LIKE'} {self.plan.bind(pattern)} ESCAPE '\\')"
        lhs = col if name in INDEXED else f"CAST({col} AS TEXT)"
        return f"({lhs} {op} {self.plan.bind(value)})"

    def phrase(self, nodes):
        text = json.loads(nodes[0])
        literal = '"' + text.replace('"', '""') + '"'
        return f"rowid IN (SELECT rowid FROM events_fts WHERE events_fts MATCH {self.plan.bind(literal)})"

    def negate(self, nodes):
        return f"(NOT {nodes[0]})"

    def both(self, nodes):
        return "(" + " AND ".join(nodes) + ")" if len(nodes) > 1 else nodes[0]

    def either(self, nodes):
        return "(" + " OR ".join(nodes) + ")" if len(nodes) > 1 else nodes[0]

    def everything(self, nodes):
        return "1"

    def call(self, nodes):
        return Call(str(nodes[0]), nodes[1:])

    def items(self, nodes):
        return nodes

    def option(self, nodes):
        return (str(nodes[0]), nodes[1])

    def start(self, nodes):
        for node in nodes:
            if isinstance(node, Call):
                self.plan.aggregate = node
            else:
                self.plan.where = node
        return self.plan


def parse(query: str) -> Plan:
    if len(query) > 4096:
        raise LogError("LIMIT_EXCEEDED", "maximum query length is 4096")
    try:
        tree = PARSER.parse(query)
        if sum(1 for _ in tree.iter_subtrees()) > 200:
            raise LogError("LIMIT_EXCEEDED", "query is too complex")
        return Compiler().transform(tree)
    except UnexpectedInput as exc:
        raise LogError("INVALID_QUERY", f"unexpected input at position {exc.pos_in_stream}") from exc
    except VisitError as exc:
        if isinstance(exc.orig_exc, LogError):
            raise exc.orig_exc from exc
        if isinstance(exc.orig_exc, ValueError):
            raise LogError("INVALID_QUERY", "invalid quoted string") from exc
        raise


def metric(plan: Plan, call: Call) -> tuple[str, str]:
    if call.name == "count" and not call.args:
        return "_count", "count(*)"
    if call.name in {"min", "max", "avg"} and len(call.args) == 1:
        col = plan.column(call.args[0])
        return f"{call.name}({call.args[0]})", f"{call.name}({col})"
    raise LogError("UNSUPPORTED_QUERY", f"unsupported aggregate: {call.name}")


def aggregate_sql(plan: Plan, call: Call, series_field: str | None = None) -> tuple[list[str], str, str]:
    """Return output names, SELECT expressions and positional GROUP BY/ORDER BY."""
    names: list[str] = []
    exprs: list[str] = []
    if call.name == "groupBy":
        if len(call.args) != 2 or not isinstance(call.args[1], tuple) or call.args[1][0] != "function":
            raise LogError("INVALID_QUERY", "expected groupBy(fields, function=metrics)")
        fields, (_, metrics) = call.args
        for name in fields if isinstance(fields, list) else [fields]:
            exprs.append(plan.column(name))
            names.append(name)
    elif call.name == "timeChart":
        if any(not isinstance(a, tuple) for a in call.args):
            raise LogError("INVALID_QUERY", "expected timeChart(span=..., function=...)")
        opts = dict(call.args)
        if len(opts) != len(call.args) or opts.keys() - {"span", "function"}:
            raise LogError("INVALID_QUERY", "invalid timeChart options")
        span = opts.get("span", "1m")
        if not isinstance(span, str):
            raise LogError("INVALID_QUERY", "expected a span such as 1m")
        width = plan.bind(span_ms(span))
        names.append("t")
        exprs.append(f"(ts_ms / {width}) * {width}")
        if series_field is not None:
            names.append("series")
            exprs.append(plan.column(series_field))
        metrics = opts.get("function", Call("count", []))
    else:
        metrics = call
    positions = ", ".join(str(i + 1) for i in range(len(names)))
    for func in metrics if isinstance(metrics, list) else [metrics]:
        if not isinstance(func, Call):
            raise LogError("INVALID_QUERY", "expected an aggregate function")
        name, sql = metric(plan, func)
        names.append(name)
        exprs.append(sql)
    if len(set(names)) != len(names):
        raise LogError("INVALID_QUERY", "duplicate output column")
    suffix = f"GROUP BY {positions} ORDER BY {positions}" if positions else ""
    return names, ", ".join(exprs), suffix
