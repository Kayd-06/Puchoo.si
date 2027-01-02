"""Conservative evidence checks for model-generated spreadsheet SQL."""

import re

from sqlglot import exp, parse_one
from sqlglot.optimizer.scope import Scope, build_scope

from apps.core.guardrails import sqlglot_dialect
from apps.core.semantic_layer import parse_schema


SUM_FIELDS = {
    "sales": {"sales", "sales_amount", "net_sales", "sales_value"},
    "revenue": {"revenue", "total_revenue", "net_revenue"},
    "expenses": {"expenses", "expense_amount", "total_expenses"},
    "quantity": {"quantity", "qty"},
    "amount": {"amount"},
}


def spreadsheet_feedback(question: str, sql: str, dialect: str, *, schema: str = "") -> list[str]:
    """Check executable SQL after the guardrail has parsed and validated it."""
    root = build_scope(parse_one(sql, read=sqlglot_dialect(dialect)))
    if root is None:
        return ["Read the requested values from the uploaded data."]

    visited = set()

    def sources(scope: Scope):
        if id(scope) in visited:
            return
        visited.add(id(scope))
        yield scope
        for _, source in scope.selected_sources.values():
            if isinstance(source, Scope):
                yield from sources(source)
        for branch in scope.union_scopes:
            yield from sources(branch)
        for subquery in scope.subquery_scopes:
            yield from sources(subquery)

    scopes = list(sources(root))
    if not any(isinstance(source, exp.Table) for scope in scopes for _, source in scope.selected_sources.values()):
        return ["Read the requested values from the uploaded data, including for counts."]

    def has_data(projection, scope, ancestors=frozenset()):
        key = (id(projection), id(scope))
        if key in ancestors:
            return False
        if projection.find(exp.Star, exp.Count, exp.Subquery, exp.Exists) is not None:
            return True
        for column in projection.find_all(exp.Column):
            candidates = scope.selected_sources
            if column.table:
                candidates = {name: source for name, source in candidates.items() if name == column.table}
            for _, source in candidates.values():
                if isinstance(source, exp.Table):
                    return True
                for output in source.expression.selects:
                    if output.alias_or_name.lower() == column.name.lower() and has_data(output, source, ancestors | {key}):
                        return True
        return False

    branches = root.union_scopes or [root]
    if any(
        branch.expression.selects
        and not any(has_data(projection, branch) for projection in branch.expression.selects)
        for branch in branches
    ):
        return ["Select recorded fields or calculated values instead of returning a hard-coded answer."]

    # Inspect the reachable query scopes so a SUM in an unused CTE cannot pass this check.
    # Apply only to unambiguous single-metric phrasing.
    simple_sum = re.fullmatch(
        r"(?:(?:show(?: me)?|what is|calculate|give me) )?(?:the )?(?:total|sum of) "
        r"(?P<metric>sales|revenue|expenses|quantity|amount)"
        r"(?: by (?P<dimension>product|region|city|category))?[?.!]*",
        " ".join(question.lower().split()),
    )
    if not simple_sum:
        return []
    sums = [
        aggregate
        for scope in scopes
        for projection in scope.expression.selects
        for aggregate in projection.find_all(exp.Sum)
    ]
    if not sums:
        return ["This question requires adding recorded values using SUM."]
    fields = {column.lower() for table in parse_schema(schema) for column in table.columns}
    metric = simple_sum.group("metric")
    matched_columns = fields & SUM_FIELDS[metric]
    # Skip the check when several columns could represent the same metric.
    if len(matched_columns) == 1 and not any(
        column.name.lower() in matched_columns
        for aggregate in sums
        for column in aggregate.find_all(exp.Column)
    ):
        return [f"Sum the recorded {matched_columns.pop()} field for the requested {metric}."]
    if dimension := simple_sum.group("dimension"):
        known_fields = {column for column in fields if dimension in column.split("_")}
        for scope in scopes:
            group = scope.expression.args.get("group")
            if group and (not known_fields or any(
                column.name.lower() in known_fields for column in group.find_all(exp.Column)
            )):
                break
        else:
            return [f"Group the summed values by the requested {dimension} field."]
    return []
