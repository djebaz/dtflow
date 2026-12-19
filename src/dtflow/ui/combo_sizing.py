"""Closed dropdown sizing from Qt's styled label area."""

from collections.abc import Iterable

from PySide6.QtWidgets import QComboBox, QStyle, QStyleOptionComboBox


def styled_combo_width(combo: QComboBox, labels: Iterable[str]) -> int:
    """Fit the supplied closed labels without setting a popup width."""
    combo.ensurePolished()
    option = QStyleOptionComboBox()
    combo.initStyleOption(option)
    text_width = max((option.fontMetrics.horizontalAdvance(label) for label in labels), default=0) + 8
    option.rect.setWidth(max(combo.sizeHint().width(), text_width))
    field = combo.style().subControlRect(
        QStyle.ComplexControl.CC_ComboBox, option, QStyle.SubControl.SC_ComboBoxEditField, combo
    )
    return option.rect.width() + max(0, text_width - field.width())
