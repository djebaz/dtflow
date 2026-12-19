"""Closed dropdown sizing from Qt's styled label area."""

from collections.abc import Iterable

from PySide6.QtWidgets import QComboBox, QStyle, QStyleOptionComboBox


def styled_combo_width(combo: QComboBox, labels: Iterable[str], *, max_width_px: int | None = None) -> int:
    """Fit closed labels, with an optional cap in Qt logical pixels; leave the popup alone."""
    combo.ensurePolished()
    option = QStyleOptionComboBox()
    combo.initStyleOption(option)
    text_width = max((option.fontMetrics.horizontalAdvance(label) for label in labels), default=0) + 8
    option.rect.setWidth(max(combo.sizeHint().width(), text_width))
    field = combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, combo
    )
    width = option.rect.width() + max(0, text_width - field.width())
    return width if max_width_px is None else min(width, max(1, max_width_px))
