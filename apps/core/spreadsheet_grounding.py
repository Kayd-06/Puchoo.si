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


def _is_star(node) -> bool:
    return isinstance(node, exp.Star) or (
        isinstance(node, exp.Column) and isinstance(node.this, exp.Star)
    )


def _star_qualifier(node) -> str:
    if isinstance(node, exp.Column) and isinstance(node.this, exp.Star):
        return (node.table or "").lower()
    return ""


def _output_aliases(scope: Scope) -> list[str]:
    """Column names declared by WITH t(a, b) or (SELECT ...) AS t(a, b)."""
    parent = scope.expression.parent
    alias = None
    if isinstance(parent, exp.CTE):
        alias = parent.args.get("alias")
    elif isinstance(parent, exp.Subquery):
        alias = parent.args.get("alias")
    if alias is None:
        return []
    return [column.name.lower() for column in alias.columns]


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

    def source_has_data(source, ancestors) -> bool:
        if isinstance(source, exp.Table):
            return True
        if not isinstance(source, Scope):
            return False
        return any(has_data(output, source, ancestors) for output in source.expression.selects) or any(
            _is_star(output) for output in source.expression.selects
        )

    def star_has_data(node, scope, ancestors) -> bool:
        qualifier = _star_qualifier(node)
        candidates = scope.selected_sources
        if qualifier:
            candidates = {name: source for name, source in candidates.items() if name.lower() == qualifier}
        return any(source_has_data(source, ancestors) for _, source in candidates.values())

    def matching_outputs(source: Scope, column_name: str):
        selects = list(source.expression.selects)
        aliases = _output_aliases(source)
        if aliases:
            return [
                output
                for index, output in enumerate(selects)
                if index < len(aliases) and aliases[index] == column_name
            ], any(_is_star(output) for output in selects)
        matched = [output for output in selects if not _is_star(output) and output.alias_or_name.lower() == column_name]
        return matched, any(_is_star(output) for output in selects)

    def has_data(projection, scope, ancestors=frozenset()):
        key = (id(projection), id(scope))
        if key in ancestors:
            return False
        if _is_star(projection):
            return star_has_data(projection, scope, ancestors | {key})
        if projection.find(exp.Count, exp.Subquery, exp.Exists) is not None:
            return True
        if projection.find(exp.Star) is not None and not isinstance(projection, exp.Column):
            # COUNT(*) and similar aggregates over rows.
            return True
        for column in projection.find_all(exp.Column):
            if isinstance(column.this, exp.Star):
                if star_has_data(column, scope, ancestors | {key}):
                    return True
                continue
            candidates = scope.selected_sources
            if column.table:
                candidates = {name: source for name, source in candidates.items() if name == column.table}
            for _, source in candidates.values():
                if isinstance(source, exp.Table):
                    return True
                if not isinstance(source, Scope):
                    continue
                matched, passes_star = matching_outputs(source, column.name.lower())
                if any(has_data(output, source, ancestors | {key}) for output in matched):
                    return True
                # SELECT * keeps the source column names, so the outer name is a source column.
                if passes_star and star_outputs_have_data(source, ancestors | {key}):
                    return True
        return False

    def star_outputs_have_data(source: Scope, ancestors) -> bool:
        for output in source.expression.selects:
            if _is_star(output) and star_has_data(output, source, ancestors):
                return True
        return False

    branches = root.union_scopes or [root]
    if any(
        branch.expression.selects
        and not any(has_data(projection, branch) for projection in branch.expression.selects)
        for branch in branches
    ):
        return ["Select recorded fields or calculated values instead of returning a hard-coded answer."]

    # Limit: one data-backed value lets the whole SELECT pass, so a constant beside a
    # real column (SELECT 999 AS total, product FROM sales) is not flagged here.
    # The read-only guardrail and the user's approval still gate every query.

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
        (aggregate, scope)
        for scope in scopes
        for projection in scope.expression.selects
        for aggregate in projection.find_all(exp.Sum)
    ]
    if not sums:
        return ["This question requires adding recorded values using SUM."]
    fields = {column.lower() for table in parse_schema(schema) for column in table.columns}
    metric = simple_sum.group("metric")
    matched_columns = fields & SUM_FIELDS[metric]

    def resolve_column(column: exp.Column, scope: Scope, ancestors=frozenset()) -> set[str] | None:
        """Base column names behind a reference, or None when that cannot be decided."""
        key = (id(column), id(scope))
        if key in ancestors:
            return None
        candidates = scope.selected_sources
        if column.table:
            candidates = {name: source for name, source in candidates.items() if name == column.table}
        if not candidates:
            return None
        found: set[str] = set()
        for _, source in candidates.values():
            if isinstance(source, exp.Table):
                found.add(column.name.lower())
                continue
            if not isinstance(source, Scope):
                return None
            matched, passes_star = matching_outputs(source, column.name.lower())
            if passes_star and not matched:
                # The name passes through SELECT *, so it is the same column underneath.
                star_names = resolve_star_column(source, column.name.lower(), ancestors | {key})
                if star_names is None:
                    return None
                found |= star_names
                continue
            if len(matched) != 1 and len(candidates) > 1:
                return None
            if not matched:
                return None
            inner = matched[0].this if isinstance(matched[0], exp.Alias) else matched[0]
            resolved = resolve_expression(inner, source, ancestors | {key})
            if resolved is None:
                return None
            found |= resolved
        return found

    def resolve_star_column(source: Scope, column_name: str, ancestors) -> set[str] | None:
        found: set[str] = set()
        saw_star = False
        for output in source.expression.selects:
            if not _is_star(output):
                continue
            saw_star = True
            qualifier = _star_qualifier(output)
            candidates = source.selected_sources
            if qualifier:
                candidates = {name: item for name, item in candidates.items() if name.lower() == qualifier}
            for _, inner in candidates.values():
                if isinstance(inner, exp.Table):
                    found.add(column_name)
                elif isinstance(inner, Scope):
                    nested = resolve_column(exp.column(column_name), inner, ancestors)
                    if nested is None:
                        return None
                    found |= nested
                else:
                    return None
        return found if saw_star else None

    def resolve_expression(node, scope: Scope, ancestors=frozenset()) -> set[str] | None:
        if isinstance(node, exp.Alias):
            node = node.this
        columns = [node] if isinstance(node, exp.Column) else list(node.find_all(exp.Column))
        if isinstance(node, exp.Column) and isinstance(node.this, exp.Star):
            return None
        if not columns:
            return set()
        found: set[str] = set()
        for column in columns:
            if isinstance(column.this, exp.Star):
                return None
            resolved = resolve_column(column, scope, ancestors)
            if resolved is None:
                return None
            found |= resolved
        return found

    # Skip the check when several columns could represent the same metric.
    if len(matched_columns) == 1:
        resolved_sets = []
        uncertain = False
        for aggregate, scope in sums:
            argument = aggregate.this
            resolved = resolve_expression(argument, scope) if argument is not None else None
            if resolved is None:
                uncertain = True
            else:
                resolved_sets.append(resolved)
        if not uncertain and resolved_sets and not any(names & matched_columns for names in resolved_sets):
            # Only reject when every SUM was traced and none of them reads the metric.
            if all(names for names in resolved_sets):
                return [f"Sum the recorded {next(iter(matched_columns))} field for the requested {metric}."]

    if dimension := simple_sum.group("dimension"):
        known_fields = {column for column in fields if dimension in column.split("_")}
        saw_group = False
        uncertain = False
        matched_group = False
        for scope in scopes:
            group = scope.expression.args.get("group")
            if not group:
                continue
            saw_group = True
            for item in group.expressions:
                target = item
                if isinstance(item, exp.Literal) and not item.is_string and item.is_int:
                    index = int(item.this) - 1
                    selects = scope.expression.selects
                    if 0 <= index < len(selects):
                        target = selects[index]
                    else:
                        uncertain = True
                        continue
                used_alias = False
                if isinstance(item, exp.Column) and not item.table:
                    alias = next(
                        (
                            selected
                            for selected in scope.expression.selects
                            if isinstance(selected, exp.Alias) and selected.alias.lower() == item.name.lower()
                        ),
                        None,
                    )
                    if alias is not None:
                        target = alias
                        used_alias = True
                resolved = resolve_expression(target, scope)
                if resolved is None:
                    uncertain = True
                elif not known_fields or resolved & known_fields:
                    matched_group = True
                elif isinstance(item, exp.Column) and not used_alias:
                    # GROUP BY may name either the alias or the original column.
                    direct = resolve_column(item, scope)
                    if direct is None:
                        uncertain = True
                    elif direct & known_fields:
                        matched_group = True
        if saw_group and not matched_group and not uncertain:
            return [f"Group the summed values by the requested {dimension} field."]
        if not saw_group:
            return [f"Group the summed values by the requested {dimension} field."]
    return []
