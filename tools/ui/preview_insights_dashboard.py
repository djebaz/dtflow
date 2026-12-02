"""Explicit design review only: render the real Designer dashboard with illustrative data.

Run from the checkout with:
    uv run --frozen python -m tools.ui.preview_insights_dashboard

No Gallery database, provider, generation or user state is opened.
"""

import argparse
from pathlib import Path
from types import SimpleNamespace

from PySide6.QtCore import QFile, QIODevice, Qt
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtUiTools import QUiLoader
from PySide6.QtWidgets import QApplication, QComboBox, QHeaderView, QLabel, QTableWidget, QTableWidgetItem, QWidget

from dtflow.core.rating_analysis import mean, rated
from dtflow.core.rating_insights import size_band_label, size_group
from dtflow.ui.insights_dashboard_charts import (
    CallTimeTrend,
    DistributionTable,
    RangeTrend,
    RatingHistogram,
    ResolutionDistribution,
    ResolutionMeans,
    WeightRangeComparison,
    WeightSetGrid,
    WeightSetMark,
)
from dtflow.ui.rating_charts import Cell, Row, Series, palette
from dtflow.ui.theme import apply_theme, load_tokens

FORM = Path(__file__).resolve().parents[2] / "src" / "dtflow" / "ui" / "forms" / "insights_dashboard.ui"

MINIMUM = 30  # illustrative minimum rated sample; --sparse puts some points below it

# Presentation-only, fictional output counts, not a statistical acceptance fixture.
WEIGHTS = (
    (0.30, (0, 5, 10, 30, 42, 13), (0, 3, 10, 25, 45, 17)),
    (0.40, (0, 3, 7, 18, 45, 27), (0, 3, 6, 15, 41, 35)),
    (0.55, (0, 2, 4, 12, 41, 41), (0, 1, 3, 10, 38, 48)),
    (0.65, (0, 1, 2, 6, 35, 56), (0, 1, 1, 5, 32, 61)),
    (0.75, (0, 1, 2, 5, 33, 59), (0, 1, 1, 5, 31, 62)),
    (0.85, (0, 1, 3, 6, 34, 56), (0, 1, 2, 5, 33, 59)),
    (1.00, (0, 4, 5, 14, 42, 35), (0, 3, 5, 12, 42, 38)),
)
COMBINATIONS = (
    ("CharacterPro 0.65–0.85 + DetailBoost 0.60", (0, 2, 3, 12, 33, 50), (0, 1, 3, 10, 31, 55)),
    ("CharacterPro 0.75 + LightFX 0.75–1.00", (0, 3, 4, 15, 34, 44), (0, 2, 5, 12, 35, 46)),
    ("StyleAnimeXL 0.60 + DetailBoost 0.50", (0, 4, 5, 17, 40, 34), (0, 3, 6, 16, 38, 37)),
)
RESOLUTIONS = (
    ("1024×1536", "2:3", "1.57", (0, 2, 4, 12, 37, 45), (0, 2, 3, 10, 36, 49)),
    ("1024×1024", "1:1", "1.05", (0, 3, 5, 15, 37, 40), (0, 2, 5, 12, 37, 44)),
    ("1536×1024", "3:2", "1.57", (0, 4, 7, 17, 36, 36), (0, 3, 6, 15, 37, 39)),
    ("768×1152", "2:3", "0.88", (0, 5, 10, 19, 36, 30), (0, 4, 9, 18, 36, 33)),
)
STEPS = tuple((x, f, q) for x, (_, f, q) in zip((8, 12, 16, 20, 24, 28, 36), WEIGHTS, strict=True))
GUIDANCE = tuple((x, f, q) for x, (_, f, q) in zip((2, 2.5, 3, 4, 5, 6, 7), WEIGHTS, strict=True))


def _number(counts):
    # Like the app: a dimension below the minimum rated sample shows no mean.
    return f"{mean(counts):.2f}" if rated(counts) >= MINIMUM else "—"


def _counts(f, q):
    return f"{rated(f):,} / {rated(q):,}"


