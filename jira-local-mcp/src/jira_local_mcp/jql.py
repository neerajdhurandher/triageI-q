"""Parse the local JQL subset; only server-owned SQL fragments reach the compiler."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .domain import FIELDS, JiraError, stamp

TOKEN = re.compile(
    r'''\s+|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|!=|>=|<=|[=<>~(),]|cf\[\d+\]|[\w.-]+''',
    re.I,
)
COLUMNS = {
    "project": "i.project_key", "key": "i.key", "issuetype": "i.issue_type",
    "status": "i.status", "priority": "i.priority", "resolution": "i.resolution",
    "reporter": "i.reporter", "assignee": "i.assignee", "created": "i.created",
    "updated": "i.updated", "resolved": "i.resolution_date", "summary": "i.summary",
    "statuscategory": "(CASE i.status WHEN 'In Progress' THEN 'indeterminate' "
                      "WHEN 'Resolved' THEN 'done' WHEN 'Closed' THEN 'done' ELSE 'new' END)",
}
MULTI = {"labels": ("issue_labels", "label"), "component": ("issue_components", "component")}
NUMERIC = set()
for f in FIELDS:
    for alias in (f"cf[{f.id.removeprefix('customfield_')}]", f.name.lower()):
        COLUMNS[alias] = f"json_extract(i.custom_fields_json, '$.{f.id}')"
        if f.type == "number":
            NUMERIC.add(alias)


@dataclass(frozen=True)
class Predicate:
    field: str
    op: str
    values: tuple[str, ...]


@dataclass(frozen=True)
class Boolean:
    op: str
    left: "Expression"
    right: "Expression | None" = None


Expression = Predicate | Boolean


class Parser:
    def __init__(self, source: str):
        if len(source) > 4096:
            raise JiraError("LIMIT_EXCEEDED", "JQL exceeds 4096 characters")
        self.tokens: list[tuple[str, int]] = []
        pos = 0
        while pos < len(source):
            match = TOKEN.match(source, pos)
            if not match:
                raise JiraError("INVALID_JQL", f"at {pos}: expected a JQL token")
            if not match[0].isspace():
                self.tokens.append((match[0], pos))
            pos = match.end()
        if len(self.tokens) > 160:
            raise JiraError("LIMIT_EXCEEDED", "JQL exceeds 160 tokens")
        self.tokens.append(("", pos))
        self.i = 0

    @property
    def current(self) -> str:
        return self.tokens[self.i][0]

    def accept(self, token: str) -> bool:
        if self.current.upper() != token:
            return False
        self.i += 1
        return True

    def expected(self, text: str) -> JiraError:
        return JiraError("INVALID_JQL", f"at {self.tokens[self.i][1]}: expected {text}")

    def need(self, token: str) -> None:
        if not self.accept(token):
            raise self.expected(token)

    def word(self) -> str:
        s = self.current
        if not s or s in ("=", "!=", "<", ">", "<=", ">=", "~", "(", ")", ","):
            raise self.expected("a field name or value")
        self.i += 1
        return re.sub(r"\\(.)", r"\1", s[1:-1]) if s[0] in "\"'" else s

    def value(self) -> str:
        value = self.word()
        if self.accept("("):
            self.need(")")
            return value + "()"
        return value

    def atom(self) -> Expression:
        if self.accept("NOT"):
            return Boolean("NOT", self.atom())
        if self.accept("("):
            expr = self.disjunction()
            self.need(")")
            return expr
        field = self.word().lower()
        if self.accept("IS"):
            neg = self.accept("NOT")
            self.need("EMPTY")
            return Predicate(field, "IS NOT EMPTY" if neg else "IS EMPTY", ())
        neg = self.accept("NOT")
        if self.accept("IN"):
            self.need("(")
            values = [self.value()]
            while self.accept(","):
                values.append(self.value())
            self.need(")")
            return Predicate(field, "NOT IN" if neg else "IN", tuple(values))
        if neg or self.current not in ("=", "!=", ">", ">=", "<", "<=", "~"):
            raise self.expected("a comparison, IN, or IS EMPTY")
        op = self.current
        self.i += 1
        return Predicate(field, op, (self.value(),))

    def conjunction(self) -> Expression:
        expr = self.atom()
        while self.accept("AND"):
            expr = Boolean("AND", expr, self.atom())
        return expr

    def disjunction(self) -> Expression:
        expr = self.conjunction()
        while self.accept("OR"):
            expr = Boolean("OR", expr, self.conjunction())
        return expr

    def parse(self) -> tuple[Expression | None, list[tuple[str, str]]]:
        expr = self.disjunction() if self.current and self.current.upper() != "ORDER" else None
        order = []
        if self.accept("ORDER"):
            self.need("BY")
            while True:
                field = self.word().lower()
                direction = "DESC" if self.accept("DESC") else "ASC"
                if direction == "ASC":
                    self.accept("ASC")
                order.append((field, direction))
                if not self.accept(","):
                    break
        if self.current:
            raise self.expected("AND, OR, ORDER BY, or end of query")
        return expr, order


def date_value(value: str, now: datetime) -> str:
    match = re.fullmatch(r"-(\d+)([mhdw])", value, re.I)
    units = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    functions = {"now()": now, "startofday()": day,
                 "startofweek()": day - timedelta(days=day.weekday())}
    try:
        if match:
            return stamp(now - timedelta(**{units[match[2].lower()]: int(match[1])}))
        if value.lower() in functions:
            return stamp(functions[value.lower()])
        return stamp(datetime.fromisoformat(value))
    except (OverflowError, ValueError) as exc:
        raise JiraError("INVALID_JQL", f"expected UTC date or relative date, got {value!r}") from exc


def compile_jql(source: str, now: datetime | None = None) -> tuple[str, list[str | int], str]:
    expr, sort = Parser(source).parse()
    params: list[str | int] = []
    anchor = now or datetime.now(UTC)

    def column(field: str) -> str:
        if field not in COLUMNS:
            raise JiraError("UNSUPPORTED_JQL", f"unsupported field: {field}")
        return COLUMNS[field]

    def visit(node: Expression) -> str:
        if isinstance(node, Boolean):
            if node.right is None:
                return f"(NOT {visit(node.left)})"
            return f"({visit(node.left)} {node.op} {visit(node.right)})"
        field, op, values = node.field, node.op, node.values
        if op == "~":
            if field not in ("summary", "text"):
                raise JiraError("UNSUPPORTED_JQL", "~ supports text and summary")
            phrase = '"' + values[0].replace('"', '""') + '"'
            params.append(("summary: " if field == "summary" else "") + phrase)
            return "i.id IN (SELECT rowid FROM issue_text WHERE issue_text MATCH ?)"
        multi = MULTI.get(field)
        col = multi[1] if multi else column(field)
        if op.endswith("EMPTY"):
            if not multi:
                return f"{col} IS {'NOT ' if op == 'IS NOT EMPTY' else ''}NULL"
            prefix = "NOT " if op == "IS EMPTY" else ""
            return f"{prefix}EXISTS (SELECT 1 FROM {multi[0]} WHERE issue_id=i.id)"
        for value in values:
            if field in ("created", "updated", "resolved"):
                params.append(date_value(value, anchor))
            elif field in NUMERIC:
                if not re.fullmatch(r"-?\d{1,18}", value):
                    raise JiraError("INVALID_JQL", f"expected integer, got {value!r}")
                params.append(int(value))
            else:
                params.append(value)
        sql_op = op
        if multi and op in ("!=", "NOT IN"):
            sql_op = "=" if op == "!=" else "IN"
        rhs = "(" + ",".join("?" for _ in values) + ")" if "IN" in op else "?"
        comparison = f"{col} COLLATE NOCASE {sql_op} {rhs}"
        if multi:
            prefix = "NOT " if sql_op != op else ""
            return f"{prefix}EXISTS (SELECT 1 FROM {multi[0]} WHERE issue_id=i.id AND {comparison})"
        return comparison

    where = visit(expr) if expr else "1"
    order = [f"{column(field)} {direction}" for field, direction in sort]
    return where, params, ", ".join([*order, "i.id ASC"])
