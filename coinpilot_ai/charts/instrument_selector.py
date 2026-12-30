"""图表合约选择：自选优先，复用已获取的 OKX 合约目录（默认 USDT 永续，直接显示与输入币种名）。"""
from PyQt6.QtCore import QEvent, QSignalBlocker, QTimer, Qt, pyqtSignal
from PyQt6.QtWidgets import QComboBox, QCompleter, QSizePolicy

from coinpilot_ai.ui.qt import require
from coinpilot_ai.trading.models import instrument_id


class InstrumentSelector(QComboBox):
    instrument_selected = pyqtSignal(str)

    def __init__(self, service, instrument, parent=None):
        super().__init__(parent)
        self.service, self.instrument = service, instrument
        self._choices = []
        self.setEditable(True)
        self.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.setMinimumContentsLength(10)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAccessibleName('图表品种')
        editor = require(self.lineEdit())
        editor.setPlaceholderText('输入币种（如 BTC、PEPE），默认 USDT 永续')
        editor.installEventFilter(self)
        require(self.completer()).setCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        require(self.completer()).setFilterMode(Qt.MatchFlag.MatchContains)
        require(self.completer()).setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self.setMaxVisibleItems(12)
        self.activated.connect(lambda _: self.commit())
        editor.returnPressed.connect(self.commit)
        service.updated.connect(self.refresh_choices)
        self.refresh_choices('market')
        self.set_instrument(instrument)

    @staticmethod
    def label(instrument):
        return instrument.removesuffix('-USDT-SWAP')

    def eventFilter(self, a0, a1):
        if a0 is self.lineEdit() and a1 is not None and a1.type() == QEvent.Type.FocusIn:
            # 点击聚焦时自动全选当前币种名，直接键入新币名即可替换。
            QTimer.singleShot(0, require(self.lineEdit()).selectAll)
        return super().eventFilter(a0, a1)

    def refresh_choices(self, kind):
        if kind not in ('market', 'settings', 'selection', 'environment'):
            return
        watchlist = self.service.settings['watchlist']
        choices = list(dict.fromkeys([*watchlist, self.instrument, *sorted(self.service.specs)]))
        if choices == self._choices:
            return
        text, cursor = self.currentText(), require(self.lineEdit()).cursorPosition()
        with QSignalBlocker(self):
            self.clear()
            for instrument in choices:
                self.addItem(self.label(instrument), instrument)
                self.setItemData(self.count()-1, instrument, Qt.ItemDataRole.ToolTipRole)
            self.setEditText(text)
            require(self.lineEdit()).setCursorPosition(cursor)
        self._choices = choices

    def set_instrument(self, instrument):
        self.instrument = instrument
        self.refresh_choices('selection')
        with QSignalBlocker(self):
            self.setCurrentIndex(self.findData(instrument))
            self.setEditText(self.label(instrument))
            require(self.lineEdit()).setCursorPosition(0)
        self.setToolTip(f'{instrument} · OKX USDT 永续\n下拉选择或直接输入币名（默认 USDT 永续），回车确认')

    def commit(self):
        try:
            instrument = instrument_id(self.currentText())
        except ValueError:
            self.set_instrument(self.instrument)
            return
        changed = instrument != self.instrument
        self.set_instrument(instrument)
        if changed:
            self.instrument_selected.emit(instrument)
