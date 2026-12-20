# ruff: noqa
# fmt: off
# Regenerate from the canonical Designer source at the repository root:
# pyside6-uic --no-autoconnection src/dtflow/ui/forms/lora_selection_row.ui -o src/dtflow/ui/_lora_selection_row_form.py

################################################################################
## Form generated from reading UI file 'lora_selection_row.ui'
##
## Created by: Qt User Interface Compiler version 6.12.1
##
## WARNING! All changes made in this file will be lost when recompiling UI file!
################################################################################

from PySide6.QtCore import (QCoreApplication, QDate, QDateTime, QLocale,
    QMetaObject, QObject, QPoint, QRect,
    QSize, QTime, QUrl, Qt)
from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QCursor,
    QFont, QFontDatabase, QGradient, QIcon,
    QImage, QKeySequence, QLinearGradient, QPainter,
    QPalette, QPixmap, QRadialGradient, QTransform)
from PySide6.QtWidgets import (QApplication, QCheckBox, QHBoxLayout, QLabel,
    QSizePolicy, QSlider, QSpacerItem, QToolButton,
    QVBoxLayout, QWidget)

class Ui_LoraSelectionRow(object):
    def setupUi(self, loraSelectionRow):
        if not loraSelectionRow.objectName():
            loraSelectionRow.setObjectName(u"loraSelectionRow")
        self.loraSelectionRowRootLayout = QVBoxLayout(loraSelectionRow)
        self.loraSelectionRowRootLayout.setSpacing(0)
        self.loraSelectionRowRootLayout.setObjectName(u"loraSelectionRowRootLayout")
        self.loraSelectionRowRootLayout.setContentsMargins(0, 0, 0, 0)
        self.loraSelectionRowLayout = QHBoxLayout()
        self.loraSelectionRowLayout.setSpacing(10)
        self.loraSelectionRowLayout.setObjectName(u"loraSelectionRowLayout")
        self.loraSelectionRowLayout.setContentsMargins(4, 2, 4, 2)
        self.loraSelectionCheck = QCheckBox(loraSelectionRow)
        self.loraSelectionCheck.setObjectName(u"loraSelectionCheck")
        sizePolicy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        sizePolicy.setHorizontalStretch(0)
        sizePolicy.setVerticalStretch(0)
        sizePolicy.setHeightForWidth(self.loraSelectionCheck.sizePolicy().hasHeightForWidth())
        self.loraSelectionCheck.setSizePolicy(sizePolicy)
        self.loraSelectionCheck.setMinimumSize(QSize(120, 0))

        self.loraSelectionRowLayout.addWidget(self.loraSelectionCheck)

        self.loraSelectionSlider = QSlider(loraSelectionRow)
        self.loraSelectionSlider.setObjectName(u"loraSelectionSlider")
        self.loraSelectionSlider.setMinimumSize(QSize(160, 0))
        self.loraSelectionSlider.setMaximumSize(QSize(260, 16777215))
        self.loraSelectionSlider.setOrientation(Qt.Horizontal)
        self.loraSelectionSlider.setMinimum(0)
        self.loraSelectionSlider.setMaximum(60)
        self.loraSelectionSlider.setSingleStep(1)
        self.loraSelectionSlider.setPageStep(10)
        self.loraSelectionSlider.setValue(20)

        self.loraSelectionRowLayout.addWidget(self.loraSelectionSlider)

        self.loraSelectionWeight = QLabel(loraSelectionRow)
        self.loraSelectionWeight.setObjectName(u"loraSelectionWeight")
        self.loraSelectionWeight.setMinimumSize(QSize(32, 0))
        self.loraSelectionWeight.setAlignment(Qt.AlignRight|Qt.AlignVCenter)

        self.loraSelectionRowLayout.addWidget(self.loraSelectionWeight)

        self.loraSelectionAddWeightButton = QToolButton(loraSelectionRow)
        self.loraSelectionAddWeightButton.setObjectName(u"loraSelectionAddWeightButton")
        self.loraSelectionAddWeightButton.setVisible(False)

        self.loraSelectionRowLayout.addWidget(self.loraSelectionAddWeightButton)


        self.loraSelectionRowRootLayout.addLayout(self.loraSelectionRowLayout)

        self.loraSelectionWeightChipsHost = QWidget(loraSelectionRow)
        self.loraSelectionWeightChipsHost.setObjectName(u"loraSelectionWeightChipsHost")
        self.loraSelectionWeightChipsHost.setVisible(False)
        self.loraSelectionWeightChips = QHBoxLayout(self.loraSelectionWeightChipsHost)
        self.loraSelectionWeightChips.setSpacing(4)
        self.loraSelectionWeightChips.setObjectName(u"loraSelectionWeightChips")
        self.loraSelectionWeightChips.setContentsMargins(24, 0, 4, 2)
        self.loraSelectionWeightChipsSpacer = QSpacerItem(0, 0, QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)

        self.loraSelectionWeightChips.addItem(self.loraSelectionWeightChipsSpacer)


        self.loraSelectionRowRootLayout.addWidget(self.loraSelectionWeightChipsHost)


        self.retranslateUi(loraSelectionRow)
    # setupUi

    def retranslateUi(self, loraSelectionRow):
        self.loraSelectionCheck.setText(QCoreApplication.translate("LoraSelectionRow", u"LoRA", None))
        self.loraSelectionWeight.setText(QCoreApplication.translate("LoraSelectionRow", u"1.0", None))
        self.loraSelectionAddWeightButton.setText(QCoreApplication.translate("LoraSelectionRow", u"+", None))
#if QT_CONFIG(tooltip)
        self.loraSelectionAddWeightButton.setToolTip(QCoreApplication.translate("LoraSelectionRow", u"Add this weight to the LoRA's list of weights to try.", None))
#endif // QT_CONFIG(tooltip)
        pass
    # retranslateUi