def _share(counts, value):
    return f"{100 * value / rated(counts):.1f}%" if rated(counts) >= MINIMUM else "—"


def _poor(f, q):
    return f"{_share(f, f[1] + f[2])} / {_share(q, q[1] + q[2])}"


def _best(f, q):
    return f"{_share(f, f[5])} / {_share(q, q[5])}"


def _widget(root, cls, name):
    child = root.findChild(cls, name)
    if child is None:
        raise RuntimeError(f"Missing Designer object: {name}")
    return child


def _mount(root, name, chart):
    _widget(root, QWidget, name).layout().addWidget(chart)
    return chart


def _label(root, name, text):
    _widget(root, QLabel, name).setText(text)


def _table(root, name, rows, selected=0):
    table = _widget(root, QTableWidget, name)
    table.setRowCount(len(rows))
    tokens = load_tokens()
    headers = [table.horizontalHeaderItem(i).text() for i in range(table.columnCount())]
    for i, row in enumerate(rows):
        if len(row) != table.columnCount():
            raise ValueError(f"{name}: wrong column count")
        for j, value in enumerate(row):
            cell = QTableWidgetItem(str(value))
            cell.setToolTip(str(value))
            if j:
                cell.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            tone = {"Avg. F": "ratingFidelitySplit", "Avg. Q": "ratingQualitySplit"}.get(headers[j])
            if tone:
                cell.setForeground(QBrush(QColor(tokens[f"color.{tone}"])))
                font = cell.font()
                font.setWeight(QFont.Weight(int(tokens["type.weightEmphasis"])))
                cell.setFont(font)
            table.setItem(i, j, cell)
    table.verticalHeader().hide()
    header = table.horizontalHeader()
    if name == "combinationRankingTable":
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    else:
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    gutter = int(tokens["size.workspaceGutter"].removesuffix("px"))
    table.verticalHeader().setDefaultSectionSize(table.fontMetrics().height() + gutter)
    table.resizeRowsToContents()
    height = header.sizeHint().height() + sum(table.rowHeight(i) for i in range(table.rowCount())) + 2 * gutter
    table.setFixedHeight(height)
    if rows:
        table.selectRow(selected)
    return table


def _trend(root, host, points, title, band, dimensions=("Fidelity", "Quality")):
    chart = _mount(root, host, RangeTrend())
    colors = palette()
    series = []
    for dimension in dimensions:
        index = 1 if dimension == "Fidelity" else 2
        line = Series(
            dimension, colors["accent" if index == 1 else "runStart"], marker="circle" if index == 1 else "diamond"
        )
        for row in points:
            x, counts = row[0], row[index]
            n = rated(counts)
            tip = f"{title} {x:g} · {dimension} {_number(counts)} · n={n:,} (illustrative)"
            line.points.append((x, mean(counts) if n else None, n, n == 0, ("preview", host, x), tip))
        series.append(line)
    chart.configure(title, band, MINIMUM)
    chart.set_data(series, [row[0] for row in points])
    return chart


def _distributions(root, host, rows, heading):
    chart = _mount(root, host, DistributionTable())
    chart.configure((heading, ""), (3, 5) if host == "guidanceRangeDistributionHost" else (2, 5))
    chart.set_rows(
        tuple(Row(("preview", host, label), (Cell(label), Cell(f=f, q=q)), "Illustrative data") for label, f, q in rows)
    )
    return chart


