"""图表交互、历史合并、持久化和无下单权限的回归测试。"""
from coinpilot_ai.ui.qt import require
from copy import deepcopy
import json
import statistics
import time

import pytest
from PyQt6.QtCore import QDateTime, QObject, QPoint, QPointF, Qt, pyqtSignal
from PyQt6.QtNetwork import QNetworkProxy
from PyQt6.QtTest import QTest
from PyQt6.QtGui import QMouseEvent, QWheelEvent
from PyQt6.QtWidgets import QSpinBox, QMenu, QApplication

from coinpilot_ai.core.config import DEFAULT_CONFIG
from coinpilot_ai.charts.canvas import CandleChart
from coinpilot_ai.charts.panel import ChartPanel
from coinpilot_ai.charts.dialogs import ColorButton, DrawingDialog, EmaDialog
from coinpilot_ai.market.candles import CandleStream, valid_candles
from coinpilot_ai.charts.state import OBJECT_NAMES, ChartBook, drawing, ema_values, trade_lines
from coinpilot_ai.charts.position import position_metrics
from coinpilot_ai.market.series import ChartSeries
from coinpilot_ai.market.buffer import CandleBuffer
from coinpilot_ai.application.service import CockpitService
from coinpilot_ai.core.store import Store
from coinpilot_ai.integrations.transport import ApiError
from coinpilot_ai.workbench.window import Workbench


class EmptyVault:
    def read(self, key):
        return None

    def write(self, key, value):
        pass

    def delete(self, key):
        pass


def candles(count=300, begin=1700000000000, interval=900000):
    return [[str(begin+i*interval), str(100+i*.01), str(102+i*.01), str(98+i*.01), str(101+i*.01), str(10+i%17), "0", "0", "1"] for i in range(count)]


def finish_jobs(service):
    deadline = time.monotonic()+15
    while service.io.futures or service.compute.futures:
        QApplication.processEvents()
        QTest.qWait(1)
        assert time.monotonic() < deadline, "后台任务没有完成"


def test_shared_indicator_result_is_reused_for_same_pair_and_revision(service):
    pair = ("BTC-USDT-SWAP", "15m")
    service.candles[pair] = candles(30)
    series = service.chart_feed.get_series(pair)
    spec = {"kind": "RSI", "params": {"period": 14}}
    finish_jobs(service)
    service.chart_feed.indicator(series, spec)
    finish_jobs(service)
    first = service.chart_feed.indicator(series, spec)
    assert service.chart_feed.indicator(series, spec) is first
    service.chart_feed.merge(pair, candles(31))
    second = service.chart_feed.indicator(series, spec)
    assert second is not first and len(second.times) == 31


def test_inactive_cache_is_bounded_without_evicting_monitoring_or_pending(service):
    feed = service.chart_feed
    selected = (service.selected, service.bar)
    chart, indicator, pending = [(f"{name}-USDT-SWAP", "15m") for name in ("ETH", "SOL", "DOGE")]
    service.chart_pairs = {chart}
    service.indicator_pairs = {indicator}
    feed.pending.add((pending, False))
    protected = {selected, chart, indicator, pending}
    for pair in protected:
        feed.merge(pair, candles(5))
        feed.get_series(pair)
    inactive = [(f"COIN{i}-USDT-SWAP", "15m") for i in range(20)]
    for pair in inactive:
        feed.merge(pair, candles(5))
        feed.get_series(pair)
    assert protected <= service.candles.keys()
    assert set(service.candles) - protected == set(inactive[-feed.INACTIVE_PAIR_LIMIT:])
    assert inactive[0] not in feed.series and inactive[0] not in feed.raw_indexes
    assert inactive[0] not in feed.revisions
    # 被淘汰的公开行情可重新加载；当前监控数据不截短。
    feed.merge(inactive[0], candles(6))
    assert len(service.candles[inactive[0]]) == 6
    assert len(service.candles[selected]) == 5
    feed.reset()
    assert len(feed.recent_pairs) == len(service.candles)


def test_candle_memory_window_keeps_history_view_and_live_tail(service, monkeypatch):
    feed = service.chart_feed
    pair = ("BTC-USDT-SWAP", "15m")
    feed.MEMORY_CANDLE_LIMIT = 20
    feed.LIVE_TAIL_LIMIT = 8
    monkeypatch.setattr(service.market_cache, "put", lambda *args, **kwargs: 0)
    rows = candles(40)
    feed.set_view("test", pair, int(rows[5][0]), 5)
    feed.merge(pair, rows)
    kept = service.candles[pair]
    stamps = {int(row[0]) for row in kept}
    assert len(kept) <= 20
    assert int(rows[5][0]) in stamps
    assert [int(row[0]) for row in kept[-8:]] == [int(row[0]) for row in rows[-8:]]


def test_cross_period_indicator_waits_for_source_bar_close(service):
    inst = "BTC-USDT-SWAP"
    begin = 1700000000000
    source = candles(2, begin, 3600000)
    source[0][4] = "100"
    source[1][4] = "200"
    source[1][2] = "201"
    service.candles[(inst, "1H")] = source
    canvas = CandleChart(service)
    canvas.set_context("demo", inst, "15m")
    service.chart_book.save_indicators([{"id": "hourly", "kind": "MA", "params": {"period": 1},
        "bar": "1H", "color": "#abcdef", "width": 1.5, "visible": True}])
    canvas.set_data(candles(8, begin, 900000))
    finish_jobs(service)
    canvas.calculate_indicators()
    finish_jobs(service)
    canvas.calculate_indicators()
    values = canvas.indicator_results[0][1].lines["value"]
    assert values[:3] == (None, None, None)
    assert values[3:7] == (100.0, 100.0, 100.0, 100.0)
    assert values[7] == 200.0
    canvas.deleteLater()


@pytest.fixture
def service(app, tmp_path):
    service = CockpitService(dict(DEFAULT_CONFIG, proxy_enabled=False), tmp_path/"charts.db", tmp_path/"cache", vault=EmptyVault(), autostart=False)
    service.refresh_market = lambda: None
    yield service
    service.close()
    service.deleteLater()
    app.processEvents()


@pytest.fixture
def chart(app, service):
    result = CandleChart(service)
    result.resize(950, 530)
    result.set_context("demo", "BTC-USDT-SWAP", "15m")
    result.set_data(candles())
    result.show()
    app.processEvents()
    yield result
    result.close()
    result.deleteLater()
    app.processEvents()


def drag(chart, start, end):
    QTest.mousePress(chart, Qt.MouseButton.LeftButton, pos=QPoint(*start))
    move = QMouseEvent(QMouseEvent.Type.MouseMove, QPointF(*end), QPointF(*end), Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    chart.mouseMoveEvent(move)
    QTest.mouseRelease(chart, Qt.MouseButton.LeftButton, pos=QPoint(*end))


def test_pan_both_axes_and_new_quotes_keep_manual_view(chart):
    left, low, high = chart.left_time, chart.low, chart.high
    drag(chart, (430, 170), (510, 215))
    assert chart.left_time < left
    assert chart.low > low and chart.high > high
    assert not chart.follow and not chart.auto_scale
    view = chart.left_time, chart.low, chart.high
    chart.set_data(candles(301))
    chart.repaint()
    assert (chart.left_time, chart.low, chart.high) == view
    chart.auto()
    chart.latest()
    assert chart.follow and chart.auto_scale


def test_latest_restores_auto_scale_and_fits_latest_prices(service, app):
    from PyQt6.QtWidgets import QPushButton
    panel = ChartPanel(service)
    panel.resize(950, 530)
    panel.show()
    app.processEvents()
    try:
        rows = []
        begin, interval = 1700000000000, 900000
        for i in range(300):
            base = 11000.0 if i < 150 else 80000.0
            rows.append([str(begin + i * interval), str(base), str(base + 200.0), str(base - 200.0), str(base + 50.0), "10", "0", "0", "1"])
        canvas = panel.canvas
        canvas.set_data(rows)
        canvas.follow = False
        canvas.auto_scale = False
        canvas.left_time = canvas.times[20]
        canvas.low, canvas.high = 10500.0, 11500.0
        canvas.change_view(request_older=False)
        assert not panel.auto_button.isChecked()
        assert canvas.high < 80000.0

        latest_button = next(btn for btn in panel.findChildren(QPushButton) if btn.text() == "最新")
        latest_button.click()
        app.processEvents()

        latest_high, latest_low = float(rows[-1][2]), float(rows[-1][3])
        assert canvas.follow and canvas.auto_scale
        assert panel.auto_button.isChecked()
        assert canvas.left_time == pytest.approx(canvas.times[-1] - (canvas.count - 5) * canvas.interval)
        assert canvas.low <= latest_low and latest_high <= canvas.high
    finally:
        panel.close()
        panel.deleteLater()


def test_time_zoom_anchors_pointer_and_price_axis_reset(chart):
    main, volume = chart.plot_rects()
    pos = QPointF(440, 200)
    before = chart.anchor(pos)[0]
    # 缩放保持光标所在的时间位置，而不是可见区域中心。
    old_index = chart.left_index()+(pos.x()-main.left())/main.width()*chart.count
    fixed = chart.time_at(old_index)
    chart.zoom_time(.7, pos.x())
    new_index = chart.left_index()+(pos.x()-main.left())/main.width()*chart.count
    assert chart.time_at(new_index) == pytest.approx(fixed)
    span = chart.high-chart.low
    x = int(main.right()+35)
    drag(chart, (x, 170), (x, 230))
    assert chart.high-chart.low > span and not chart.auto_scale
    QTest.mouseDClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(x, 170))
    assert chart.auto_scale
    count = chart.count
    drag(chart, (400, int(volume.bottom()+12)), (470, int(volume.bottom()+12)))
    assert chart.count < count


def test_jump_to_date_centers_view_without_linear_history_paging(chart):
    older = chart.times[0]-50_000*chart.interval
    older_requests = []
    chart.history_requested.connect(lambda: older_requests.append(True))
    chart.jump_to_time(older)
    assert chart.left_time+chart.count*chart.interval/2 == older
    assert not chart.follow and not older_requests
    chart.set_data(candles(301))
    assert chart.left_time+chart.count*chart.interval/2 == older
    chart.latest()
    assert chart.follow and chart.left_time > older


