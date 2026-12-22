"""Two independent MAP-Elites projections. Replaying ordered trials retains every improvement."""

import math
import re
from app.experiment_core.algorithms import MapElites
from app.experiment_core.repository import structural_features


def axis(label, scale, unit):
    return dict(
        label=label,
        unit=unit,
        bins=[
            dict(lower=i * scale / 8, upper=(i + 1) * scale / 8 if i < 7 else None)
            for i in range(8)
        ],
    )


def elite_map(run_id, kind, trials, fields=()):
    if kind not in ("regular_preview", "regular_live"):
        raise ValueError("Invalid Regular map")
    preview = kind == "regular_preview"
    archive = MapElites()
    axes = [
        axis("Operators" if preview else "Độ phức tạp", 12, "count"),
        axis("Lượt field", 5, "count") if preview else axis("Turnover", 1, "ratio"),
    ]
    changes = []
    allowed = {f["id"] for f in fields}
    for ordinal, row in enumerate(trials, 1):
        expr = row["expression"]
        if preview:
            feature, _ = structural_features(expr)
            x = feature["operator_count"]
            y = sum(t in allowed for t in re.findall(r"[a-zA-Z_]\w*", expr))
            score = row.get("preview_score")
        else:
            if (
                row.get("status") != "done"
                or not row.get("alpha_id")
                or row.get("error")
            ):
                continue
            x, y, score = row.get("complexity"), row.get("turnover"), row.get("fitness")
        if (
            not all(type(v) in (float, int) and math.isfinite(v) for v in [x, y, score])
            or min(x, y) < 0
        ):
            continue
        descriptor = [x / 12, y / (5 if preview else 1)]
        cell = archive._cell(descriptor)
        prev = archive.archive.get(cell)
        entry = dict(
            trial_id=row.get("ordinal", ordinal),
            raw_axes=[x, y],
            score=score,
            score_kind="structure" if preview else "fitness",
            source=row.get("source", "preview" if preview else "brain"),
            details={
                k: row[k]
                for k in (
                    "expression",
                    "settings",
                    "generation",
                    "alpha_id",
                    "phase",
                    "mutation",
                    "parent",
                    "novelty",
                )
                if k in row
            },
        )
        if archive.add(entry, descriptor, score) and prev is not None:
            changes.append(
                dict(cell=list(cell), before=prev, after=archive.archive[cell])
            )
        archive.archive[cell]["cell"] = list(cell)
    return dict(
        run_id=run_id,
        map_kind=kind,
        axes=axes,
        occupied=len(archive.archive),
        elites=sorted(archive.elites(), key=lambda x: x["cell"][::-1]),
        changes=changes,
    )