def populate(root, sparse=False):
    if sparse:  # thin data: a few ratings per point, one dimension unrated, one resolution group missing
        global WEIGHTS, GUIDANCE, STEPS, RESOLUTIONS
        WEIGHTS = tuple(
            (x, tuple(n // 12 for n in f), tuple(n // 12 for n in q) if x != 0.55 else (0,) * 6) for x, f, q in WEIGHTS
        )
        STEPS = tuple((x, f, q) for x, (_, f, q) in zip((8, 12, 16, 20, 24, 28, 36), WEIGHTS, strict=True))
        GUIDANCE = tuple((x, f, q) for x, (_, f, q) in zip((2, 2.5, 3, 4, 5, 6, 7), WEIGHTS, strict=True))
        RESOLUTIONS = RESOLUTIONS[:2]
    criterion = _widget(root, QComboBox, "overviewCriterion")
    criterion.addItems(("Balanced — paired F/Q", "Fidelity", "Quality"))
    _widget(root, QComboBox, "loraSelect").addItems(("CharacterPro", "DetailBoost", "LightFX", "StyleAnimeXL"))
    _widget(root, QComboBox, "samplerSelect").addItems(("DPM++ 2M SDE", "Euler a", "UniPC"))
    _label(root, "overviewEvidence", "ILLUSTRATIVE DATA — DESIGN REVIEW ONLY · Observed ratings, not predictions")
    _label(root, "weightRangeSummary", "Best observed weight: 0.65–0.85 (within 0.10★ of the best) · CharacterPro")
    _trend(root, "weightTrendHost", WEIGHTS, "LoRA weight", (0.65, 0.85))
    _table(
        root,
        "weightEvidenceTable",
        [(f"{x:g}", _counts(f, q), _number(f), _number(q), _poor(f, q), _best(f, q)) for x, f, q in WEIGHTS],
        selected=4,
    )
    ranges = _mount(root, "weightRangeComparisonHost", WeightRangeComparison())
    range_rows = (
        ("CharacterPro", 0.65, 0.85, "4.44", "4.50", "300 / 300"),
        ("DetailBoost", 0.50, 0.70, "4.42", "4.50", "98 / 94"),
        ("LightFX", 0.75, 1.00, "4.31", "4.39", "82 / 80"),
        ("StyleAnimeXL", 0.60, 0.60, "4.24", "4.30", "76 / 75"),
    )
    ranges.set_rows(
        (
            ("preview", "weight", name),
            name,
            "Example checkpoint · txt2img · DT+",
            lo,
            hi,
            tuple(
                (x, "poor" if x <= 0.3 else "unknown" if x == 1.2 else "rated")
                for x in sorted({0.2, 0.3, lo, hi, 1.0, 1.2})
            ),
            ((0.2, 0.3),),
            len({0.2, 0.3, lo, hi, 1.0}),
            f,
            q,
            f"Rated F / Q {counts}",
            f"{name} · {lo:g}–{hi:g} · F {f} · Q {q}",
        )
        for name, lo, hi, f, q, counts in range_rows
    )
    ranges.select(("preview", "weight", "CharacterPro"))
    combos = _table(
        root,
        "combinationRankingTable",
        [
            (name, _number(f), _number(q), _counts(f, q), count)
            for (name, f, q), count in zip(COMBINATIONS, (8, 5, 1), strict=True)
        ],
    )
    joint_weights = _mount(root, "combinationWeightsHost", WeightSetGrid())
    weight_sets = _mount(root, "combinationWeightsHost", DistributionTable())
    weight_sets.configure(("Weights", "Ratings F / Q", "Avg. F", "Avg. Q", ""), (4, 3, 2, 2, 7))
    joint_weights.emphasized.connect(weight_sets.emphasize)
    weight_sets.hovered.connect(lambda key: joint_weights.emphasize(key))
    fidelity = _mount(root, "combinationFidelityHost", RatingHistogram("Fidelity"))
    quality = _mount(root, "combinationQualityHost", RatingHistogram("Quality"))

    def select_combination(row, _column, _old_row, _old_column):
        if 0 <= row < len(COMBINATIONS):
            name, f, q = COMBINATIONS[row]
            maximum = RatingHistogram.common_maximum(f, q)
            fidelity.set_distribution(f, maximum)
            quality.set_distribution(q, maximum)
            names = [part.rsplit(" ", 1)[0] for part in name.split(" + ")]
            sets = (
                ((0.8, 1.0), (5, 5, 10, 20, 40, 20), 4.1),
                ((0.6, 1.0), (0, 2, 8, 24, 30, 12), 3.9),
                ((0.8, 0.6), (1, 4, 10, 15, 12, 4), 3.4),
                ((1.0, 1.2), (6, 10, 12, 8, 3, 1), 2.6),
                ((1.2, 1.2), (14, 12, 6, 2, 0, 0), 1.9),
                ((0.4, 0.8), (0, 1, 1, 0, 0, 0), None),
            )
            marks, rows = [], []
            for vector, counts, score in sets:
                key = ("preview", "weightset", name, vector)
                text = " · ".join(f"{w:g}" for w in vector)
                grey = score is None
                tip = f"{text}\nrated {sum(counts)}"
                rows.append(
                    Row(
                        key,
                        (
                            Cell(text, grey=grey, alert=score is not None and score <= 2),
                            Cell(f"{sum(counts)} / {sum(counts)}"),
                            Cell("—" if grey else f"{score:.2f}"),
                            Cell("—" if grey else f"{score:.2f}"),
                            Cell(f=counts, q=counts, grey=grey, grey_q=grey),
                        ),
                        tip,
                    )
                )
                marks.append(WeightSetMark(key, vector, score, sum(counts), tip))
            weight_sets.set_rows(tuple(rows))
            joint_weights.set_data(names[:2] if len(names) >= 2 else names + ["Second LoRA"], marks, "Balanced")
            _label(root, "combinationWeightsTitle", f"Combination #{row + 1} · F {_number(f)} · Q {_number(q)}")
            _label(root, "combinationEvidenceSummary", f"Example checkpoint · Ratings F / Q {_counts(f, q)}")

    combos.currentCellChanged.connect(select_combination)
    select_combination(0, 0, -1, -1)
    _label(root, "resolutionSummary", "Best group: 2:3 · medium")
    labels = [
        f"{ratio} · {size_band_label(band)}"
        for ratio, band in (size_group(*map(int, name.split("×"))) for name, *_ in RESOLUTIONS)
    ]
    sizes = [(*map(int, name.split("×")), rated(f) < MINIMUM) for name, _, _, f, _ in RESOLUTIONS]
    resolution_rows = tuple(
        Row(
            ("preview", "resolution", name),
            (Cell(label), Cell(f=f, q=q)),
            f"Grouped sizes: {name} · rated F / Q {_counts(f, q)}",
        )
        for label, (name, _, _, f, q) in zip(labels, RESOLUTIONS, strict=True)
    )
    resolution_means = _mount(root, "resolutionMeanHost", ResolutionMeans())
    resolution_means.configure(("Image size group", "Mean rating · 1–5"), (4, 5))
    resolution_dist = _mount(root, "resolutionDistributionHost", ResolutionDistribution())
    resolution_dist.configure(("Image size group", ""), (4, 5))
    for chart in (resolution_means, resolution_dist):
        chart.set_sizes(sizes)
        chart.set_rows(resolution_rows)
    _table(
        root,
        "samplerRankingTable",
        [
            ("DPM++ 2M SDE", "8–36", "2–7", "4.11", "4.21", "5.2 s", "700 / 700"),
            ("Euler a", "16–28", "3–6", "4.41", "4.46", "4.2 s", "612 / 600"),
            ("UniPC", "16–28", "3–6", "4.36", "4.44", "4.8 s", "388 / 380"),
        ],
    )
    _label(root, "stepsSummary", "Best observed steps: 20–28 (within 0.10★ of the best) · DPM++ 2M SDE")
    _trend(root, "stepTrendHost", STEPS, "Sampling steps", (20, 28))
    timing = _mount(root, "stepTimeHost", CallTimeTrend())
    times = (2.1, 3.2, 4.1, 5.2, 6.1, 7.0, 9.0)
    timing.set_points(
        tuple(
            SimpleNamespace(
                values=(x,),
                evidence=SimpleNamespace(duration=seconds, timed_attempts=100),
                key=("preview", "step", x),
            )
            for (x, _, _), seconds in zip(STEPS, times, strict=True)
        ),
        [x for x, _, _ in STEPS],
        (20, 28),
    )
    _label(root, "samplingTradeoff", "20 vs 28 steps: 1.8 s/call less time · F 4.43 vs 4.41 · Q 4.51 vs 4.47")
    _label(
        root,
        "samplingEvidenceSummary",
        "Shading marks the rating-supported steps, not a timing optimum. Recorded backend call time, once per attempt.",
    )
    _label(root, "guidanceSummary", "Best observed CFG: 4–6 (within 0.10★ of the best) · DPM++ 2M SDE")
    _trend(root, "guidanceFidelityHost", GUIDANCE, "Guidance (CFG)", (4, 6), ("Fidelity",))
    _trend(root, "guidanceQualityHost", GUIDANCE, "Guidance (CFG)", (4, 6), ("Quality",))
    cfg_table = _mount(root, "guidanceDistributionHost", DistributionTable())
    cfg_table.configure(("CFG", "Ratings F / Q", "Avg. F", "Avg. Q", ""), (2, 3, 2, 2, 7))
    cfg_table.set_rows(
        tuple(
            Row(
                ("preview", "cfg", x),
                (Cell(f"{x:g}"), Cell(_counts(f, q)), Cell(_number(f)), Cell(_number(q)), Cell(f=f, q=q)),
                "Illustrative data",
            )
            for x, f, q in GUIDANCE
        )
    )
    range_groups = []
    for inside in (True, False):
        group = [row for row in GUIDANCE if (4 <= row[0] <= 6) == inside]
        f = tuple(sum(row[1][i] for row in group) for i in range(6))
        q = tuple(sum(row[2][i] for row in group) for i in range(6))
        name = "Within 4–6" if inside else "Outside 4–6"
        name += f" · F {_number(f)} · Q {_number(q)} · n={_counts(f, q)}"
        range_groups.append((name, f, q))
    _distributions(root, "guidanceRangeDistributionHost", range_groups, "Observed group / evidence")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path("tmp/ui-previews/insights-dashboard"))
    parser.add_argument("--width", type=int, default=1600)
    parser.add_argument("--height", type=int, default=900)
    parser.add_argument("--sparse", action="store_true", help="Thin, partly unrated illustrative data")
    parser.add_argument("--interactive", action="store_true", help="Keep the native preview window open after capture")
    args = parser.parse_args()
    app = QApplication([])
    apply_theme(app)
    source = QFile(str(FORM))
    if not source.open(QIODevice.OpenModeFlag.ReadOnly):
        raise OSError(f"Cannot open {FORM}")
    try:
        root = QUiLoader().load(source)
    finally:
        source.close()
    if root is None:
        raise RuntimeError(f"Cannot load {FORM}")
    root.setWindowTitle("DTFlow — Insights design review (illustrative data)")
    populate(root, args.sparse)
    root.resize(args.width, args.height)
    root.show()
    app.processEvents()
    # Resolve native header, frame and QSS padding after the real layout exists.
    # Fit every illustrative table's actual rows, not a guessed viewport height.
    for table in root.findChildren(QTableWidget):
        table.resizeRowsToContents()
        height = sum(table.rowHeight(i) for i in range(table.rowCount()))
        table.setFixedHeight(height + table.height() - table.viewport().height())
    app.processEvents()
    args.out.mkdir(parents=True, exist_ok=True)
    captures = (
        ("01-dashboard-viewport", root),
        ("02-dashboard-full", _widget(root, QWidget, "dashboardContents")),
        ("03-lora-weights", _widget(root, QWidget, "weightsPanel")),
        ("04-lora-combinations", _widget(root, QWidget, "combinationsPanel")),
        ("05-resolution", _widget(root, QWidget, "resolutionPanel")),
        ("06-sampling", _widget(root, QWidget, "samplingPanel")),
        ("07-guidance", _widget(root, QWidget, "guidancePanel")),
    )
    for name, widget in captures:
        path = args.out / f"{name}.png"
        if not widget.grab().save(str(path), "PNG"):
            raise OSError(f"Cannot save {path}")
        print(path.resolve())
    if args.interactive:
        return app.exec()
    root.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