def test_date_jump_button_uses_selected_local_time_and_requests_target_range(service, app, monkeypatch):
    from coinpilot_ai.charts import panel as module
    service.api = FakeApi()
    panel = ChartPanel(service)
    panel.resize(950, 530)
    panel.show()
    app.processEvents()
    service.candles[panel.pair] = candles()
    panel.canvas.set_data(service.candles[panel.pair])
    target = panel.canvas.times[0]-1000*panel.canvas.interval
    def accept(dialog):
        dialog.date.setDateTime(QDateTime.fromMSecsSinceEpoch(target))
        return dialog.DialogCode.Accepted
    monkeypatch.setattr(module.DateJumpDialog, "exec", accept)
    try:
        service.running = True
        panel.date_jump_button.click()
        finish_jobs(service)
        assert require(panel.canvas.left_time)+panel.canvas.count*panel.canvas.interval/2 == target
        assert not panel.canvas.follow
        path, _, params = service.api.calls[-1]
        assert path == "/api/v5/market/history-candles"
        assert int(params["after"]) <= require(panel.canvas.left_time)+(panel.canvas.count+1)*panel.canvas.interval
    finally:
        service.running = False
        panel.close()
        panel.deleteLater()
        app.processEvents()


def test_history_prepend_and_resize_keep_time_price_anchors(chart):
    chart.follow = False
    chart.auto_scale = False
    chart.objects = [drawing("trend", [[chart.times[-70], 102], [chart.times[-30], 104]])]
    before = deepcopy(chart.objects)
    screen = chart.point(before[0]["anchors"][0])
    left = chart.left_time
    chart.set_data(candles(600, begin=1700000000000-300*900000))
    assert chart.left_time == left
    assert chart.point(before[0]["anchors"][0]).x() == pytest.approx(screen.x())
    chart.resize(1200, 720)
    assert chart.objects == before
    assert chart.anchor(chart.point(before[0]["anchors"][0])) == pytest.approx(before[0]["anchors"][0])


@pytest.mark.parametrize("tool", ["trend", "horizontal", "ray", "vertical", "rectangle", "fib", "measure", "text"])
def test_tools_create_edit_lock_delete_undo_redo(chart, app, monkeypatch, tool):
    from coinpilot_ai.charts import canvas as module
    monkeypatch.setattr(module.QInputDialog, "getText", lambda *a: ("观察支撑", True))
    chart.set_tool(tool)
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(240, 180))
    if tool not in ("horizontal", "vertical", "text"):
        QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(500, 240))
    assert len(chart.objects) == 1
    first = deepcopy(chart.objects[0])
    assert chart.tool == "cursor" and chart.preview is None
    assert chart.cursor().shape() == Qt.CursorShape.ArrowCursor
    # 后续单击只选择或平移；再次绘图需要重新选择工具。
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(650, 300))
    assert chart.objects == [first] and chart.preview is None
    chart.set_tool(tool)
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(340, 180))
    if tool not in ('horizontal', 'vertical', 'text'):
        QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(550, 275))
    if chart.draw_click_timer.isActive():
        QTest.qWait(app.doubleClickInterval()+60)
    assert len(chart.objects) == 2 and chart.objects[0] == first
    assert chart.objects[1]['id'] != first['id']
    QTest.keyClick(chart, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert chart.objects == [first] and chart.tool == "cursor"
    chart.repaint()
    obj = chart.objects[0]
    before = deepcopy(obj["anchors"])
    chart.set_tool('cursor')
    chart.selected_id = obj['id']
    anchor = chart.point(obj["anchors"][0])
    drag(chart, (int(anchor.x()), int(anchor.y())), (int(anchor.x()+25), int(anchor.y()+15)))
    assert chart.objects[0]["anchors"] != before
    chart.objects[0]["locked"] = True
    chart.persist_objects()
    chart.delete_selected()
    assert len(chart.objects) == 1
    chart.objects[0]["locked"] = False
    chart.persist_objects()
    chart.delete_selected()
    assert not chart.objects
    chart.book.undo(chart.environment, chart.instrument)
    assert len(chart.objects) == 1
    chart.book.undo(chart.environment, chart.instrument, redo=True)
    assert not chart.objects


def test_cancel_drawing_and_move_do_not_write_partial_changes(chart):
    chart.set_tool("trend")
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(240, 180))
    assert chart.preview is not None
    QTest.keyClick(chart, Qt.Key.Key_Escape)
    assert chart.preview is None and not chart.objects
    assert not chart.book.objects("demo", chart.instrument)


