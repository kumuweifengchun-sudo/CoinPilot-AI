"""指标条件编辑器，供策略研究使用。"""
from PyQt6.QtWidgets import QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit, QVBoxLayout, QWidget

from coinpilot_ai.indicators.catalog import BUILTIN_CATALOG, IndicatorCatalog
from coinpilot_ai.indicators.conditions import validate_condition
from coinpilot_ai.indicators.input_widgets import InputFields
from coinpilot_ai.indicators.models import IndicatorDefinition
from coinpilot_ai.indicators.validation import runtime_instance
from coinpilot_ai.market.intervals import BARS
from coinpilot_ai.ui.common import combo, select_data


class IndicatorConditionDialog(QDialog):
    def __init__(
        self,
        value: dict[str, object] | None = None,
        parent: QWidget | None = None,
        *,
        catalog: IndicatorCatalog = BUILTIN_CATALOG,
    ) -> None:
        super().__init__(parent)
        self.catalog = catalog
        self.condition: dict[str, object] | None = None
        self.setWindowTitle("指标条件")
        self.resize(500, 520)
        value = value or {}
        root = QVBoxLayout(self)
        form = QFormLayout()
        self.bar = combo([(bar, bar) for bar in BARS])
        select_data(self.bar, value.get("bar", "15m"))
        self.kind = QComboBox()
        self.compare_kind = QComboBox()
        for box, spec, fallback in (
            (self.kind, value.get("indicator"), "RSI"),
            (self.compare_kind, self.compare_spec(value).get("indicator"), "EMA"),
        ):
            self.fill_definitions(box, spec, fallback)
        self.params_host = QWidget()
        self.params_form = QVBoxLayout(self.params_host)
        self.compare_params_host = QWidget()
        self.compare_params_form = QVBoxLayout(self.compare_params_host)
        self.line = QComboBox()
        self.compare_line = QComboBox()
        self.op = QComboBox()
        self.threshold = QLineEdit(str(value.get("threshold", "30")))
        self.compare_enabled = QCheckBox("与另一数值输出比较")
        self.compare_enabled.setChecked("compare" in value)
        self.feedback = QLabel("仅已收盘、连续且新鲜的 K 线参与判断；未知值不会触发。")
        self.feedback.setWordWrap(True)
        for title, widget in (
            ("K 线周期", self.bar),
            ("指标版本", self.kind),
            ("参数", self.params_host),
            ("输出", self.line),
            ("关系", self.op),
            ("数值阈值", self.threshold),
            ("比较指标", self.compare_enabled),
            ("另一指标版本", self.compare_kind),
            ("另一指标参数", self.compare_params_host),
            ("另一数值输出", self.compare_line),
        ):
            form.addRow(title, widget)
        root.addLayout(form)
        root.addWidget(self.feedback)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self.rebuild()
        self.rebuild_compare()
        left = value.get("indicator")
        if left is not None:
            self.input_fields.set_values(runtime_instance(left, catalog).inputs)
        right = self.compare_spec(value)
        if right:
            self.compare_input_fields.set_values(runtime_instance(right.get("indicator"), catalog).inputs)
        select_data(self.line, value.get("line", self.line.currentData()))
        select_data(self.compare_line, right.get("line", self.compare_line.currentData()))
        self.sync_output()
        select_data(self.op, value.get("op", "below"))
        self.kind.currentIndexChanged.connect(self.rebuild)
        self.compare_kind.currentIndexChanged.connect(self.rebuild_compare)
        self.line.currentIndexChanged.connect(self.sync_output)
        self.compare_enabled.toggled.connect(self.sync_compare)
        self.sync_compare()

    @staticmethod
    def compare_spec(value: dict[str, object]) -> dict[str, object]:
        right = value.get("compare")
        return right if isinstance(right, dict) else {}

    def fill_definitions(self, box: QComboBox, spec: object, fallback: str) -> None:
        selected = runtime_instance(spec or {"kind": fallback}, self.catalog)
        versions = {(d.id, d.revision): d for d in self.catalog.list()}
        pinned = self.catalog.resolve(selected.definition, selected.definition_revision)
        versions[pinned.id, pinned.revision] = pinned
        for key, definition in sorted(versions.items(), key=lambda pair: pair[1].name):
            if box is self.compare_kind and not any(output.type != "bool" for output in definition.outputs):
                continue
            box.addItem(f"{definition.name} · v{definition.revision}", f"{key[0]}/{key[1]}")
        select_data(box, f"{pinned.id}/{pinned.revision}")

    def definition(self, box: QComboBox) -> IndicatorDefinition:
        value: object = box.currentData()
        if not isinstance(value, str) or "/" not in value:
            raise ValueError("请选择可用指标版本")
        identity, revision = value.rsplit("/", 1)
        return self.catalog.resolve(identity, int(revision))

    def rebuild_fields(
        self,
        box: QComboBox,
        host: QVBoxLayout,
        output_box: QComboBox,
        *,
        numeric: bool = False,
    ) -> InputFields:
        while host.count():
            item = host.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.deleteLater()
        definition = self.definition(box)
        fields = InputFields(definition)
        host.addWidget(fields)
        output_box.blockSignals(True)
        output_box.clear()
        for output in definition.outputs:
            if not numeric or output.type != "bool":
                output_box.addItem(f"{output.title} ({output.type})", output.id)
        output_box.blockSignals(False)
        return fields

    def rebuild(self) -> None:
        self.input_fields = self.rebuild_fields(self.kind, self.params_form, self.line)
        self.params = self.input_fields.fields
        self.sync_output()

    def rebuild_compare(self) -> None:
        self.compare_input_fields = self.rebuild_fields(self.compare_kind, self.compare_params_form, self.compare_line, numeric=True)
        self.compare_params = self.compare_input_fields.fields

    def sync_output(self) -> None:
        definition = self.definition(self.kind)
        output = next((item for item in definition.outputs if item.id == self.line.currentData()), None)
        boolean = output is not None and output.type == "bool"
        old = self.op.currentData()
        self.op.clear()
        for key, label in (("is_true", "为真"), ("is_false", "为假")) if boolean else (
            ("above", "≥"), ("below", "≤"), ("cross_above", "上穿"), ("cross_below", "下穿")
        ):
            self.op.addItem(label, key)
        select_data(self.op, old)
        self.compare_enabled.setEnabled(not boolean)
        if boolean:
            self.compare_enabled.setChecked(False)
        self.sync_compare()

    def sync_compare(self) -> None:
        boolean = self.op.currentData() in ("is_true", "is_false")
        enabled = not boolean and self.compare_enabled.isChecked()
        for widget in (self.compare_kind, self.compare_params_host, self.compare_line):
            widget.setEnabled(enabled)
        self.threshold.setEnabled(not boolean and not enabled)

    def spec(self, box: QComboBox, fields: InputFields) -> dict[str, object]:
        definition = self.definition(box)
        return {"definition": definition.id, "definition_revision": definition.revision, "inputs": fields.values()}

    def save(self) -> None:
        try:
            candidate: dict[str, object] = {
                "metric": "indicator",
                "bar": self.bar.currentData(),
                "indicator": self.spec(self.kind, self.input_fields),
                "line": self.line.currentData(),
                "op": self.op.currentData(),
            }
            if self.compare_enabled.isChecked():
                candidate["compare"] = {
                    "indicator": self.spec(self.compare_kind, self.compare_input_fields),
                    "line": self.compare_line.currentData(),
                }
            elif self.op.currentData() not in ("is_true", "is_false"):
                candidate["threshold"] = self.threshold.text().strip()
            validate_condition(candidate, self.catalog)
        except (ValueError, KeyError) as exc:
            self.feedback.setText(str(exc))
            return
        self.condition = candidate
        self.accept()
