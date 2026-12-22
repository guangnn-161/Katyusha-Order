"""Versioned REGULAR expressions with data and numeric parameters."""
from collections import deque
from dataclasses import dataclass
import re


LEGACY = "legacy"
NUMERIC = "numeric_v1"
DUNE = "dune"
TEMPLATE_MODES = (NUMERIC, DUNE)
LEGACY_OPERATORS = (
    "ts_mean", "ts_rank", "ts_zscore", "ts_delta", "ts_decay_linear", "ts_av_diff", "ts_std_dev",
    "ts_median", "ts_scale", "ts_arg_max", "ts_arg_min", "ts_delay",
)
FIELD_ID = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
STD_VALUES = (3, 4, 5)
CALL = re.compile(r"\b([A-Za-z_]\w*)\(")


@dataclass(frozen=True)
class AlphaTemplate:
    operator: str
    parameter: str | None = "window"
    version: int = 1
    parameter_values: tuple[int | float, ...] = ()
    fixed_parameters: tuple[tuple[str, int | float], ...] = ()
    fixed_positionals: bool = False
    backfill: bool = True
    rank_input: bool = False

    def values(self, windows):
        if self.parameter == "window":
            return windows
        return self.parameter_values if self.parameter is not None else (None,)

    def parameters(self, value):
        primary = {self.parameter: value} if self.parameter is not None else {}
        return {**primary, **dict(self.fixed_parameters)}

    @property
    def simple_window(self):
        return self.parameter == "window" and not self.fixed_parameters and self.backfill and not self.rank_input

    def render(self, data, value, windows):
        if self.parameter == "window":
            valid = type(value) is int and value > 0 and value in windows
        elif self.parameter is None:
            valid = value is None
        else:
            valid = type(value) in (int, float) and value in self.parameter_values
        if not valid:
            raise ValueError(f"Unsupported {self.parameter} for {self.operator}.")
        args = [f"rank({data})" if self.rank_input else data]
        if self.parameter == "window":
            args.append(str(value))
        elif self.parameter is not None:
            args.append(f"{self.parameter}={value:g}")
        args.extend(f"{v:g}" if self.fixed_positionals else f"{name}={v:g}" for name, v in self.fixed_parameters)
        return f"{self.operator}({', '.join(args)})"


TEMPLATES = (
    AlphaTemplate("ts_mean"),
    AlphaTemplate("ts_delta"),
    AlphaTemplate("ts_zscore"),
    AlphaTemplate("ts_rank"),
    AlphaTemplate("ts_decay_linear"),
    AlphaTemplate("ts_std_dev"),
    AlphaTemplate("winsorize", "std", parameter_values=STD_VALUES),
)

DUNE_TEMPLATES = (
    *(AlphaTemplate(operator) for operator in LEGACY_OPERATORS),
    TEMPLATES[-1],
    AlphaTemplate("last_diff_value", backfill=False),
    AlphaTemplate("days_from_last_change", None, backfill=False),
    AlphaTemplate("ts_count_nans", backfill=False),
    AlphaTemplate("ts_decay_exp_window", fixed_parameters=(("factor", 0.5),)),
    AlphaTemplate("kth_element", fixed_parameters=(("k", 2),), fixed_positionals=True, backfill=False),
    AlphaTemplate("inst_tvr", rank_input=True),
    AlphaTemplate("ts_product", rank_input=True),
    AlphaTemplate("hump", "hump", parameter_values=(0.005, 0.01, 0.02), rank_input=True),
    AlphaTemplate("abs", None),
    AlphaTemplate("right_tail", "minimum", parameter_values=(0.7, 0.8, 0.9), rank_input=True),
    AlphaTemplate("left_tail", "maximum", parameter_values=(0.1, 0.2, 0.3), rank_input=True),
)


def available_templates(operator_names, template_set=NUMERIC):
    catalog = DUNE_TEMPLATES if template_set == DUNE else TEMPLATES
    return tuple(template for template in catalog if template.operator in operator_names)


def dune_choices(templates, fields, windows, *, prepare=None):
    """Visit each field once per pass, skipping unusable choices within its turn."""
    if not templates:
        return
    families = tuple((template, template.values(windows)) for template in templates)
    depth = max(len(values) for _, values in families)

    def choices(field, offset):
        cycle, start = divmod(offset, len(families))
        for step in range(depth):
            for i in range(len(families)):
                family = (start + i) % len(families)
                template, values = families[family]
                if step < len(values):
                    value = values[(step + cycle + start + family) % len(values)]
                    choice = (template, field, value) if prepare is None else prepare(template, field, value)
                    if choice is not None:
                        yield choice

    remaining = deque(choices(field, i) for i, field in enumerate(fields))
    while remaining:
        stream = remaining.popleft()
        choice = next(stream, None)
        if choice is not None:
            yield choice
            remaining.append(stream)


def field_expression(field, operator_names):
    field_id = field.get("id")
    if not isinstance(field_id, str) or not FIELD_ID.fullmatch(field_id):
        raise ValueError("Invalid catalog field ID.")
    if field.get("type") == "MATRIX":
        return field_id
    if field.get("type") == "VECTOR" and "vec_avg" in operator_names:
        return f"vec_avg({field_id})"
    raise ValueError("The field requires a supported MATRIX or VECTOR/vec_avg input.")


def _window_call(body, allowed, smoothing_window):
    matches = [match for match in CALL.finditer(body) if match.group(1) in allowed]
    if smoothing_window and matches and matches[0].group(1) == "ts_mean":
        matches = matches[1:]
    for match in matches:
        depth, comma = 1, None
        for index in range(match.end(), len(body)):
            char = body[index]
            if char == "," and depth == 1:
                comma = index
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            if depth == 0:
                if comma is not None and re.fullmatch(r"\s*[0-9]+\s*", body[comma + 1:index]):
                    number = re.search(r"[0-9]+", body[comma + 1:index])
                    return match, comma + 1 + number.start(), comma + 1 + number.end()
                break
    return None


def term_edits(body, term_index, windows, operator_names, *, replacements=(), smoothing_window=None,
               template_set=NUMERIC):
    """Return edits which replace one field, lookback, or compatible operator."""
    templates = available_templates(operator_names, template_set)
    window_templates = tuple(template for template in templates if template.simple_window)
    call = _window_call(body, {template.operator for template in window_templates}, smoothing_window)
    if call is not None:
        match, start, stop = call
        value = int(body[start:stop])
        ordered = sorted(set(windows) | {value})
        index = ordered.index(value)
        for window in ordered[max(0, index - 1):index + 2]:
            if window != value:
                yield {"kind": "window", "term_index": term_index, "before": value, "after": window,
                       "body": body[:start] + str(window) + body[stop:]}
        for template in window_templates:
            if template.operator != match.group(1):
                yield {"kind": "operator", "term_index": term_index, "before": match.group(1),
                       "after": template.operator,
                       "body": body[:match.start(1)] + template.operator + body[match.end(1):]}
    for field, replacement, dataset in replacements:
        match = re.search(rf"\b{re.escape(field)}\b(?!\s*\()", body)
        if match and FIELD_ID.fullmatch(replacement) and replacement != field:
            yield {"kind": "data", "term_index": term_index, "before": field, "after": replacement,
                   "dataset": dataset, "body": body[:match.start()] + replacement + body[match.end():]}