def test_objects_multiselect_delete_skips_locked_and_undo_restores_batch(chart, app):
    from coinpilot_ai.charts.dialogs import ObjectsDialog
    objects = [drawing('trend', [[chart.times[-70], 100+i], [chart.times[-20], 102+i]]) for i in range(5)]
    objects[-1]['locked'] = True
    chart.objects = deepcopy(objects)
    chart.persist_objects()
    objects = deepcopy(chart.objects)
    dialog = ObjectsDialog(chart)
    dialog.show()
    app.processEvents()
    try:
        def select(row, modifiers=Qt.KeyboardModifier.NoModifier):
            QTest.mouseClick(dialog.items.viewport(), Qt.MouseButton.LeftButton, modifiers,
                             dialog.items.visualItemRect(dialog.items.item(row)).center())
        select(0)
        select(2, Qt.KeyboardModifier.ControlModifier)
        assert len(dialog.identities()) == 2
        select(4, Qt.KeyboardModifier.ShiftModifier)
        assert dialog.identities() == {objects[i]['id'] for i in (0, 2, 3, 4)}
        assert not dialog.edit_button.isEnabled()
        QTest.keyClick(dialog.items, Qt.Key.Key_Delete)
        remaining = [objects[1], objects[4]]
        assert chart.objects == remaining
        assert ChartBook(chart.service.store).objects('demo', chart.instrument) == remaining
        assert '保留 1 个锁定对象' in dialog.feedback.text()
        assert dialog.identities() == {objects[4]['id']}
        # 只剩锁定项时不产生空撤销记录；一次撤销恢复整批。
        dialog.delete()
        chart.book.undo('demo', chart.instrument)
        assert chart.objects == objects
        chart.book.undo('demo', chart.instrument, redo=True)
        assert chart.objects == remaining
        dialog.reload()
        QTest.keyClick(dialog.items, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
        assert len(dialog.identities()) == 2
        dialog.toggle('locked')
        assert len(dialog.identities()) == 2 and all(o['locked'] for o in chart.objects)
        dialog.toggle('locked')
        assert all(not o['locked'] for o in chart.objects)
        dialog.delete_button.click()
        assert not chart.objects and not dialog.delete_button.isEnabled()
    finally:
        dialog.close()
        dialog.deleteLater()
        app.processEvents()


def test_shared_drawings_view_and_global_ema_survive_restart(chart, service, app):
    other = CandleChart(service)
    other.set_context("demo", chart.instrument, "15m")
    other.set_data(candles())
    obj = drawing("fib", [[chart.times[-60], 102], [chart.times[-20], 106]])
    chart.objects = [obj]
    chart.persist_objects()
    assert other.objects == chart.objects
    chart.zoom_time(.6, 400)
    chart.flush_view()
    assert other.count == chart.count and other.left_time == chart.left_time
    other.set_context("demo", chart.instrument, "1H")
    assert other.objects == [obj]
    other.set_context("live", chart.instrument, "1H")
    assert other.objects == []
    service.chart_book.save_emas([{"period": 9, "color": "#ffffff", "width": 3, "visible": True}])
    assert chart.emas == other.emas
    reloaded = ChartBook(service.store)
    assert reloaded.objects("demo", chart.instrument) == [obj]
    assert reloaded.view("demo", chart.instrument, "15m")["count"] == chart.count
    assert reloaded.emas[0]["period"] == 9
    other.deleteLater()
    app.processEvents()


def test_drawing_names_migrate_and_reuse_numbers_after_deletion_and_restart(service):
    legacy = [drawing(tool, [[1700000000000, 100], [1700000900000, 101]])
              for tool in ('trend', 'trend', 'horizontal')]
    inst = service.selected
    service.store.put('chart_drawings', inst, legacy, 'demo')
    service.store.put('chart_drawing_names', inst, {'trend': 99, 'horizontal': 20}, 'demo')
    book = ChartBook(service.store)
    rows = book.objects('demo', inst)
    assert [require(o.get('name')) for o in rows] == ['趋势线1', '趋势线2', '水平线1']
    assert [o['anchors'] for o in rows] == [o['anchors'] for o in legacy]
    rows[0]['name'] = '日线支撑'
    book.save_objects('demo', inst, rows)
    book.save_objects('demo', inst, [])
    reopened = ChartBook(service.store)
    created = [drawing('trend', legacy[0]['anchors'])]
    reopened.save_objects('demo', inst, created)
    assert require(created[0].get('name')) == '趋势线1'
    assert ChartBook(service.store).objects('demo', inst) == created
    for environment, instrument in (('live', inst), ('demo', 'ETH-USDT-SWAP')):
        fresh = [drawing('trend', legacy[0]['anchors'])]
        reopened.save_objects(environment, instrument, fresh)
        assert require(fresh[0].get('name')) == '趋势线1'
    collision = [dict(created[0], name='趋势线8'), drawing('trend', legacy[0]['anchors'])]
    reopened.save_objects('demo', inst, collision)
    assert [o['name'] for o in collision] == ['趋势线8', '趋势线1']


@pytest.mark.parametrize('tool', [tool for tool in OBJECT_NAMES if tool != 'cursor'])
def test_drawing_names_reuse_gaps_and_preserve_undo_redo(service, tool):
    book, inst = service.chart_book, service.selected
    anchors = [[1700000000000, 100], [1700000900000, 101]]
    rows = [drawing(tool, anchors) for _ in range(3)]
    book.save_objects('demo', inst, rows)
    original = deepcopy(rows)
    # 隐藏、锁定的对象仍占用名称；删除中间对象后不重排现有名称。
    rows = [rows[0].copy(), rows[2].copy()]
    rows[0]["hidden"] = True
    rows[1]["locked"] = True
    book.save_objects('demo', inst, rows)
    book.undo('demo', inst)
    assert book.objects('demo', inst) == original
    book.undo('demo', inst, redo=True)
    assert book.objects('demo', inst) == rows
    remaining = deepcopy(rows)
    rows.extend(drawing(tool, anchors) for _ in range(2))
    book.save_objects('demo', inst, rows)
    prefix = OBJECT_NAMES[tool]
    assert [require(o.get('name')) for o in rows] == [prefix+str(i) for i in (1, 3, 2, 4)]
    book.undo('demo', inst)
    assert book.objects('demo', inst) == remaining
    book.undo('demo', inst, redo=True)
    assert book.objects('demo', inst) == rows
    assert ChartBook(service.store).objects('demo', inst) == rows
    rows[0]['name'] = '自定义名称'
    book.save_objects('demo', inst, rows)
    rows.append(drawing(tool, anchors))
    book.save_objects('demo', inst, rows)
    assert rows[0]['name'] == '自定义名称'
    assert require(rows[-1].get('name')) == prefix+'1'


def test_object_rename_persistence_undo_and_empty_name(chart, monkeypatch):
    from coinpilot_ai.charts import dialogs as module
    chart.objects = [drawing('trend', [[chart.times[-60]+.123, 100.1234567890123], [chart.times[-20], 102]])]
    chart.persist_objects()
    original = deepcopy(chart.objects[0])
    def save(dialog):
        assert dialog.name.text() == '趋势线1'
        dialog.name.setText('  日线压力线  ')
        dialog.accept()
        return dialog.result()
    monkeypatch.setattr(module.DrawingDialog, 'exec', save)
    module.edit_drawing(chart, original['id'], chart)
    assert require(chart.objects[0].get('name')) == '日线压力线'
    assert chart.objects[0]['id'] == original['id']
    assert chart.objects[0]['anchors'] == original['anchors']
    assert require(ChartBook(chart.service.store).objects('demo', chart.instrument)[0].get('name')) == '日线压力线'
    manager = module.ObjectsDialog(chart)
    assert require(manager.items.item(0)).text().startswith('日线压力线')
    manager.deleteLater()
    chart.book.undo('demo', chart.instrument)
    assert require(chart.objects[0].get('name')) == '趋势线1'
    chart.book.undo('demo', chart.instrument, redo=True)
    assert require(chart.objects[0].get('name')) == '日线压力线'
    dialog = module.DrawingDialog(chart.objects[0])
    dialog.name.setText('  ')
    dialog.accept()
    assert not dialog.result() and '名称' in dialog.error.text()
    dialog.reject()
    assert require(chart.objects[0].get('name')) == '日线压力线'
    dialog.deleteLater()


def test_ema_numerical_values_and_view_independence(chart):
    assert ema_values([1, 2, 3, 4], 3) == [1, 1.5, 2.25, 3.125]
    before = deepcopy(chart.ema_cache)
    chart.zoom_time(1.4, 300)
    chart.latest()
    chart.repaint()
    assert chart.ema_cache == before


def test_region_fill_render_undo_and_restart(chart, service, app, monkeypatch):
    from PyQt6.QtGui import QColor
    from coinpilot_ai.charts.canvas import QColorDialog
    corners = [QPointF(260, 170), QPointF(560, 170), QPointF(410, 310)]
    chart.objects = [drawing('trend', [chart.anchor(a), chart.anchor(b)])
                     for a, b in zip(corners, corners[1:]+corners[:1])]
    chart.persist_objects()
    point = QPointF(410, 230)
    anchors = chart.region_at(point)
    assert len(anchors) == 3
    before = chart.grab().toImage().pixelColor(point.toPoint())
    monkeypatch.setattr(QColorDialog, 'getColor', lambda *_: QColor('#ff0000'))
    chart.fill_region(anchors)
    obj = chart.objects[-1]
    assert obj['tool'] == 'region' and require(obj.get('fill_opacity')) == 20
    assert chart.grab().toImage().pixelColor(point.toPoint()) != before
    assert chart.hit_test(point)[0] == obj['id']
    chart.zoom_time(.8, 410)
    chart.repaint()
    assert chart.objects[-1]['anchors'] == anchors
    reloaded = ChartBook(service.store)
    assert reloaded.objects('demo', chart.instrument)[-1] == obj
    chart.book.undo('demo', chart.instrument)
    assert len(chart.objects) == 3
    chart.book.undo('demo', chart.instrument, redo=True)
    assert chart.objects[-1] == obj
    chart.selected_id = obj['id']
    chart.delete_selected()
    assert len(chart.objects) == 3
    monkeypatch.setattr(QColorDialog, 'getColor', lambda *_: QColor())
    chart.fill_region(anchors)
    assert len(chart.objects) == 3
    chart.fill_region(anchors, ('live', chart.instrument, chart.bar))
    assert len(chart.objects) == 3


def test_fill_properties_and_lock(chart):
    obj = drawing('rectangle', [chart.anchor(QPointF(200, 150)), chart.anchor(QPointF(400, 300))])
    dialog = DrawingDialog(obj)
    require(dialog.fill_color).set_color('#123456')
    require(dialog.fill_opacity).setValue(45)
    dialog.accept()
    assert require(dialog.result_object.get('fill_color')) == '#123456'
    assert require(dialog.result_object.get('fill_opacity')) == 45
    locked = dict(dialog.result_object, locked=True)
    dialog.deleteLater()
    dialog = DrawingDialog(locked)
    require(dialog.fill_opacity).setValue(90)
    dialog.accept()
    assert dialog.result_object['fill_opacity'] == 45
    dialog.deleteLater()


@pytest.mark.parametrize('tool, unfinished', [('cursor', False), ('trend', False),
                                            ('trend', True), ('horizontal', False), ('text', False)])
def test_double_click_edits_existing_drawing_while_tool_stays_active(chart, app, monkeypatch, tool, unfinished):
    from coinpilot_ai.charts.dialogs import edit_drawing
    chart.set_magnet(False)
    chart.objects = [drawing('trend', [chart.anchor(QPointF(240, 160)), chart.anchor(QPointF(500, 220))])]
    chart.persist_objects()
    original = deepcopy(chart.objects[0])
    chart.set_tool(tool)
    if unfinished:
        QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(180, 280))
        assert chart.preview is not None
    opened = []
    def edit(dialog):
        opened.append(dialog.name.text())
        assert chart.pending_draw is None and chart.preview is None and chart.drag is None
        dialog.name.setText('双击编辑的趋势线')
        dialog.accept()
        return dialog.result()
    monkeypatch.setattr(DrawingDialog, 'exec', edit)
    chart.edit_requested.connect(lambda identity: edit_drawing(chart, identity, chart))
    app.clipboard().setText('unchanged')
    # Qt 的真实双击先发送一次普通点击，再发送双击事件。
    position = QPoint(370, 190)
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=position)
    QTest.mouseDClick(chart, Qt.MouseButton.LeftButton, pos=position)
    QTest.mouseRelease(chart, Qt.MouseButton.LeftButton, pos=position)
    assert opened == [require(original.get('name'))]
    assert len(chart.objects) == 1 and chart.objects[0]['id'] == original['id']
    assert require(chart.objects[0].get('name')) == '双击编辑的趋势线'
    for actual, expected in zip(chart.objects[0]['anchors'], original['anchors']):
        assert actual == pytest.approx(expected)
    assert chart.tool == tool and not chart.draw_click_timer.isActive()
    assert app.clipboard().text() == 'unchanged'
    chart.book.undo(chart.environment, chart.instrument)
    assert require(chart.objects[0].get('name')) == require(original.get('name')) and len(chart.objects) == 1


def test_single_click_on_existing_drawing_still_starts_and_finishes_drawing(chart, app):
    chart.set_magnet(False)
    chart.objects = [drawing('trend', [chart.anchor(QPointF(240, 160)), chart.anchor(QPointF(500, 220))])]
    chart.persist_objects()
    chart.set_tool('trend')
    start = QPoint(370, 190)
    expected = chart.anchor(QPointF(start))
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=start)
    assert chart.pending_draw is not None and len(chart.objects) == 1
    QTest.qWait(app.doubleClickInterval()+60)
    assert chart.pending_draw is None and chart.preview['anchors'][0] == expected
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(550, 290))
    assert len(chart.objects) == 2 and chart.objects[-1]['anchors'][0] == expected
    assert chart.tool == 'cursor'
    # 快速点击另一个落点时，先完成前一个待判定的单击。
    chart.set_tool('trend')
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(620, 260))
    assert len(chart.objects) == 3 and chart.preview is None


@pytest.mark.parametrize('action', ['escape', 'context', 'hide'])
def test_pending_drawing_click_is_cancelled_when_leaving_interaction(chart, app, action):
    chart.objects = [drawing('horizontal', [chart.anchor(QPointF(370, 190))])]
    chart.persist_objects()
    chart.set_tool('horizontal')
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(370, 190))
    assert chart.pending_draw is not None
    if action == 'escape':
        QTest.keyClick(chart, Qt.Key.Key_Escape)
    elif action == 'context':
        chart.set_context('demo', 'ETH-USDT-SWAP', '1H')
    else:
        chart.hide()
    assert chart.pending_draw is None and not chart.draw_click_timer.isActive()
    assert len(chart.book.objects('demo', 'BTC-USDT-SWAP')) == 1


def test_menu_and_double_click_copy_clicked_price(chart, app, service):
    service.specs[chart.instrument] = {'tickSz': '0.1'}
    pos = QPointF(410, 230)
    expected = chart.price_at(pos)
    menu = chart.context_menu(pos)
    actions = {a.text(): a for a in menu.actions()}
    assert {'复制价格', '快捷下单', '封闭区域填色…'} <= actions.keys()
    assert not actions['封闭区域填色…'].isEnabled()
    actions['复制价格'].trigger()
    assert app.clipboard().text() == expected
    app.clipboard().setText('unchanged')
    QTest.mouseDClick(chart, Qt.MouseButton.LeftButton, pos=pos.toPoint())
    assert app.clipboard().text() == expected
    app.clipboard().setText('axis')
    QTest.mouseDClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(chart.width()-5, 200))
    assert app.clipboard().text() == 'axis'
    emitted = []
    chart.order_requested.connect(lambda *args: emitted.append(args))
    actions['快捷下单'].menu().actions()[1].trigger()
    assert emitted == [('demo', chart.instrument, expected, 'short')]
    assert not service.store.list('local_order', service.scope)
    menu.deleteLater()


def test_chart_shortcut_prefills_only_and_ignores_other_environment(service, app):
    service.fetch_candles = lambda inst, bar: None
    window = Workbench(service)
    try:
        window.chart_order('demo', service.selected, '60000.1', 'short')
        assert window.trade.price.text() == '60000.1'
        assert window.trade.order_type.currentData() == 'limit'
        assert window.trade.action.currentData() == 'open:short'
        assert not service.store.list('local_order', service.scope)
        window.chart_order('live', service.selected, '7', 'long')
        assert window.trade.price.text() == '60000.1'
    finally:
        window.exiting = True
        window.close()
        window.deleteLater()
        app.processEvents()


