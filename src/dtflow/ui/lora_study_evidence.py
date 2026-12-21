"""Native LoRA Study evidence chart, painted with shared DTFlow color tokens."""

from PySide6.QtCore import QLineF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QLinearGradient, QPainter
from PySide6.QtWidgets import QWidget

from dtflow.ui.theme import load_tokens


def _accepted_bands(points, lane):
    bands = []
    current = None
    for point in points:
        weight, grade = point[0], point[lane]
        if grade == "accepted":
            if current is None:
                current = [weight, weight]
                bands.append(current)
            else:
                current[1] = weight
        elif grade in {"rejected", "uncertain"}:
            current = None
    return bands


def _mix(first, second, share):
    return QColor.fromRgbF(
        *(a * share + b * (1 - share) for a, b in zip(first.getRgbF()[:3], second.getRgbF()[:3], strict=True))
    )


class WeightEvidence(QWidget):
    """Draw the pilot’s direct bands, clipped Discovery halos and judged weights."""

    def __init__(self, card):
        super().__init__()
        self.setFixedHeight(100)
        tokens = load_tokens()
        self._colors = {
            key: QColor(tokens[f"color.{key}"])
            for key in (
                "ratingFidelity5",
                "ratingFidelitySplit",
                "ratingQuality2",
                "ratingQuality4",
                "ratingQuality5",
                "ratingQualitySplit",
                "error",
                "secondary",
            )
        }
        points = [(p["weight"], p["prompt"], p["effect"]) for p in card["points"] if p["weight"] is not None]
        high = max((value for value, _, _ in points), default=1.0)
        self._maximum = max(1.0, high, 1.5)
        self._prompt = _accepted_bands(points, 1)
        self._effect = _accepted_bands(points, 2)
        self._overlap = [
            (max(a, c), min(b, d)) for a, b in self._prompt for c, d in self._effect if max(a, c) <= min(b, d)
        ]
        self._ticks = [
            weight for weight, prompt, effect in points if {prompt, effect} & {"accepted", "rejected", "uncertain"}
        ]
        self._signals = {key: dict(values) for key, values in card["discovery_signals"].items()}
        self._stops = card["discovery_stops"]
        counts = {entry["weight"]: len(entry["contexts"]) for entry in card["estimate_support"]}
        self._estimated = [
            (
                weight,
                min(self._signals.get("prompt", {}).get(weight, 0), self._signals.get("lavender", {}).get(weight, 0))
                + (weight in self._signals.get("plum", {}))
                + max(0, counts.get(weight, 1) - 1),
            )
            for weight in card["estimated_weights"]
        ]
        self.setAccessibleName("Controlled LoRA weight evidence")
        self.setAccessibleDescription(
            f"Prompt bands: {self._prompt}. Effect bands: {self._effect}. Direct overlap: {self._overlap}. "
            f"Estimated weights: {card['estimated_weights']}."
        )
        self.setToolTip(
            "Blue halo: prompt preference. Lavender: visible companion effect. "
            "Plum: companions preserved. Narrow halo: estimated sweet spot. Solid bands: direct refinement."
        )

    def paintEvent(self, _event):
        c = self._colors
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            start, end = 140.0, float(max(141, self.width() - 15))

            def x(weight):
                return start + (end - start) * weight / self._maximum

            def halos(y, height, opacity, signals):
                # Compose within each lane before dimming it as a group, as in the pilot.
                layer = QImage(self.width(), height, QImage.Format.Format_ARGB32_Premultiplied)
                layer.fill(Qt.GlobalColor.transparent)
                overlay = QPainter(layer)
                try:
                    for weight, count, color, stops, falloff in signals:
                        if weight in stops:
                            continue
                        low = max(0, weight - self._maximum * 0.1, *(stop for stop in stops if stop < weight))
                        high = min(
                            self._maximum, weight + self._maximum * 0.1, *(stop for stop in stops if stop > weight)
                        )
                        if high <= low or not count:
                            continue
                        center = QColor(color)
                        center.setAlphaF(1 - falloff**count)
                        clear = QColor(color)
                        clear.setAlpha(0)
                        gradient = QLinearGradient(x(low), 0, x(high), 0)
                        gradient.setColorAt(0, clear)
                        gradient.setColorAt((weight - low) / (high - low), center)
                        gradient.setColorAt(1, clear)
                        overlay.fillRect(QRectF(x(low), 0, x(high) - x(low), height), gradient)
                finally:
                    overlay.end()
                painter.save()
                painter.setOpacity(opacity)
                painter.drawImage(0, y, layer)
                painter.restore()

            band_height, overlap_height = 34, 10
            prompt_y, effect_y = 0, band_height - overlap_height
            for title, y, color in (
                ("Prompt match", prompt_y, c["ratingFidelitySplit"]),
                ("LoRA effect", effect_y, c["ratingQualitySplit"]),
            ):
                painter.setPen(color)
                painter.drawText(QRectF(0, y, start - 8, band_height), Qt.AlignmentFlag.AlignVCenter, title)

            blue = c["ratingFidelity5"]
            lavender = _mix(c["ratingQuality5"], c["ratingFidelitySplit"], 0.7)
            plum = _mix(c["ratingQuality2"], c["error"], 0.6)
            estimated = _mix(blue, c["ratingQualitySplit"], 0.4)

            def signals(lane, color, falloff):
                return [
                    (weight, count, color, self._stops.get(lane, ()), falloff)
                    for weight, count in self._signals.get(lane, {}).items()
                ]

            halos(prompt_y, band_height, 0.55, signals("prompt", blue, 0.5))
            halos(effect_y, band_height, 0.55, signals("plum", plum, 0.35) + signals("lavender", lavender, 0.35))
            barriers = (*self._stops.get("prompt", ()), *self._stops.get("lavender", ()))
            halos(
                effect_y,
                overlap_height,
                0.35,
                [(weight, count, estimated, barriers, 0.5) for weight, count in self._estimated],
            )

            painter.setPen(Qt.PenStyle.NoPen)
            for bands, y, height, color, radius in (
                (self._prompt, prompt_y, band_height, blue, 6),
                (self._effect, effect_y, band_height, c["ratingQuality4"], 6),
                (self._overlap, effect_y, overlap_height, _mix(c["ratingFidelitySplit"], c["ratingQuality5"], 0.35), 0),
            ):
                painter.setBrush(color)
                for low, high in bands:
                    left = x(low) - 5 if low == high else x(low)
                    width = 10 if low == high else x(high) - left
                    painter.drawRoundedRect(QRectF(left, y, width, height), radius, radius)

            axis = effect_y + band_height + 10
            painter.setPen(c["secondary"])
            painter.drawLine(QLineF(start, axis, end, axis))
            right = -1.0
            for weight in self._ticks:
                at = x(weight)
                painter.drawLine(QLineF(at, axis - 3, at, axis + 4))
                label = str(weight)
                width = painter.fontMetrics().horizontalAdvance(label) + 4
                left = at - width / 2
                if left >= right:
                    painter.drawText(QRectF(left, axis + 5, width, 18), Qt.AlignmentFlag.AlignCenter, label)
                    right = left + width
        finally:
            painter.end()
