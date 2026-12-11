from __future__ import annotations

from datetime import datetime, timedelta
import pathlib
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pyping_app.core import PingBackend
from pyping_app.gui import MIN_LOG_HEIGHT, PingApp, TimeRangeDialog
from pyping_app.storage import SessionStore


def run_session_smoke() -> None:
    root = tk.Tk()
    root.withdraw()
    app = PingApp(root, lang="zh_CN")
    values = iter((None, 3.5, 3.5))
    app.backend = PingBackend(lambda *args, **kwargs: next(values))
    app.host_var.set("127.0.0.1")
    app.count_var.set("3")
    app.interval_var.set("0.1")
    app.start_ping()
    deadline = time.monotonic() + 3
    while app.running and time.monotonic() < deadline:
        root.update()
        time.sleep(0.02)
    root.update()
    assert not app.running
    assert app.current_store is not None
    assert app.current_store.count() == 3
    assert "disabled" not in app.chart_btn.state()

    bounds = app.current_store.bounds()
    assert bounds is not None
    store = app.current_store
    main_thread = threading.get_ident()
    overview = store.chart_overview
    snapshot = store.chart_snapshot

    def checked_overview():
        assert threading.get_ident() != main_thread
        return overview()

    def checked_snapshot(*args, **kwargs):
        assert threading.get_ident() != main_thread
        return snapshot(*args, **kwargs)

    def select_failure_window(dialog):
        assert threading.get_ident() == main_thread
        assert len(dialog.events) == 1 and dialog.events[0].recovered
        result = []

        def choose():
            try:
                notebook, = dialog.dialog.winfo_children()
                notebook.select(1)
                frame = notebook.nametowidget(notebook.tabs()[1])
                table, actions = frame.winfo_children()
                tree = next(widget for widget in table.winfo_children() if isinstance(widget, ttk.Treeview))
                event_id, = tree.get_children()
                assert int(tree.item(event_id, "values")[2]) == 1
                tree.selection_set(event_id)
                tree.event_generate("<<TreeviewSelect>>")
                button = actions.winfo_children()[0]
                assert "disabled" not in button.state()
                button.invoke()
                result.append(True)
            finally:
                if dialog.dialog.winfo_exists():
                    dialog._cancel()

        root.after(50, choose)
        selected = show_dialog(dialog)
        assert result == [True]
        assert selected == (bounds[0], bounds[1] + timedelta(microseconds=1))
        return selected

    show_dialog = TimeRangeDialog.show
    with mock.patch.object(store, "chart_overview", side_effect=checked_overview), mock.patch.object(
        store, "chart_snapshot", side_effect=checked_snapshot,
    ), mock.patch.object(TimeRangeDialog, "show", select_failure_window):
        app.generate_chart()
        assert "disabled" in app.chart_btn.state()
        deadline = time.monotonic() + 3
        while app.chart_query_in_progress and time.monotonic() < deadline:
            root.update()
            time.sleep(0.02)

    chart, = app.chart_windows
    chart.draw_chart()
    assert chart.stats.total == 3
    assert len(chart.canvas.find_all()) > 0
    assert "disabled" not in app.chart_btn.state()

    app.change_language("en_US")
    root.update_idletasks()
    assert app.lang == "en_US"
    assert app.metric_vars["total_packets"].get() == "3"
    assert chart.winfo_exists(), "language switch destroyed an unsaved chart window"

    app.theme_var.set("dark")
    app.change_theme()
    root.update_idletasks()
    assert app.palette["window"] == "#202020"
    assert app.output.cget("background") == app.palette["control"]

    app.theme_var.set("light")
    app.change_theme()
    root.update_idletasks()
    assert app.palette["window"] == "#F3F3F3"
    style = ttk.Style(root)
    assert style.lookup("TFrame", "background") == app.palette["surface"]
    assert style.lookup("Root.TFrame", "background") == app.palette["window"]
    assert style.lookup("TEntry", "fieldbackground") == app.palette["control"]

    entry_heights = {
        widget.winfo_reqheight()
        for widget in (app.host_entry, app.size_entry, app.interval_entry, app.timeout_entry, app.count_entry)
    }
    assert len(entry_heights) == 1, entry_heights

    # Cancelling an unsaved-chart prompt must not partially stop the main app.
    app.running = True
    app.stop_event.clear()
    chart.dirty = True
    with mock.patch.object(messagebox, "askyesno", return_value=True), mock.patch.object(
        messagebox, "askyesnocancel", return_value=None
    ):
        app.on_close()
    root.update_idletasks()
    assert root.winfo_exists()
    assert not app.stop_event.is_set()
    assert app.status_after_id is not None
    assert chart.winfo_exists()

    app.running = False
    chart.dirty = False
    app.on_close()


def run_stale_chart_query_smoke() -> None:
    root = tk.Tk()
    root.withdraw()
    app = PingApp(root)
    store = SessionStore()
    app.current_store = store
    app.persisted_count = 1
    now = datetime.now()
    entered = threading.Event()
    release = threading.Event()
    completed = threading.Event()

    def delayed_overview():
        entered.set()
        release.wait(2)
        completed.set()
        return (now, now), 1, []

    with mock.patch.object(store, "chart_overview", side_effect=delayed_overview), mock.patch.object(
        messagebox, "askyesno", return_value=True,
    ), mock.patch.object(TimeRangeDialog, "show") as show_dialog:
        app.generate_chart()
        try:
            assert entered.wait(2)
            app.clear_session_data()
            assert app.current_store is None
            assert not app.chart_query_in_progress
        finally:
            release.set()
        assert completed.wait(2)
        deadline = time.monotonic() + 0.12
        while time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)
        show_dialog.assert_not_called()
        assert not app.chart_windows

    app.on_close()


def run_startup_layout_smoke() -> None:
    root = tk.Tk()
    app = PingApp(root, lang="zh_CN")
    root.update()
    root.update_idletasks()
    assert root.winfo_width() <= root.winfo_screenwidth()
    assert root.winfo_height() <= root.winfo_screenheight()
    expected_log_height = MIN_LOG_HEIGHT - 12 if root.winfo_screenheight() >= 700 else 56
    assert app.output.winfo_height() >= expected_log_height, app.output.winfo_height()
    assert app.output.winfo_ismapped()
    app.on_close()


if __name__ == "__main__":
    run_session_smoke()
    run_stale_chart_query_smoke()
    run_startup_layout_smoke()
    print("GUI smoke: OK")