def move_pointer(chart, position, modifiers=Qt.KeyboardModifier.NoModifier):
    event = QMouseEvent(QMouseEvent.Type.MouseMove, position, position, Qt.MouseButton.NoButton,
                       Qt.MouseButton.NoButton, modifiers)
    chart.mouseMoveEvent(event)


@pytest.mark.parametrize("tool", ["trend", "fib", "ray", "rectangle", "measure", "horizontal", "vertical", "text"])
def test_drawing_magnet_snaps_exact_wick_time_and_high_low(chart, monkeypatch, tool):
    from coinpilot_ai.charts import canvas as module
    monkeypatch.setattr(module.QInputDialog, "getText", lambda *a: ("低点", True))
    low = [chart.times[-70], chart.values[-70][2]]
    high = [chart.times[-20], chart.values[-20][1]]
    first, second = chart.point(low)+QPointF(2, -4), chart.point(high)+QPointF(-2, 4)
    chart.set_tool(tool)
    move_pointer(chart, first)
    assert chart.snap_target == (*low, "最低")
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=first.toPoint())
    if tool not in ("horizontal", "vertical", "text"):
        move_pointer(chart, second)
        assert chart.preview["anchors"] == [low, high]
        assert chart.snap_target == (*high, "最高")
        QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=second.toPoint())
        assert chart.objects[0]["anchors"] == [low, high]
    else:
        assert chart.objects[0]["anchors"] == [low]
    assert chart.book.objects(chart.environment, chart.instrument) == chart.objects
    assert chart.snap_target is None
    assert not chart.service.store.list("local_order", chart.service.scope)


def test_magnet_toggle_alt_and_distant_points_stay_free(chart):
    target = [chart.times[-50], chart.values[-50][1]]
    position = chart.point(target)+QPointF(2, 4)
    chart.set_tool("fib")
    chart.draw_click(chart.point([chart.times[-80], chart.values[-80][2]]))
    move_pointer(chart, position)
    assert chart.preview["anchors"][-1] == target
    QTest.keyPress(chart, Qt.Key.Key_Alt)
    assert chart.snap_target is None
    assert chart.preview["anchors"][-1] == pytest.approx(chart.anchor(position))
    QTest.keyRelease(chart, Qt.Key.Key_Alt)
    assert chart.preview["anchors"][-1] == target
    chart.set_magnet(False)
    assert chart.preview["anchors"][-1] == pytest.approx(chart.anchor(position))
    assert chart.snap_target is None
    chart.set_magnet(True)
    center = chart.point([chart.times[-50], sum(chart.values[-50][1:3])/2])
    assert chart.drawing_anchor(center) == pytest.approx(chart.anchor(center))
    assert chart.snap_target is None


def test_magnet_moves_only_selected_anchor_and_supports_undo(chart):
    before = [[chart.times[-80], 100.4], [chart.times[-20], 102.5]]
    obj = drawing("fib", before)
    chart.objects = [obj]
    chart.selected_id = obj["id"]
    chart.persist_objects()
    chart.repaint()
    target = [chart.times[-50], chart.values[-50][1]]
    start, end = chart.point(before[0]), chart.point(target)+QPointF(2, 4)
    drag(chart, (round(start.x()), round(start.y())), (round(end.x()), round(end.y())))
    assert chart.objects[0]["anchors"] == [target, before[1]]
    chart.book.undo(chart.environment, chart.instrument)
    assert chart.objects[0]["anchors"] == before
    chart.book.undo(chart.environment, chart.instrument, redo=True)
    assert chart.objects[0]["anchors"] == [target, before[1]]
    chart.objects[0]["locked"] = True
    chart.persist_objects()
    start = chart.point(target)
    drag(chart, (round(start.x()), round(start.y())), (400, 200))
    assert chart.objects[0]["anchors"] == [target, before[1]]


def test_magnet_does_not_distort_whole_object_translation(chart):
    before = [[chart.times[-80], 100.4], [chart.times[-20], 102.5]]
    obj = drawing("trend", before)
    chart.objects = [obj]
    chart.selected_id = obj["id"]
    chart.persist_objects()
    chart.repaint()
    start = (chart.point(before[0])+chart.point(before[1]))/2
    end = chart.point([chart.times[-45], chart.values[-45][1]])
    drag(chart, (round(start.x()), round(start.y())), (round(end.x()), round(end.y())))
    after = chart.objects[0]["anchors"]
    assert after != before
    assert after[1][0]-after[0][0] == pytest.approx(before[1][0]-before[0][0])
    assert after[1][1]-after[0][1] == pytest.approx(before[1][1]-before[0][1])


def test_magnet_search_respects_gaps_volume_and_visible_price_range(chart):
    rows = candles()
    missing = [int(rows[-50][0]), float(rows[-50][2])]
    del rows[-55:-44]
    chart.set_data(rows)
    chart.repaint()
    assert chart.drawing_anchor(chart.point(missing)) == pytest.approx(missing)
    assert chart.snap_target is None
    _, volume = chart.plot_rects()
    position = volume.center()
    assert chart.drawing_anchor(position) == pytest.approx(chart.anchor(position))
    assert chart.snap_target is None
    target = [chart.times[-20], chart.values[-20][1]]
    chart.auto_scale = False
    chart.high = target[1]-.03
    main, _ = chart.plot_rects()
    position = QPointF(chart.time_x(target[0]), main.top()+1)
    chart.drawing_anchor(position)
    assert chart.snap_target is None


def test_magnet_precision_survives_zoom_resize_and_history_prepend(chart):
    target = [chart.times[-40], chart.values[-40][1]]
    chart.auto_scale = False
    chart.follow = False
    for factor, width in ((.8, 1050), (1.2, 820)):
        chart.resize(width, 560)
        chart.zoom_time(factor, chart.time_x(target[0]))
        assert chart.drawing_anchor(chart.point(target)+QPointF(2, 4)) == target
    older = candles(300, begin=1700000000000-300*900000)
    chart.set_data(older+list(chart.rows))
    assert chart.drawing_anchor(chart.point(target)+QPointF(2, 4)) == target


def test_magnet_shared_between_pages_and_persisted(service, app):
    service.fetch_candles = lambda inst, bar: None
    window = Workbench(service, lambda: None)
    try:
        first, second = window.chart, window.chart
        assert first.magnet_button.isChecked() and second.canvas.magnet_enabled
        first.magnet_button.click()
        assert not first.canvas.magnet_enabled and not second.magnet_action.isChecked()
        assert not ChartBook(service.store).magnet_enabled
        second.magnet_action.trigger()
        assert first.magnet_button.isChecked() and second.magnet_button.isChecked()
        assert ChartBook(service.store).magnet_enabled
        service.select(service.selected, "1H")
        assert first.canvas.magnet_enabled and second.canvas.magnet_enabled
    finally:
        window.deleteLater()
        app.processEvents()


def test_magnet_preview_tracks_changed_wick_but_keeps_fixed_first_anchor(chart):
    first = [chart.times[-80], chart.values[-80][2]]
    target = [chart.times[-20], chart.values[-20][1]]
    chart.set_tool("fib")
    chart.draw_click(chart.point(first))
    move_pointer(chart, chart.point(target)+QPointF(2, 4))
    rows = [list(row) for row in chart.rows]
    rows[-20][2] = str(target[1]+.01)
    chart.set_data(rows)
    expected = [target[0], float(rows[-20][2])]
    assert chart.preview["anchors"] == [first, expected]
    assert chart.snap_target == (*expected, "最高")
    assert not chart.book.objects(chart.environment, chart.instrument)


def test_ema_and_fib_dialog_save_custom_properties(chart):
    ema = EmaDialog(chart.book)
    period = ema.table.cellWidget(0, 1)
    assert isinstance(period, QSpinBox)
    period.setValue(7)
    color_button = ema.table.cellWidget(0, 2)
    assert isinstance(color_button, ColorButton)
    color_button.set_color("#ff0000")
    ema.accept()
    assert chart.emas[0]["period"] == 7 and chart.emas[0]["color"] == "#ff0000"
    obj = drawing("fib", [[1700000000000, 101], [1700009000000, 110]])
    dialog = DrawingDialog(obj)
    levels = require(dialog.levels)
    require(levels.item(1, 0)).setText("0.25")
    require(levels.item(1, 1)).setText("四分之一")
    level_color = levels.cellWidget(1, 2)
    assert isinstance(level_color, ColorButton)
    level_color.set_color("#ffffff")
    dialog.bars["1m"].setChecked(False)
    dialog.accept()
    assert dialog.result_object["levels"][1] == {"value": .25, "label": "四分之一", "color": "#ffffff"}
    assert "1m" not in dialog.result_object["bars"]
    bad = DrawingDialog(obj)
    bad_levels = require(bad.levels)
    require(bad_levels.item(0, 0)).setText("nan")
    bad.accept()
    assert bad.result() == 0 and bad.error.text()


class FakeApi:
    def __init__(self):
        self.calls = []

    def get(self, path, callback, params=None, **kwargs):
        self.calls.append((path, callback, params))


def test_rest_and_stream_merge_without_downgrading_or_losing_history(service):
    service.api = FakeApi()
    pair = (service.selected, service.bar)
    rows = candles()
    rows[-1][8] = "0"
    service.candles[pair] = rows
    service.chart_feed.fetch(*pair)
    newer = deepcopy(rows[-1])
    newer[4], newer[2] = "120", "121"
    service.chart_feed.receive(pair, [newer])
    service.api.calls[-1][1](rows[-100:], None)
    assert len(service.candles[pair]) == 300
    assert service.candles[pair][-1][4] == 120
    final = deepcopy(newer)
    final[8] = "1"
    service.chart_feed.receive(pair, [final])
    service.chart_feed.receive(pair, [rows[-1]])
    assert service.candles[pair][-1][4] == 120 and service.candles[pair][-1][8] == 1


