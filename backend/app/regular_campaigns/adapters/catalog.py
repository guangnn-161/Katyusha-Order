"""Read only the field and operator evidence captured for the selected profile."""
from math import isfinite

import validator as V

from ..errors import CampaignError
from ..identity import digest


class Catalog:
    def __init__(self, profile, *, datasets=(), pyramid=None):
        raw = profile.get("proposal_catalog")
        if not raw or not raw.get("operators"):
            raise CampaignError("CATALOG_UNAVAILABLE", "No verified proposal catalog for this profile.", status=404)
        self.version = profile["version"]
        self.fingerprint = digest(raw)
        self.fields = raw["fields"]
        self.dataset_evidence = raw.get("datasets", {})
        self.datasets = set(datasets)
        self.pyramid = pyramid
        signatures = {}
        for definition in raw["operators"]:
            name = definition.split("(", 1)[0].strip()
            signatures[name] = V._parse_signature(name, definition)
        self.registry = V.OperatorRegistry(signatures)
        self.validator = V.Validator(
            self.registry, known_fields=set(self.fields), field_types={
                key: value.get("type", "") for key, value in self.fields.items()
            }, check_unknown_kwargs=True, max_operators=20,
        )

    def field_issue(self, field):
        info = self.fields.get(field)
        if not info or info.get("permitted") is not True:
            return "FIELD_NOT_AVAILABLE"
        if self.datasets and info.get("dataset") not in self.datasets:
            return "DATASET_FILTERED"
        if self.pyramid and self.pyramid not in info.get("pyramids", ()):
            return "PYRAMID_FILTERED"
        dataset = self.dataset_evidence.get(info.get("dataset"), {})
        if type(dataset.get("coverage")) in (int, float) and dataset["coverage"] == 0:
            return "COVERAGE_ZERO"
        coverage = info.get("coverage")
        if type(coverage) not in (int, float) or not isfinite(coverage) or coverage < 0:
            return "COVERAGE_UNKNOWN"
        if coverage == 0:
            return "COVERAGE_ZERO"
        if info.get("type") not in {"MATRIX", "VECTOR"}:
            return "FIELD_TYPE_UNSUPPORTED"
        return None

    def selected(self, fields):
        # A blank selection is limited to the account-scoped catalog keys.
        return list(dict.fromkeys(fields)) if fields else sorted(
            key for key, info in self.fields.items() if info.get("permitted") is True)

    def inspect(self, expression):
        try:
            root = V.parse(expression)
        except (V.ParseError, ValueError, RecursionError):
            return [], "PARSE_ERROR"
        fields = []
        stack = [(root, False)]
        unreduced = False
        while stack:
            node, direct_vector = stack.pop()
            if isinstance(node, V.Ident) and node.name in self.fields:
                fields.append(node.name)
                unreduced |= self.fields[node.name].get("type") == "VECTOR" and not direct_vector
            elif isinstance(node, V.Call):
                reduce = node.name.lower().startswith("vec_")
                stack.extend((arg, reduce and i == 0) for i, arg in reversed(list(enumerate(node.args))))
            elif isinstance(node, V.KwArg):
                stack.append((node.value, False))
            elif isinstance(node, V.Unary):
                stack.append((node.operand, False))
            elif isinstance(node, V.BinOp):
                stack.extend(((node.right, False), (node.left, False)))
            elif isinstance(node, V.Seq):
                stack.extend((item, False) for item in reversed(node.statements))
        fields = list(dict.fromkeys(fields))
        for field in fields:
            if reason := self.field_issue(field):
                return fields, reason
        try:
            issues = self.validator.validate(expression).issues
        except RecursionError:
            return fields, "EXPRESSION_TOO_DEEP"
        if issues:
            code = issues[0].code
            return fields, "MATRIX_VEC" if code == "VEC_BAD_INPUT" and len(fields) == 1 and (
                self.fields[fields[0]]["type"] == "MATRIX") else code
        if unreduced:
            return fields, "VECTOR_NO_REDUCE"
        return fields, None if fields else "NO_VERIFIED_FIELD"