def test_history_pagination_retry_boundary_and_old_environment_callbacks(service):
    api = service.api = FakeApi()
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.candles[pair] = candles()
    feed.fetch(*pair, older=True)
    finish_jobs(service)
    assert api.calls[-1][0].endswith("history-candles")
    assert api.calls[-1][2]["after"] == candles()[0][0]
    count = len(api.calls)
    feed.fetch(*pair, older=True)
    finish_jobs(service)
    assert len(api.calls) == count
    api.calls[-1][1](None, ApiError("offline"))
    assert "重试" in feed.history_state[pair]
    feed.fetch(*pair, older=True)
    finish_jobs(service)
    api.calls[-1][1](candles(300, begin=1700000000000-300*900000), None)
    assert len(service.candles[pair]) == 600
    feed.fetch(*pair, older=True)
    finish_jobs(service)
    api.calls[-1][1]([], None)
    assert feed.history_state[pair] == "已到历史边界"
    feed.fetch(*pair)
    callback = api.calls[-1][1]
    feed.reset()
    snapshot = deepcopy(service.candles[pair])
    callback(candles(800), None)
    assert service.candles[pair] == snapshot


def test_outage_gap_is_repaired_before_freshness(service):
    api = service.api = FakeApi()
    feed, pair = service.chart_feed, (service.selected, service.bar)
    start = int(time.time()*1000)//900000*900000-900*900000
    service.candles[pair] = candles(100, start)
    feed.fetch(*pair)
    api.calls[-1][1](candles(301, start+600*900000), None)
    assert pair in feed.repairs and pair not in service.candle_times
    feed.repair(pair)
    api.calls[-1][1](candles(300, start+300*900000), None)
    feed.repair(pair)
    api.calls[-1][1](candles(300, start), None)
    assert pair not in feed.repairs
    # 完成补齐后重新校准最新数据，再恢复新鲜状态。
    api.calls[-1][1](candles(301, start+600*900000), None)
    assert pair in service.candle_times
    assert len(service.candles[pair]) == 901


def test_old_view_requests_target_range_directly(service):
    api = service.api = FakeApi()
    pair = (service.selected, service.bar)
    service.candles[pair] = candles()
    left = 1700000000000-900000*50000
    service.chart_feed.ensure_range(pair, left, 100)
    finish_jobs(service)
    assert int(api.calls[-1][2]["after"]) <= left+101*900000
    assert service.chart_feed.history_state[pair] == "加载指定时间范围 K 线…"
    api.calls[-1][1](candles(100, left), None)
    assert len(service.candles[pair]) == 400


@pytest.mark.parametrize("bad", ["nan", "inf", "-1", "0"])
def test_bad_candle_prices_rejected(bad):
    rows = candles(1)
    rows[0][1] = bad
    with pytest.raises(ValueError):
        valid_candles(rows)


class FakeSocket(QObject):
    connected = pyqtSignal()
    disconnected = pyqtSignal()
    errorOccurred = pyqtSignal(object)
    textMessageReceived = pyqtSignal(str)
    def __init__(self):
        super().__init__()
        self.sent, self.aborted = [], False
    def setProxy(self, proxy):
        self.proxy = proxy
    def open(self, url):
        self.url = url
    def sendTextMessage(self, message):
        self.sent.append(message)
    def abort(self):
        self.aborted = True


def test_stream_subscription_heartbeats_switch_and_reconnect(app):
    sockets, received, states = [], [], []
    def factory():
        socket = FakeSocket()
        sockets.append(socket)
        return socket
    stream = CandleStream(QNetworkProxy(), lambda pair, rows: received.append((pair, rows)), states.append, socket_factory=factory)
    pair = ("BTC-USDT-SWAP", "15m")
    stream.select(pair)
    old = sockets[-1]
    old.connected.emit()
    assert json.loads(old.sent[-1])["args"] == [{"channel": "candle15m", "instId": pair[0]}]
    message = json.dumps({"arg": {"channel": "candle15m", "instId": pair[0]}, "data": candles(1)})
    old.textMessageReceived.emit(message)
    assert received[-1][0] == pair and states[-1] == "实时"
    stream.select(("ETH-USDT-SWAP", "1H"))
    old.textMessageReceived.emit(message)
    assert len(received) == 1 and old.aborted
    stream.last_message = time.monotonic()-35
    sockets[-1].textMessageReceived.emit("pong")
    stream.check()
    assert stream.retry.isActive() and "轮询" in states[-1]
    stream.close()
    assert not stream.retry.isActive() and stream.socket is None


def test_trade_lines_are_account_scoped_read_only_and_labeled(service):
    inst = service.selected
    service.positions = [{"instId": inst, "pos": "2", "posSide": "net", "avgPx": "100"},
                         {"instId": "OTHER-USDT-SWAP", "pos": "1", "avgPx": "5"}]
    service.pending_orders = [{"instId": inst, "side": "sell", "sz": "1", "px": "106"}]
    service.algos = [{"instId": inst, "side": "sell", "sz": "2", "slTriggerPx": "98", "tpTriggerPx": "110", "slTriggerPxType": "mark"}]
    lines = trade_lines(service)
    assert [r["price"] for r in lines] == [100, 106, 98, 110]
    assert "标记价" in lines[2]["label"] and "止损" in lines[2]["label"]
    assert service.store.list("local_order", service.scope) == []


def test_workbench_shared_chart_maximize_and_close_keeps_service(app, service):
    service.candles[(service.selected, service.bar)] = candles()
    service.fetch_candles = lambda inst, bar: None
    window = Workbench(service, lambda: None)
    window.show()
    app.processEvents()
    window.chart.maximize()
    assert window.workspace.docks["ai"].isHidden() and window.workspace.docks["info"].isHidden()
    window.chart.maximize()
    assert not window.workspace.docks["ai"].isHidden() and not window.workspace.docks["info"].isHidden()
    menu = window.chart.findChild(QMenu, "chartDrawingTools")
    menu.actions()[1].trigger()
    assert window.chart.canvas.tool == "trend"
    window.chart.canvas.draw_click(QPointF(240, 180))
    assert window.chart.canvas.tool == 'trend'
    assert window.chart.tool_buttons['trend'].isChecked()
    window.chart.canvas.draw_click(QPointF(400, 220))
    assert window.chart.canvas.tool == 'cursor'
    assert window.chart.tool_buttons['cursor'].isChecked()
    assert not window.chart.tool_buttons['trend'].isChecked()
    window.chart.choose_tool('trend')
    QTest.keyClick(window.chart.canvas, Qt.Key.Key_Escape)
    assert window.chart.canvas.tool == 'cursor'
    assert window.chart.tool_buttons['cursor'].isChecked()
    window.chart.choose_tool("cursor")
    window.chart.canvas.zoom_time(.8, 400)
    window.pages.setCurrentIndex(1)
    app.processEvents()
    count = window.chart.canvas.count
    window.pages.setCurrentIndex(0)
    app.processEvents()
    assert window.chart.canvas.count == count
    window.chart.maximize()
    assert not window.trade.sidebar.isVisible()
    window.chart.maximize()
    window.close()
    assert not service.closed
    window.deleteLater()
    app.processEvents()


def test_old_stream_frame_does_not_refresh_cached_recent_candle(service):
    pair = (service.selected, service.bar)
    start = int(time.time()*1000)-900000*299
    rows = candles(300, start)
    service.candles[pair] = rows
    service.chart_feed.receive(pair, rows[:1])
    assert pair not in service.candle_times


def test_visible_render_performance_5000_candles_100_objects(chart):
    chart.set_data(candles(5000))
    chart.objects = [drawing("trend", [[chart.times[-95+i%50], 150+i*.01], [chart.times[-20+i%15], 151+i*.01]]) for i in range(100)]
    chart.repaint()
    samples = []
    for i in range(25):
        start = time.perf_counter()
        chart.pointer = QPointF(300+i*2, 200)
        chart.repaint()
        samples.append((time.perf_counter()-start)*1000)
    assert chart.visible()[1]-chart.visible()[0] < 110
    p95 = sorted(samples)[int(len(samples)*.95)]
    print(f"chart paint p95={p95:.2f}ms, median={statistics.median(samples):.2f}ms")
    assert p95 < 50


def finish_series(app, series):
    deadline = time.monotonic()+5
    while series.job is not None and time.monotonic() < deadline:
        app.processEvents()
        QTest.qWait(1)
    assert series.job is None


def assert_series_matches_full(series, rows):
    assert series.data.rows == CandleBuffer(rows)
    assert list(series.data.times) == [int(r[0]) for r in rows]
    assert list(series.data.values) == [tuple(float(v) for v in r[1:6]) for r in rows]
    for period, result in zip(series.data.periods, series.data.emas):
        assert result == pytest.approx(ema_values([float(r[4]) for r in rows], period), rel=1e-13)


@pytest.mark.parametrize("count", [5000, 50000])
def test_shared_tail_updates_do_constant_work(service, app, count):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    # 独立验证长序列计算；真实窗口裁剪由下方专用用例覆盖。
    feed.MEMORY_CANDLE_LIMIT = count+1000
    rows = candles(count)
    rows[-1][8] = "0"
    service.candles[pair] = rows
    series = feed.get_series(pair)
    finish_series(app, series)
    rows = service.candles[pair]
    index = feed.raw_index(pair)
    changes = []
    feed.series_changed.connect(changes.append)
    before = series.converted_rows
    for n in range(20):
        row = list(rows[-1])
        row[4] = str(float(row[1])+.01*n)
        feed.receive(pair, [row])
    assert series.converted_rows-before == 20
    assert len(changes) == 20
    assert feed.raw_index(pair) is index
    assert feed.get_series(pair) is series
    assert_series_matches_full(series, rows)
    revision = series.revision
    feed.receive(pair, [rows[-1]])
    assert series.revision == revision and series.converted_rows-before == 20
    appended = candles(1, int(rows[-1][0])+900000)
    feed.merge(pair, appended)
    assert series.converted_rows-before == 21
    assert changes[-1].first == int(appended[0][0])
    assert_series_matches_full(series, rows)


def test_history_job_publishes_complete_result_with_interleaved_ticks(service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.candles[pair] = candles(5000)
    series = feed.get_series(pair)
    finish_series(app, series)
    previous = series.data
    changes = []
    feed.series_changed.connect(changes.append)
    feed.merge(pair, candles(300, 1700000000000-300*900000))
    assert series.job is not None and series.data is previous
    assert series.data is previous
    rows = service.candles[pair]
    changed = list(rows[20])
    changed[4] = str(float(changed[4])+.2)
    feed.merge(pair, [changed])
    last = list(rows[-1])
    last[4] = str(float(last[4])+.3)
    feed.merge(pair, [last])
    feed.merge(pair, candles(2, int(rows[-1][0])+900000))
    assert previous.rows[-1] != last and len(previous.rows) == 5000
    finish_series(app, series)
    assert len(changes) == 1 and changes[0].structural
    assert_series_matches_full(series, rows)


def test_historical_correction_reuses_prefix_and_period_change_cancels_old_job(service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.candles[pair] = candles(5000)
    series = feed.get_series(pair)
    finish_series(app, series)
    before = series.converted_rows
    row = list(service.candles[pair][-500])
    row[4] = str(float(row[4])+.4)
    feed.merge(pair, [row])
    finish_series(app, series)
    assert series.converted_rows-before == 500
    assert_series_matches_full(series, service.candles[pair])
    feed.merge(pair, candles(300, 1700000000000-300*900000))
    assert series.job is not None
    settings = [dict(service.chart_book.emas[0], period=p) for p in (1, 7, 1000)]
    service.chart_book.save_emas(settings)
    finish_series(app, series)
    assert series.data.periods == (1, 7, 1000)
    assert_series_matches_full(series, service.candles[pair])


def test_feed_reset_cancels_pending_series_publication(service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.candles[pair] = candles(50000)
    series = feed.get_series(pair)
    changes = []
    feed.series_changed.connect(changes.append)
    assert series.job is not None
    feed.reset()
    assert series.job is None
    app.processEvents()
    assert changes == [] and feed.series == {} and feed.raw_indexes == {}


def test_cached_hover_and_old_view_ignore_unrelated_tail_updates(chart, service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.candles[pair] = candles(5000)
    series = feed.get_series(pair)
    finish_series(app, series)
    chart.bind_series(series)
    feed.series_changed.connect(lambda change: chart.bind_series(series, change))
    chart.follow = False
    chart.left_time = series.data.times[200]
    chart.objects = [drawing("trend", [[chart.times[210], 102], [chart.times[260], 104]])]
    chart.repaint()
    baseline = chart.market_builds, chart.object_builds
    for i in range(10):
        chart.pointer = QPointF(200+i*10, 180)
        chart.repaint()
    assert (chart.market_builds, chart.object_builds) == baseline
    last = list(service.candles[pair][-1])
    last[4] = str(float(last[4])+.2)
    feed.merge(pair, [last])
    chart.repaint()
    assert (chart.market_builds, chart.object_builds) == baseline
    # 视口之前的修正会影响可见 EMA，即使可见蜡烛价格没有变化也必须重建。
    first = list(service.candles[pair][0])
    first[4] = "100.5"
    feed.merge(pair, [first])
    finish_series(app, series)
    chart.repaint()
    assert chart.market_builds == baseline[0]+1
    assert chart.object_builds == baseline[1]


def test_object_drag_reuses_fixed_layer_and_invalidates_theme_size(chart):
    chart.objects = [drawing("trend", [[chart.times[-80], 102], [chart.times[-30], 104]])]
    chart.selected_id = chart.objects[0]["id"]
    chart.drag = {"mode": "object", "handle": None}
    chart.repaint()
    baseline = chart.market_builds, chart.object_builds
    for i in range(5):
        chart.objects[0]["anchors"][0][1] += .01
        chart.repaint()
    assert (chart.market_builds, chart.object_builds) == baseline
    chart.drag = None
    chart.repaint()
    assert chart.object_builds == baseline[1]+1
    chart.apply_theme("okx_dark")
    chart.repaint()
    assert chart.market_builds == baseline[0]+1
    chart.resize(1100, 650)
    chart.repaint()
    assert chart.market_builds == baseline[0]+2
    chart.devicePixelRatioF = lambda: 2.
    chart.repaint()
    assert chart._market_layer.devicePixelRatioF() == 2
    assert chart.market_builds == baseline[0]+3


def test_hidden_panels_share_calculation_and_resume_latest_snapshot(service, app):
    service.fetch_candles = lambda inst, bar: None
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.candles[pair] = candles(5000)
    series = feed.get_series(pair)
    finish_series(app, series)
    window = Workbench(service, lambda: None)
    try:
        window.show()
        app.processEvents()
        panel = window.chart
        assert panel.canvas._series is series
        window.workspace.set_visible("market", False)
        baseline = panel.canvas.market_builds
        before = series.converted_rows
        for i in range(10):
            row = list(service.candles[pair][-1])
            row[4] = str(float(row[4])+.01)
            feed.merge(pair, [row])
        assert series.converted_rows-before == 10
        assert not panel.refresh_timer.isActive() and not panel.range_timer.isActive()
        assert panel.canvas.market_builds == baseline
        calls = []
        feed.ensure_range = lambda *args, **kwargs: calls.append(args)
        service.running = True
        panel.canvas.follow = False
        panel.ensure_view()
        assert calls == []
        window.workspace.set_visible("market", True)
        app.processEvents()
        assert panel.canvas._series is series
        assert panel.canvas._series_revision == series.revision
        baseline = panel.canvas.market_builds
        panel.refresh("rules")
        assert not panel.refresh_timer.isActive()
        panel.canvas.repaint()
        assert panel.canvas.market_builds == baseline
    finally:
        service.running = False
        window.close()
        window.deleteLater()
        app.processEvents()


def test_series_publication_can_receive_reentrant_tail_update(app):
    rows = candles(1000)
    series = ChartSeries(("BTC-USDT-SWAP", "15m"), [20, 60])
    calls = []

    def received(change):
        calls.append(change)
        if len(calls) == 1:
            rows[-1] = list(rows[-1])
            rows[-1][4] = str(float(rows[-1][4])+.1)
            series.update(rows, len(rows)-1)

    series.changed.connect(received)
    series.update(rows, 0, structural=True)
    finish_series(app, series)
    assert len(calls) == 2 and series.pending is None
    assert_series_matches_full(series, rows)
    series.deleteLater()


def test_restored_auto_view_recalculates_price_cache(chart):
    chart.fit_prices()
    expected = chart.low, chart.high
    chart.restore_view({"left_time": chart.left_time, "count": chart.count,
                        "auto": True, "low": 0, "high": 1})
    chart.repaint()
    assert (chart.low, chart.high) == expected


def test_coalesced_updates_preserve_earliest_affected_time(service, app):
    service.fetch_candles = lambda inst, bar: None
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.candles[pair] = candles(300)
    series = feed.get_series(pair)
    finish_jobs(service)
    window = Workbench(service, lambda: None)
    try:
        window.show()
        app.processEvents()
        panel = window.chart
        panel.flush_refresh()
        panel.canvas.follow = False
        panel.canvas.left_time = series.data.times[190]
        panel.canvas.count = 30
        panel.canvas.repaint()
        builds = panel.canvas.market_builds
        for index in (200, 299):
            row = list(service.candles[pair][index])
            row[4] = str(float(row[4])+.1)
            feed.merge(pair, [row])
        assert require(panel.pending_change).first == series.data.times[200]
        assert panel.refresh_timer.isActive()
        panel.flush_refresh()
        panel.canvas.repaint()
        assert panel.canvas.market_builds == builds+1
        assert panel.pending_change is None
    finally:
        window.close()
        window.deleteLater()
        app.processEvents()


@pytest.mark.parametrize('tool', ['long_position', 'short_position'])
def test_position_drawing_creation_edit_drag_and_restore(chart, app, monkeypatch, tool):
    chart.set_magnet(False)
    chart.set_tool(tool)
    chart.fit_prices()
    entry = (chart.low + chart.high) / 2
    offset = (chart.high - chart.low) * .22
    target = entry + offset if tool == 'long_position' else entry - offset
    stop = entry - offset if tool == 'long_position' else entry + offset
    opened = []
    def finish(dialog):
        opened.append(dialog)
        assert dialog.position_fields['入场价'].text()
        dialog.notional.setText('2000')
        dialog.accept()
        return dialog.result()
    monkeypatch.setattr(DrawingDialog, 'exec', finish)
    for index, (x, price) in enumerate(((250, entry), (520, target), (510, stop))):
        QTest.mouseClick(chart, Qt.MouseButton.LeftButton,
                         pos=QPoint(x, round(chart.price_y(price))))
        assert chart.position_stage == (index + 1) % 3
    assert len(opened) == 1 and len(chart.objects) == 1
    assert chart.tool == 'cursor' and chart.preview is None
    assert chart.cursor().shape() == Qt.CursorShape.ArrowCursor
    obj = chart.objects[0]
    assert obj['tool'] == tool and obj['notional_usdt'] == '2000'
    assert obj['anchors'][1][0] == obj['anchors'][2][0]
    assert position_metrics(obj)['profit_usdt'] > 0
    original = deepcopy(obj)
    chart.set_tool('cursor')
    target_point = chart.point(obj['anchors'][1])
    drag(chart, (round(target_point.x()), round(target_point.y())),
         (round(target_point.x()), round(target_point.y()) + (-15 if tool == 'long_position' else 15)))
    assert chart.objects[0]['anchors'][1][1] != original['anchors'][1][1]
    assert position_metrics(chart.objects[0])['profit_usdt'] != position_metrics(original)['profit_usdt']
    chart.book.undo('demo', chart.instrument)
    assert chart.objects == [original]
    chart.book.undo('demo', chart.instrument, redo=True)
    restored = ChartBook(chart.service.store).objects('demo', chart.instrument)
    assert restored == chart.objects
    before_amount = position_metrics(chart.objects[0])['profit_usdt']
    edit = DrawingDialog(chart.objects[0])
    require(edit.notional).setText('4000')
    edit.accept()
    assert edit.result()
    chart.objects[0] = edit.result_object
    chart.persist_objects()
    assert position_metrics(chart.objects[0])['profit_usdt'] == before_amount * 2
    edit.deleteLater()
    restored = deepcopy(chart.objects)
    chart.zoom_time(.8, 400)
    chart.set_context('demo', chart.instrument, '1H')
    assert chart.objects == restored


def test_position_drawing_cancel_and_invalid_property_do_not_save(chart, app, monkeypatch):
    chart.set_magnet(False)
    chart.set_tool('long_position')
    chart.fit_prices()
    entry = (chart.low + chart.high) / 2
    offset = (chart.high - chart.low) * .22
    QTest.mouseClick(chart, Qt.MouseButton.LeftButton, pos=QPoint(250, round(chart.price_y(entry))))
    QTest.keyClick(chart, Qt.Key.Key_Escape)
    assert not chart.objects and chart.preview is None
    monkeypatch.setattr(DrawingDialog, 'exec', lambda dialog: 0)
    chart.set_tool('long_position')
    for x, price in ((250, entry), (520, entry+offset), (510, entry-offset)):
        QTest.mouseClick(chart, Qt.MouseButton.LeftButton,
                         pos=QPoint(x, round(chart.price_y(price))))
    assert not chart.objects and not chart.book.objects('demo', chart.instrument)
    obj = drawing('long_position', [[1, 101], [2, 103], [2, 99]])
    obj['notional_usdt'] = ''
    dialog = DrawingDialog(obj)
    dialog.accept()
    assert not dialog.result() and dialog.error.text()
    require(dialog.notional).setText('1000')
    dialog.position_fields['止损价'].setText('104')
    dialog.accept()
    assert not dialog.result()
    dialog.position_fields['止损价'].setText('99')
    dialog.accept()
    assert dialog.result()
    dialog.deleteLater()


def test_position_handles_reject_invalid_drag_and_respect_lock(chart):
    chart.set_magnet(False)
    chart.fit_prices()
    entry = (chart.low + chart.high) / 2
    offset = (chart.high - chart.low) * .2
    start, end = chart.times[-75], chart.times[-35]
    obj = drawing('long_position', [[start, entry], [end, entry+offset], [end, entry-offset]])
    obj['notional_usdt'] = '1500'
    chart.objects = [obj]
    chart.persist_objects()
    chart.selected_id = obj['id']
    before = deepcopy(chart.objects[0])
    edge = chart.point([end, entry])
    drag(chart, (round(edge.x()), round(edge.y())), (round(edge.x()+35), round(edge.y())))
    moved = deepcopy(chart.objects[0])
    assert moved['anchors'][1][0] == moved['anchors'][2][0] > end
    assert moved['anchors'][0] == before['anchors'][0]
    target = chart.point(moved['anchors'][1])
    drag(chart, (round(target.x()), round(target.y())),
         (round(target.x()), round(chart.price_y(entry-offset*.5))))
    assert chart.objects[0] == moved
    chart.objects[0]['locked'] = True
    chart.persist_objects()
    locked = deepcopy(chart.objects[0])
    drag(chart, (round(edge.x()), round(edge.y())), (round(edge.x()+70), round(edge.y())))
    assert chart.objects[0] == locked


def test_disk_cache_rejects_stale_rest_and_unconfirmed_overwrites(service):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    row = candles(1)[0]
    started = time.monotonic()-1
    feed.receive(pair, [row])
    stale = row.copy()
    stale[4] = "99"
    stale[8] = "0"
    feed.merge(pair, [stale], started=started)
    finish_jobs(service)
    assert float(service.market_cache.tail(*pair, 1)[0][4]) == float(row[4])
    assert service.market_cache.tail(*pair, 1)[0][8] == 1
    stale[8] = "1"
    feed.merge(pair, [stale], started=started)
    finish_jobs(service)
    assert float(service.market_cache.tail(*pair, 1)[0][4]) == float(row[4])


def test_multi_view_windows_keep_both_visible_ranges(service):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    feed.MEMORY_CANDLE_LIMIT, feed.LIVE_TAIL_LIMIT = 80, 20
    data = candles(200)
    feed.set_view("first", pair, int(data[5][0]), 10)
    feed.set_view("second", pair, int(data[80][0]), 10)
    feed.merge(pair, data)
    stamps = set(service.chart_feed.raw_index(pair)[1])
    assert {int(row[0]) for row in data[5:16]+data[80:91]+data[-20:]} <= stamps
    assert len(stamps) <= 80
    feed.set_view("second")
    assert "first" in feed.view_windows[pair]
    assert "second" not in feed.view_windows[pair]


def test_following_panel_and_hide_only_release_own_window(service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    first = ChartPanel(service, local_pair=pair, local_key="first")
    second = ChartPanel(service, local_pair=pair, local_key="second")
    feed.set_view(first.view_owner, pair, 1700000000000, 100)
    feed.set_view(second.view_owner, pair, 1700010000000, 100)
    second.canvas.follow = True
    second.ensure_view()
    assert first.view_owner in feed.view_windows[pair]
    assert second.view_owner not in feed.view_windows[pair]
    first.show()
    app.processEvents()
    feed.set_view(first.view_owner, pair, 1700000000000, 100)
    first.hide()
    assert pair not in feed.view_windows
    first.deleteLater()
    second.deleteLater()


def test_window_rollover_preserves_recursive_state_and_bounds_memory(service, app):
    from coinpilot_ai.market.indicators import calculate
    feed, pair = service.chart_feed, (service.selected, service.bar)
    feed.MEMORY_CANDLE_LIMIT, feed.LIVE_TAIL_LIMIT = 100, 30
    all_rows = candles(100)
    feed.merge(pair, all_rows)
    series = feed.get_series(pair)
    finish_jobs(service)
    specs = [{"kind": kind} for kind in ("EMA", "RSI", "MACD", "ATR", "SUPERTREND", "VWAP")]
    for spec in specs:
        feed.indicator(series, spec)
    finish_jobs(service)
    before = series.converted_rows
    for i in range(35):
        row = candles(1, int(all_rows[-1][0])+900000)[0]
        all_rows.append(row)
        feed.merge(pair, [row])
        assert series.job is None
        assert len(series.data.rows) <= 100
        offset = len(all_rows)-len(series.data.rows)
        for spec in specs:
            actual = feed.indicator(series, spec)
            expected = calculate(all_rows, spec, bar=pair[1])
            for name, values in expected.lines.items():
                assert actual.lines[name] == pytest.approx(values[offset:])
    assert series.converted_rows-before == 35
    finish_jobs(service)
    assert len(service.market_cache.range(*pair, int(all_rows[0][0]), int(all_rows[-1][0]))) == 135


def test_older_fetch_and_range_restore_use_disk_without_network(service, monkeypatch):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    data = candles(800)
    service.market_cache.put(*pair, data)
    feed.merge(pair, data[700:], persist=False)
    monkeypatch.setattr(service.api, "get", lambda *a, **k: pytest.fail("完整本地缓存不应联网"))
    feed.fetch(*pair, older=True)
    finish_jobs(service)
    assert int(service.candles[pair][0][0]) == int(data[400][0])
    feed.ensure_range(pair, int(data[50][0]), 50)
    finish_jobs(service)
    assert int(data[50][0]) in feed.raw_index(pair)[2]


def test_startup_old_cache_does_not_schedule_years_of_repair(service, monkeypatch):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.market_cache.put(*pair, candles(300))
    responses = []
    monkeypatch.setattr(service.api, "get", lambda path, callback, params: responses.append(callback))
    feed.fetch(*pair)
    finish_jobs(service)
    responses.pop()(candles(300, 1800000000000), None)
    assert pair not in feed.repairs


def test_indicator_coalesced_revisions_keep_incremental_state(service):
    from coinpilot_ai.market.indicators import calculate
    feed, pair = service.chart_feed, (service.selected, service.bar)
    feed.MEMORY_CANDLE_LIMIT, feed.LIVE_TAIL_LIMIT = 100, 20
    all_rows = candles(100)
    feed.merge(pair, all_rows)
    series = feed.get_series(pair)
    spec = {"kind": "MACD"}
    finish_jobs(service)
    feed.indicator(series, spec)
    finish_jobs(service)
    state = next(iter(feed.indicator_cache[pair].values()))[1]
    before = state.processed_rows
    for _ in range(30):
        row = candles(1, int(all_rows[-1][0])+900000)[0]
        all_rows.append(row)
        feed.merge(pair, [row])
    actual = feed.indicator(series, spec)
    assert next(iter(feed.indicator_cache[pair].values()))[1] is state
    assert state.processed_rows-before == 30
    offset = len(all_rows)-len(series.data.rows)
    expected = calculate(all_rows, spec, bar=pair[1])
    for name, values in expected.lines.items():
        assert actual.lines[name] == pytest.approx(values[offset:])


def test_late_range_response_does_not_replace_newer_stream_or_disk(service):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    service.api = api = FakeApi()
    data = candles(5)
    feed.merge(pair, [data[0], *data[2:]])
    feed.ensure_range(pair, int(data[0][0]), 5)
    finish_jobs(service)
    latest = data[-1].copy()
    latest[4] = "102"
    feed.receive(pair, [latest])
    api.calls[-1][1](data, None)
    assert service.candles[pair][-1][4] == 102
    finish_jobs(service)
    assert float(service.market_cache.tail(*pair, 1)[0][4]) == 102


@pytest.mark.parametrize("direction", [-1, 1])
def test_integer_pixel_scroll_matches_full_market_layer(chart, direction):
    chart.follow = chart.auto_scale = False
    chart.count = chart.plot_rects()[0].width()/8
    chart.left_time = chart.times[150]
    chart.repaint()
    before = getattr(chart, "market_scrolls", 0)
    chart.left_time += direction*chart.interval
    chart.repaint()
    incremental = chart._market_layer.toImage()
    assert chart.market_scrolls == before+1
    chart._market_key = None
    chart.repaint()
    rebuilt = chart._market_layer.toImage()
    # 光栅结果完全相同，验证透明清理、裁剪边界及 EMA 连线。
    assert incremental == rebuilt


def test_lod_chart_time_mapping_matches_rendered_bar(chart, service):
    pair = (service.selected, "1H")
    service.chart_feed.merge(pair, candles(100, interval=3600000), persist=False)
    series = service.chart_feed.get_series(pair)
    finish_jobs(service)
    chart.bind_series(series)
    chart.count = 1000
    chart.left_time = chart.times[10]
    stamp = chart.times[20]
    expected = chart.plot_rects()[0].left()+(stamp-chart.left_time+1800000)/(1000*chart.interval)*chart.plot_rects()[0].width()
    assert chart.time_x(stamp) == pytest.approx(expected)
    assert chart.anchor(chart.point([stamp, 100])) == pytest.approx([stamp, 100])
    chart.zoom_time(100, 200)
    assert chart.count > 2000



def test_strategy_page_computes_in_background_and_closes_dataset(service, app):
    from coinpilot_ai.research.strategy_panel import StrategyPage
    from coinpilot_ai.market.history import HistoryData
    inst = service.selected
    service.specs[inst] = {"ctType": "linear", "settleCcy": "USDT", "ctVal": "1", "lotSz": "1", "minSz": "1"}
    page = StrategyPage(service)
    page.pending = {"instrument": inst, "bar": "15m", "direction": "long", "stop_percent": "1", "target_percent": "1",
        "risk_percent": "1", "conditions": [{"metric": "indicator", "indicator": {"kind": "MA"}, "op": "above", "threshold": "1000"}]}
    page.run_options = dict(initial="10000", fee_rate="0", slippage_bps="0")
    snapshot = HistoryData.create(CandleBuffer(candles(1000)), 900000)
    try:
        page.loaded(snapshot, None)
        assert page.job is not None
        finish_jobs(service)
        assert page.job is None and snapshot.closed
        assert len(service.store.list("backtest")) == 1
        assert "1000 根" in page.status.text()
    finally:
        page.shutdown()
        page.deleteLater()



def test_derived_lod_correction_preserves_official_candles_and_owner(service, monkeypatch):
    feed = service.chart_feed
    pair = (service.selected, "5m")
    source = candles(5, begin=300000, interval=60000)
    service.market_cache.put(pair[0], "1m", source)
    monkeypatch.setattr(feed, "fetch", lambda *args, **kwargs: None)
    owner = object()
    feed.ensure_display(owner, pair[0], "1m", "5m", 300000, 5)
    finish_jobs(service)
    assert service.candles[pair][0][2] == float(source[-1][2])
    source[2][2] = "150"
    service.market_cache.put(pair[0], "1m", [source[2]])
    feed.ensure_display(owner, pair[0], "1m", "5m", 300000, 5)
    finish_jobs(service)
    assert service.candles[pair][0][2] == 150
    official = list(service.candles[pair][0]); official[2] = 151
    feed.merge(pair, [official])
    feed.ensure_display(owner, pair[0], "1m", "5m", 300000, 5)
    finish_jobs(service)
    assert service.candles[pair][0][2] == 151
    feed.ensure_display(owner, pair[0], "1m", "5m", 300000, 5)
    feed.set_view(owner, (pair[0], "15m"), 900000, 30)
    finish_jobs(service)
    assert owner not in feed.view_windows.get(pair, {})
    assert owner in feed.view_windows[(pair[0], "15m")]


@pytest.mark.parametrize("bar", ["1s", "3m", "2H", "5D", "1W", "1M", "3M", "1Mutc"])
def test_exchange_period_selection_and_rest_parameter(service, bar, monkeypatch):
    from coinpilot_ai.market.intervals import BARS
    calls = []
    monkeypatch.setattr(service.api, "get", lambda path, done, params: calls.append((path, params)))
    panel = ChartPanel(service)
    try:
        assert set(panel.period_actions) == set(BARS)
        assert {panel.compact_bar.itemData(i) for i in range(panel.compact_bar.count())} == set(BARS)
        panel.period_actions[bar].trigger()
        assert service.bar == bar
        finish_jobs(service)
        assert any(params["bar"] == bar for _, params in calls)
        assert panel.period_actions[bar].isChecked()
        assert panel.compact_bar.currentData() == bar
    finally:
        panel.close()
        panel.deleteLater()


def test_monthly_series_and_cross_period_indicator_use_real_close(service):
    from datetime import datetime
    from coinpilot_ai.market.intervals import shift
    from coinpilot_ai.market.indicators import IndicatorResult
    begin = int(datetime.fromisoformat("2024-01-01T00:00:00+00:00").timestamp()*1000)
    data = [(shift(begin, "1Mutc", i), 100., 130., 90., 100.+i*10, 10., 0., 0., 1) for i in range(3)]
    pair = (service.selected, "1Mutc")
    service.chart_feed.merge(pair, data, persist=False)
    series = service.chart_feed.get_series(pair)
    finish_jobs(service)
    period = series.periods[0]
    assert series.data.emas[0][1] == pytest.approx(100+2/(period+1)*10)
    canvas = CandleChart(service)
    try:
        canvas.set_context("demo", service.selected, "1Dutc")
        feb_end = shift(data[1][0], "1Mutc")
        canvas.set_data([(feb_end-86400000*i, 100., 130., 90., 100., 10., 0., 0., 1) for i in (2, 1, 0)])
        result = IndicatorResult("MA", (data[1][0],), {"value": (123.,)}, (True,))
        assert canvas.align_indicator(result, "1Mutc").lines["value"] == (None, 123., 123.)
    finally:
        canvas.close()
        canvas.deleteLater()


def test_monthly_visible_range_does_not_request_phantom_gaps(service, monkeypatch):
    from datetime import datetime
    from coinpilot_ai.market.intervals import shift
    begin = int(datetime.fromisoformat("2024-01-01T00:00:00+00:00").timestamp()*1000)
    pair = (service.selected, "1Mutc")
    data = [(shift(begin, pair[1], i), 100., 103., 99., 101., 10., 0., 0., 1) for i in range(5)]
    service.chart_feed.merge(pair, data, persist=False)
    calls = []
    monkeypatch.setattr(service.api, "get", lambda *args: calls.append(args))
    service.chart_feed.ensure_range(pair, begin, 5)
    finish_jobs(service)
    assert calls == []


def test_pan_drag_stays_anchored_when_older_history_prepends(chart, service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    interval = chart.interval
    later = candles(300, begin=1_700_300_000_000, interval=interval)
    earlier = candles(300, begin=1_700_300_000_000 - 300 * interval, interval=interval)
    feed.merge(pair, later, persist=False)
    series = feed.get_series(pair)
    finish_jobs(service)
    chart.bind_series(series)
    chart.follow = False
    chart.left_time = series.data.times[20]
    chart.repaint()
    start_left = chart.left_time
    main, _ = chart.plot_rects()
    start_pos = QPointF(420, 180)
    QApplication.sendEvent(chart, QMouseEvent(QMouseEvent.Type.MouseButtonPress, start_pos, start_pos,
        Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    mid_pos = QPointF(460, 180)
    QApplication.sendEvent(chart, QMouseEvent(QMouseEvent.Type.MouseMove, mid_pos, mid_pos,
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    expected_mid = start_left - (mid_pos.x() - start_pos.x()) / main.width() * chart.count * interval
    assert chart.left_time == pytest.approx(expected_mid)
    # 拖动期间后台前补 300 根历史，times[0] 前移，但画布时间位置必须连续跟手、不跳飞。
    feed.merge(pair, earlier, persist=False)
    finish_jobs(service)
    chart.bind_series(series)
    end_pos = QPointF(500, 180)
    QApplication.sendEvent(chart, QMouseEvent(QMouseEvent.Type.MouseMove, end_pos, end_pos,
        Qt.MouseButton.NoButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    QApplication.sendEvent(chart, QMouseEvent(QMouseEvent.Type.MouseButtonRelease, end_pos, end_pos,
        Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier))
    expected_end = start_left - (end_pos.x() - start_pos.x()) / main.width() * chart.count * interval
    assert chart.left_time == pytest.approx(expected_end)


def test_history_fill_preserves_cached_indicators_and_skips_main_rebuild_for_pane_only(service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    interval = 900_000
    later = candles(200, begin=1_700_200_000_000, interval=interval)
    earlier = candles(100, begin=1_700_200_000_000 - 100 * interval, interval=interval)
    service.chart_book.save_indicators([
        {"id": "ema20", "kind": "EMA", "params": {"period": 20}, "bar": "chart", "color": "#4f8cff", "width": 1.5, "visible": True},
        {"id": "rsi14", "kind": "RSI", "params": {"period": 14}, "bar": "chart", "color": "#f5b041", "width": 1.5, "visible": True},
    ])
    feed.merge(pair, later, persist=False)
    series = feed.get_series(pair)
    finish_jobs(service)
    panel = ChartPanel(service)
    panel.resize(950, 560)
    panel.show()
    app.processEvents()
    try:
        panel.flush_refresh()
        finish_jobs(service)
        panel.flush_refresh()
        assert len(panel.canvas.indicator_results) == 2
        assert all(len(res.times) == 200 for _, res in panel.canvas.indicator_results)
        # 补入较早缺失段后，规则侧默认仍等待新版，而图表渲染侧在后台重算期间保留旧版缓存不闪白。
        feed.merge(pair, earlier, persist=False)
        finish_series(app, series)
        strict = feed.indicator(series, {"id": "rsi14", "kind": "RSI", "params": {"period": 14}, "bar": "chart", "color": "#f5b041", "width": 1.5, "visible": True})
        stale = feed.indicator(series, {"id": "rsi14", "kind": "RSI", "params": {"period": 14}, "bar": "chart", "color": "#f5b041", "width": 1.5, "visible": True}, allow_stale=True)
        assert strict.times == ()
        assert len(stale.times) == 200
        panel.canvas.bind_series(series)
        assert all(len(res.times) == 200 for _, res in panel.canvas.indicator_results)
        panel.canvas.repaint()
        for strip in panel.indicator_strips:
            strip.repaint()
        finish_jobs(service)
        panel.flush_refresh()
        assert all(len(res.times) == 300 for _, res in panel.canvas.indicator_results)

        # 仅副图指标结果变化时，不应触发主图缓存层重建。
        panel.canvas.repaint()
        builds = panel.canvas.market_builds
        service.chart_book.save_indicators([
            {"id": "rsi14", "kind": "RSI", "params": {"period": 14}, "bar": "chart", "color": "#f5b041", "width": 1.5, "visible": True},
        ])
        finish_jobs(service)
        panel.canvas.calculate_indicators()
        panel.canvas.repaint()
        builds = panel.canvas.market_builds
        from coinpilot_ai.market.indicators import IndicatorResult
        setting, existing = panel.canvas.indicator_results[0]
        panel.canvas.indicator_results = [(setting, IndicatorResult(existing.kind, (), {}, (), existing.definition_id, existing.revision, existing.metadata))]
        panel.indicators_ready(pair)
        assert panel.refresh_timer.isActive()
        panel.flush_refresh()
        panel.canvas.repaint()
        assert panel.canvas.market_builds == builds
    finally:
        panel.close()
        panel.deleteLater()


def test_out_of_view_far_history_prepend_does_not_rebuild_visible_market_layer(chart, service, app):
    feed, pair = service.chart_feed, (service.selected, service.bar)
    interval = chart.interval
    main_rows = candles(2000, begin=1_702_000_000_000, interval=interval)
    far_earlier = candles(300, begin=1_702_000_000_000 - 300 * interval, interval=interval)
    feed.merge(pair, main_rows, persist=False)
    series = feed.get_series(pair)
    finish_jobs(service)
    chart.bind_series(series)
    chart.follow = False
    chart.left_time = series.data.times[1850]
    chart.count = 80
    chart.repaint()
    builds = chart.market_builds
    received = []
    feed.series_changed.connect(lambda change: received.append(change))
    feed.merge(pair, far_earlier, persist=False)
    finish_series(app, series)
    assert received
    affected = chart.bind_series(series, received[-1])
    chart.repaint()
    assert not affected
    assert chart.market_builds == builds
