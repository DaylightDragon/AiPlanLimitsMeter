"""PySide6 tray icon, dashboard window and settings dialog."""

from __future__ import annotations

import math
import os
import sys
import threading
import webbrowser
from pathlib import Path

from PySide6.QtCore import QLockFile, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QBrush,
    QColor,
    QFont,
    QIcon,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
)
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from . import APP_NAME
from .config import PLAN_LABELS, PLANS, Config, config_dir, resolve_config_path
from .formatting import (
    RU_WEEKDAYS_SHORT,
    build_tooltip,
    fmt_countdown,
    fmt_num,
    fmt_percent,
    fmt_reset,
)
from .localdb import candidate_db_paths
from .tracker import State, Tracker

CONSOLE_GO_URL = "https://opencode.ai/console/go"

# Muted mid-tone palette: enough depth for crisp white letters on the icon,
# yet soft and calm: sage green -> antique honey gold (50%) -> dusty terracotta (100%).
PASTEL_GREEN = (86, 145, 116)    # #569174
PASTEL_YELLOW = (168, 130, 62)   # #A8823E
PASTEL_CORAL = (190, 106, 103)   # #BE6A67
PASTEL_BLUE = (111, 143, 201)    # #6F8FC9
PASTEL_SLATE = (111, 123, 136)   # #6F7B88
WHITE_INK = "#FFFFFF"


def _lerp_rgb(a: tuple[int, int, int], b: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    return (
        int(round(a[0] + (b[0] - a[0]) * t)),
        int(round(a[1] + (b[1] - a[1]) * t)),
        int(round(a[2] + (b[2] - a[2]) * t)),
    )


def _pastel_color(fraction: float | None) -> QColor:
    """Smooth pastel scale: green at 0, yellow at 50%, muted coral at 100% (and above)."""
    if fraction is None or not isinstance(fraction, (int, float)) or not math.isfinite(fraction):
        return QColor(*PASTEL_SLATE)
    f = max(0.0, min(1.0, float(fraction)))
    if f <= 0.5:
        rgb = _lerp_rgb(PASTEL_GREEN, PASTEL_YELLOW, f / 0.5)
    else:
        rgb = _lerp_rgb(PASTEL_YELLOW, PASTEL_CORAL, (f - 0.5) / 0.5)
    return QColor(*rgb)


def color_for_fraction(fraction: float | None) -> str:
    return _pastel_color(fraction).name()


def meter_color(percent: float, status: str = "ok") -> str:
    if status != "ok" or percent >= 95:
        return QColor(*PASTEL_CORAL).name()
    if percent >= 75:
        return QColor(*PASTEL_YELLOW).name()
    return QColor(*PASTEL_BLUE).name()


def make_tray_icon(state: State | None) -> QIcon:
    """Draw a muted rounded badge with white text showing today's daily-budget usage."""
    size = 64
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    fraction = state.budget_fraction if state is not None else None
    if fraction is not None and (
        not isinstance(fraction, (int, float)) or not math.isfinite(fraction) or fraction < 0
    ):
        fraction = None
    elif fraction is not None:
        fraction = min(float(fraction), 999.0)
    color = _pastel_color(fraction)

    rect = QRectF(2.5, 2.5, size - 5, size - 5)
    # Soft vertical gradient + thin translucent inner highlight for a polished, modern badge.
    gradient = QLinearGradient(rect.topLeft(), rect.bottomLeft())
    gradient.setColorAt(0.0, color.lighter(110))
    gradient.setColorAt(1.0, color.darker(108))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QBrush(gradient))
    painter.drawRoundedRect(rect, 17, 17)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(255, 255, 255, 60), 1.3))
    painter.drawRoundedRect(rect.adjusted(0.9, 0.9, -0.9, -0.9), 16, 16)

    if fraction is None:
        text = "–"
    else:
        value = max(0, int(round(fraction * 100)))
        text = "999+" if value > 999 else f"{value}%"

    font = QFont()
    font.setBold(True)
    font.setWeight(QFont.Weight.DemiBold)
    if len(text) <= 2:
        px = 30
    elif len(text) == 3:
        px = 25
    elif len(text) == 4:
        px = 20
    else:
        px = 15
    font.setPixelSize(px)
    painter.setFont(font)
    # White letters on the muted background; a faint dark shadow keeps them crisp at 16-24 px.
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setPen(QColor(0, 0, 0, 38))
    painter.drawText(rect.translated(0, 1.0), Qt.AlignmentFlag.AlignCenter, text)
    painter.setPen(QColor(WHITE_INK))
    painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
    painter.end()
    return QIcon(pix)


def _style_bar(bar: QProgressBar, color: str) -> None:
    bar.setStyleSheet(
        "QProgressBar { background: #2A313C; border: none; border-radius: 4px; }"
        f"QProgressBar::chunk {{ background: {color}; border-radius: 4px; }}"
    )


class HistoryChart(QWidget):
    """Tiny bar chart of the last N days vs the daily budget line."""

    def __init__(self, parent: QWidget | None = None):
        super().__init__(parent)
        self._history = []
        self._budget = 100.0 / 30.0
        self.setFixedHeight(84)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def set_data(self, history, budget_percent: float) -> None:
        self._history = list(history or [])
        self._budget = max(0.001, float(budget_percent or 100.0 / 30.0))
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = self.width()
        h = self.height()
        left, right, top, bottom = 2.0, 2.0, 6.0, 18.0
        plot_w = max(1.0, w - left - right)
        plot_h = max(1.0, h - top - bottom)
        if not self._history:
            painter.setPen(QColor("#8b93a1"))
            painter.setFont(QFont(self.font().family(), 9))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "нет данных за выбранный период")
            painter.end()
            return

        values = []
        for d in self._history:
            try:
                v = float(d.percent)
            except (TypeError, ValueError):
                v = 0.0
            values.append(v if math.isfinite(v) and v > 0 else 0.0)
        max_val = max([self._budget * 1.35] + values + [0.001])

        n = len(self._history)
        slot = plot_w / n
        bar_w = max(4.0, min(18.0, slot * 0.62))

        # Dashed budget line in soft honey yellow.
        budget_y = top + plot_h * (1.0 - self._budget / max_val)
        pen = QPen(QColor(214, 184, 120, 200))
        pen.setStyle(Qt.PenStyle.DashLine)
        pen.setWidthF(1.1)
        painter.setPen(pen)
        painter.drawLine(QPointF(left, budget_y), QPointF(w - right, budget_y))

        font = QFont(self.font().family(), 7)
        painter.setFont(font)
        for i, day in enumerate(self._history):
            v = values[i]
            cx = left + slot * (i + 0.5)
            bar_h = plot_h * (v / max_val)
            bar_top = top + plot_h - bar_h
            if v > 0:
                bar_h = max(1.5, bar_h)
                bar_top = top + plot_h - bar_h
            ratio = v / self._budget if self._budget > 0 else 0.0
            color = _pastel_color(ratio)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            if v > 0:
                painter.drawRoundedRect(QRectF(cx - bar_w / 2, bar_top, bar_w, bar_h), 3.0, 3.0)

            is_today = i == n - 1
            painter.setPen(QColor("#E8ECF1") if is_today else QColor("#8793A1"))
            if is_today:
                bold_font = QFont(font)
                bold_font.setBold(True)
                painter.setFont(bold_font)
            else:
                painter.setFont(font)
            label = RU_WEEKDAYS_SHORT[day.day.weekday()]
            # 14 labels of 2 letters can be cramped; show every other day plus today.
            if n > 10 and i % 2 != (n - 1) % 2 and not is_today:
                continue
            painter.drawText(
                QRectF(cx - slot / 2, h - bottom + 2, slot, bottom - 2),
                Qt.AlignmentFlag.AlignCenter,
                label,
            )
        painter.end()


class DashboardWindow(QWidget):
    def __init__(self, on_refresh, on_settings, parent: QWidget | None = None):
        super().__init__(parent)
        self.setObjectName("dashboard")
        self.setWindowTitle(APP_NAME)
        self.setFixedWidth(390)
        self.allow_close = False
        self._on_refresh = on_refresh
        self._on_settings = on_settings
        self._meters: dict[str, dict] = {}
        self._build_ui()
        self._apply_style()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 10, 12, 10)
        root.setSpacing(8)

        # Header
        header = QHBoxLayout()
        header.setSpacing(4)
        title = QLabel("OpenCode Go · лимиты")
        title.setObjectName("title")
        header.addWidget(title)
        header.addStretch(1)
        refresh_btn = QPushButton("⟳")
        refresh_btn.setObjectName("iconbtn")
        refresh_btn.setToolTip("Обновить сейчас")
        refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        refresh_btn.clicked.connect(lambda: self._on_refresh(True))
        header.addWidget(refresh_btn)
        settings_btn = QPushButton("⚙")
        settings_btn.setObjectName("iconbtn")
        settings_btn.setToolTip("Настройки")
        settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        settings_btn.clicked.connect(self._on_settings)
        header.addWidget(settings_btn)
        root.addLayout(header)

        # Today card
        today_card = QFrame()
        today_card.setObjectName("card")
        tl = QVBoxLayout(today_card)
        tl.setContentsMargins(12, 9, 12, 10)
        tl.setSpacing(4)

        row = QHBoxLayout()
        sec = QLabel("СЕГОДНЯ")
        sec.setObjectName("section")
        row.addWidget(sec)
        row.addStretch(1)
        self.today_source = QLabel("—")
        self.today_source.setObjectName("muted_small")
        row.addWidget(self.today_source)
        tl.addLayout(row)

        row2 = QHBoxLayout()
        row2.setSpacing(6)
        self.today_value = QLabel("—")
        self.today_value.setObjectName("big")
        row2.addWidget(self.today_value)
        self.today_budget = QLabel("")
        self.today_budget.setObjectName("muted")
        row2.addWidget(self.today_budget, 0, Qt.AlignmentFlag.AlignBottom)
        row2.addStretch(1)
        self.today_badge = QLabel("")
        self.today_badge.setObjectName("badge")
        row2.addWidget(self.today_badge, 0, Qt.AlignmentFlag.AlignVCenter)
        tl.addLayout(row2)

        self.today_bar = QProgressBar()
        self.today_bar.setRange(0, 100)
        self.today_bar.setTextVisible(False)
        self.today_bar.setFixedHeight(8)
        tl.addWidget(self.today_bar)

        self.today_left = QLabel("")
        self.today_left.setObjectName("muted_small")
        self.today_left.setWordWrap(True)
        tl.addWidget(self.today_left)

        self.sync_line = QLabel("")
        self.sync_line.setObjectName("muted_small")
        self.sync_line.setWordWrap(True)
        self.sync_line.hide()
        tl.addWidget(self.sync_line)

        self.today_warning = QLabel("")
        self.today_warning.setObjectName("warn_small")
        self.today_warning.setWordWrap(True)
        self.today_warning.hide()
        tl.addWidget(self.today_warning)
        root.addWidget(today_card)

        # Meters card
        meters_card = QFrame()
        meters_card.setObjectName("card")
        ml = QVBoxLayout(meters_card)
        ml.setContentsMargins(12, 9, 12, 10)
        ml.setSpacing(6)
        sec2 = QLabel("ОКНА ЛИМИТОВ")
        sec2.setObjectName("section")
        ml.addWidget(sec2)

        for key, label in (("rolling", "5 часов"), ("weekly", "Неделя"), ("monthly", "Месяц")):
            box = QWidget()
            box.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            bl = QVBoxLayout(box)
            bl.setContentsMargins(0, 0, 0, 0)
            bl.setSpacing(3)
            top = QHBoxLayout()
            name = QLabel(label)
            top.addWidget(name)
            top.addStretch(1)
            value = QLabel("—")
            value.setObjectName("meter_value")
            top.addWidget(value)
            bl.addLayout(top)
            bar = QProgressBar()
            bar.setRange(0, 100)
            bar.setTextVisible(False)
            bar.setFixedHeight(7)
            bl.addWidget(bar)
            reset = QLabel("")
            reset.setObjectName("muted_small")
            bl.addWidget(reset)
            ml.addWidget(box)
            self._meters[key] = {"box": box, "value": value, "bar": bar, "reset": reset, "top": name}

        self.api_hint = QLabel("")
        self.api_hint.setObjectName("muted_small")
        self.api_hint.setWordWrap(True)
        self.api_hint.hide()
        ml.addWidget(self.api_hint)

        self.api_error_label = QLabel("")
        self.api_error_label.setObjectName("error_small")
        self.api_error_label.setWordWrap(True)
        self.api_error_label.hide()
        ml.addWidget(self.api_error_label)
        root.addWidget(meters_card)

        # History card
        hist_card = QFrame()
        hist_card.setObjectName("card")
        hl = QVBoxLayout(hist_card)
        hl.setContentsMargins(12, 9, 12, 9)
        hl.setSpacing(3)
        self.history_title = QLabel("ПОСЛЕДНИЕ 14 ДНЕЙ")
        self.history_title.setObjectName("section")
        hl.addWidget(self.history_title)
        self.chart = HistoryChart()
        hl.addWidget(self.chart)
        self.history_caption = QLabel("")
        self.history_caption.setObjectName("muted_small")
        self.history_caption.setWordWrap(True)
        hl.addWidget(self.history_caption)
        self.history_card = hist_card
        root.addWidget(hist_card)

        self.footer = QLabel("")
        self.footer.setObjectName("muted_small")
        self.footer.setWordWrap(True)
        root.addWidget(self.footer)

        # Device names / error texts may come from the network: never interpret them as rich text.
        for label in self.findChildren(QLabel):
            label.setTextFormat(Qt.TextFormat.PlainText)

    def _apply_style(self) -> None:
        self.setStyleSheet(
            """
            QWidget#dashboard { background: #15181E; }
            QLabel { color: #E8ECF1; font-size: 13px; }
            QLabel#title { color: #F2F5F8; font-size: 16px; font-weight: 600; }
            QLabel#section { color: #8793A1; font-size: 10px; font-weight: 600; }
            QLabel#big { color: #F4F7FA; font-size: 31px; font-weight: 700; }
            QLabel#muted { color: #9AA6B4; font-size: 13px; }
            QLabel#muted_small { color: #8793A1; font-size: 11px; }
            QLabel#warn_small { color: #D6B46F; font-size: 11px; }
            QLabel#error_small { color: #E3A29D; font-size: 11px; }
            QLabel#badge { border-radius: 10px; padding: 3px 9px; font-size: 11px; font-weight: 600; }
            QLabel#meter_value { color: #F2F5F8; font-size: 13px; font-weight: 600; }
            QFrame#card { background: #1E232B; border: 1px solid #2A313B; border-radius: 12px; }
            QPushButton#iconbtn { background: transparent; border: none; color: #9AA6B4;
                                  font-size: 17px; padding: 2px 6px; border-radius: 6px; }
            QPushButton#iconbtn:hover { color: #F2F5F8; background: #262D38; }
            QPushButton#iconbtn:pressed { color: #8FB5F2; }
            """
        )

    def set_loading(self) -> None:
        self.footer.setText("обновление…")

    def update_state(self, state: State) -> None:
        # ---- Today ----
        if state.today_percent is not None:
            frac = state.budget_fraction if state.budget_fraction is not None else 0.0
            if not isinstance(frac, (int, float)) or not math.isfinite(frac) or frac < 0:
                frac = 0.0
            self.today_value.setText(fmt_percent(state.today_percent, 2))
            self.today_budget.setText(f"из {fmt_percent(state.budget_percent, 2)}")
            pct_of_day = min(9999.0, frac * 100.0)
            badge_text = f"{fmt_num(pct_of_day, 0)}% дня"
            if frac >= 1.0:
                badge_text += " · перерасход"
            qc = _pastel_color(frac)
            color = qc.name()
            badge_text_color = qc.lighter(128).name()
            self.today_badge.setText(badge_text)
            self.today_badge.setStyleSheet(
                f"background: rgba({qc.red()}, {qc.green()}, {qc.blue()}, 0.22);"
                f"color: {badge_text_color}; border: 1px solid rgba({qc.red()}, {qc.green()}, {qc.blue()}, 0.55);"
                "border-radius: 10px; padding: 3px 9px; font-size: 11px; font-weight: 600;"
            )
            self.today_bar.setValue(max(0, min(100, int(round(pct_of_day)))))
            _style_bar(self.today_bar, color)
            left = state.budget_percent - state.today_percent
            if left >= 0:
                self.today_left.setText(
                    f"Осталось на сегодня: {fmt_percent(left, 2)} месячного лимита "
                    f"({fmt_percent(left / state.budget_percent * 100.0, 0)} дневного бюджета)"
                )
            else:
                self.today_left.setText(
                    f"Перерасход дневного бюджета: {fmt_percent(-left, 2)} месячного лимита"
                )
            if state.today_source == "local_db+sync":
                self.today_source.setText("локальная БД + синк")
            elif state.today_source == "local_db":
                self.today_source.setText("локальная БД OpenCode")
            elif state.today_source == "api":
                self.today_source.setText("оценка по API (±0,2%)")
            else:
                self.today_source.setText("—")
        else:
            self.today_value.setText("—")
            self.today_budget.setText(f"из {fmt_percent(state.budget_percent, 2)}")
            self.today_badge.setText("нет данных")
            self.today_badge.setStyleSheet(
                "background: rgba(111, 123, 136, 0.20); color: #B9C3CF;"
                "border: 1px solid rgba(111, 123, 136, 0.45); border-radius: 10px; padding: 3px 9px;"
                "font-size: 11px; font-weight: 600;"
            )
            self.today_bar.setValue(0)
            _style_bar(self.today_bar, QColor(*PASTEL_SLATE).name())
            self.today_left.setText(
                "Нет данных: укажите API-ключ или проверьте путь к базе OpenCode в настройках."
                if not state.local_db_available and not state.has_api_key
                else "Нет данных о расходе за сегодня."
            )
            self.today_source.setText("—")

        if state.sync_devices:
            parts = []
            for dev in state.sync_devices:
                label = "это устройство" if dev.is_self else dev.name
                parts.append(f"{label}: {fmt_percent(dev.today_percent, 2)}")
            text = "Устройства: " + " · ".join(parts)
            if state.sync_updated:
                text += f" · обмен {state.sync_updated.astimezone().strftime('%H:%M:%S')}"
            self.sync_line.setText(text)
            self.sync_line.show()
        elif state.sync_enabled and not state.sync_error:
            self.sync_line.setText("Синк настроен: ждём первый успешный обмен…")
            self.sync_line.show()
        else:
            self.sync_line.hide()

        warnings: list[str] = []
        if state.fatal_error:
            warnings.append(state.fatal_error)
        if state.sync_enabled and state.sync_error:
            warnings.append(f"Синк: {state.sync_error}")
        if state.api_vs_local_gap is not None and state.api_vs_local_gap >= 1.0:
            warnings.append(
                f"По API сегодня израсходовано примерно на {fmt_percent(state.api_vs_local_gap, 1)} больше — "
                "возможно, есть использование с другого устройства."
            )
        if warnings:
            self.today_warning.setText("\n".join(warnings))
            self.today_warning.show()
        else:
            self.today_warning.hide()

        # ---- Meters ----
        meters_by_key = {m.key: m for m in state.meters}
        any_meter = bool(meters_by_key)
        for key, widgets in self._meters.items():
            meter = meters_by_key.get(key)
            widgets["box"].setVisible(any_meter and meter is not None)
            if meter is None:
                continue
            status_suffix = "" if meter.status == "ok" else " · лимит"
            meter_pct = meter.percent if math.isfinite(meter.percent) else 0.0
            widgets["value"].setText(f"{int(round(meter_pct))}%{status_suffix}")
            widgets["bar"].setValue(max(0, min(100, int(round(meter_pct)))))
            _style_bar(widgets["bar"], meter_color(meter.percent, meter.status))
            reset_text = "—"
            if meter.resets_at is not None:
                reset_text = f"сброс {fmt_reset(meter.resets_at, state.now)} · через {fmt_countdown(meter.resets_at, state.now)}"
            widgets["reset"].setText(reset_text)

        if any_meter:
            self.api_hint.hide()
        elif not state.has_api_key:
            self.api_hint.setText(
                "API-ключ не задан. Создайте Personal API key в Console → Account → Personal API keys "
                "и укажите его в настройках (⚙) или в OPENCODE_API_KEY — тогда здесь появятся окна "
                "5 часов / неделя / месяц."
            )
            self.api_hint.show()
        else:
            self.api_hint.setText("Данных API пока нет.")
            self.api_hint.show()

        if state.api_error:
            self.api_error_label.setText(f"⚠ {state.api_error}")
            self.api_error_label.show()
        else:
            self.api_error_label.hide()

        # ---- History ----
        self.history_title.setText(f"ПОСЛЕДНИЕ {state.history_days} ДНЕЙ")
        if state.history:
            self.history_card.show()
            self.chart.set_data(state.history, state.budget_percent)
            caption = f"%, месячного лимита · пунктир — дневной бюджет {fmt_percent(state.budget_percent, 2)}"
            if state.today_source == "local_db+sync":
                caption += " · сумма устройств"
            self.history_caption.setText(caption)
        else:
            if state.local_db_available:
                self.history_card.show()
                self.chart.set_data([], state.budget_percent)
                self.history_caption.setText("за выбранный период записей нет")
            elif state.local_db_error:
                self.history_card.show()
                self.chart.set_data([], state.budget_percent)
                self.history_caption.setText(f"Локальная БД: {state.local_db_error}")
            else:
                self.history_card.hide()

        # ---- Footer ----
        parts = [f"обновлено {state.now.strftime('%H:%M:%S')}"]
        if state.api_updated:
            parts.append(f"API {state.api_updated.astimezone().strftime('%H:%M:%S')}")
        if state.local_db_error and not state.local_db_available:
            parts.append(state.local_db_error)
        self.footer.setText(" · ".join(parts))
        self.layout().activate()
        self.adjustSize()

    def closeEvent(self, event) -> None:  # noqa: N802
        if self.allow_close:
            event.accept()
        else:
            event.ignore()
            self.hide()


class SettingsDialog(QDialog):
    def __init__(self, config: Config, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle("OpenCode Limits Meter — настройки")
        self.setMinimumWidth(480)
        self._config = config
        layout = QVBoxLayout(self)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        self.key_edit = QLineEdit(config.api_key)
        self.key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.key_edit.setPlaceholderText("oc_sk_... (Personal API key из Console)")
        form.addRow("API-ключ:", self.key_edit)

        key_note = QLabel(
            "Ключ хранится в config.json с правами 600. Переменные окружения "
            "OPENCODE_GO_API_KEY / OPENCODE_API_KEY имеют приоритет. Нужен ключ подписчика Go "
            "(на Go Teams — ключ любого участника)."
        )
        key_note.setWordWrap(True)
        key_note.setStyleSheet("color: #8b93a1; font-size: 11px;")
        form.addRow("", key_note)

        self.plan_combo = QComboBox()
        for plan in PLANS:
            self.plan_combo.addItem(PLAN_LABELS[plan], plan)
        idx = self.plan_combo.findData(config.plan)
        if idx >= 0:
            self.plan_combo.setCurrentIndex(idx)
        form.addRow("Тариф:", self.plan_combo)

        self.budget_spin = QDoubleSpinBox()
        self.budget_spin.setDecimals(3)
        self.budget_spin.setRange(0.1, 100.0)
        self.budget_spin.setSingleStep(0.1)
        self.budget_spin.setSuffix(" %")
        self.budget_spin.setValue(config.daily_budget_percent)
        form.addRow("Дневной бюджет:", self.budget_spin)

        self.refresh_spin = QSpinBox()
        self.refresh_spin.setRange(15, 3600)
        self.refresh_spin.setSingleStep(15)
        self.refresh_spin.setSuffix(" с")
        self.refresh_spin.setValue(config.refresh_interval_sec)
        form.addRow("Опрос API:", self.refresh_spin)

        self.day_start_spin = QSpinBox()
        self.day_start_spin.setRange(0, 23)
        self.day_start_spin.setSuffix(" ч")
        self.day_start_spin.setValue(int(config.day_start_hour))
        form.addRow("Начало дня:", self.day_start_spin)
        day_note = QLabel(
            "Сутки считаются с этого часа по местному времени: при 5 всё, что с 00:00 до 04:59, "
            "относится к предыдущему дню."
        )
        day_note.setWordWrap(True)
        day_note.setStyleSheet("color: #8b93a1; font-size: 11px;")
        form.addRow("", day_note)

        sync_title = QLabel("Синхронизация между устройствами (необязательно)")
        sync_title.setStyleSheet("font-weight: 600; padding-top: 4px;")
        form.addRow(sync_title)
        self.sync_url_edit = QLineEdit(config.sync_url)
        self.sync_url_edit.setPlaceholderText("https://<проект>.vercel.app/api/sync")
        form.addRow("URL синка:", self.sync_url_edit)
        self.sync_token_edit = QLineEdit(config.sync_token)
        self.sync_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.sync_token_edit.setPlaceholderText("общий токен SYNC_TOKEN")
        form.addRow("Токен синка:", self.sync_token_edit)
        self.device_name_edit = QLineEdit(config.device_name)
        self.device_name_edit.setPlaceholderText("имя устройства, видно на других устройствах")
        form.addRow("Имя устройства:", self.device_name_edit)
        sync_note = QLabel(
            "Хранятся последние 10 дней на устройство; сегодняшняя запись перезаписывается до конца дня. "
            "Обмен с сервером — не чаще раза в 10 минут; если сервер недоступен, раунд пропускается "
            "до следующей попытки."
        )
        sync_note.setWordWrap(True)
        sync_note.setStyleSheet("color: #8b93a1; font-size: 11px;")
        form.addRow("", sync_note)

        db_row = QWidget()
        db_layout = QHBoxLayout(db_row)
        db_layout.setContentsMargins(0, 0, 0, 0)
        self.db_edit = QLineEdit(config.local_db_path)
        auto_paths = ", ".join(str(p) for p in candidate_db_paths()[:2])
        self.db_edit.setPlaceholderText(f"авто: {auto_paths}")
        db_layout.addWidget(self.db_edit, 1)
        browse_btn = QPushButton("…")
        browse_btn.setFixedWidth(32)
        browse_btn.clicked.connect(self._browse_db)
        db_layout.addWidget(browse_btn)
        form.addRow("База OpenCode:", db_row)

        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _browse_db(self) -> None:
        start_dir = str(Path.home() / ".local" / "share" / "opencode")
        path, _ = QFileDialog.getOpenFileName(
            self,
            "База данных OpenCode",
            start_dir,
            "SQLite (*.db *.sqlite *.sqlite3);;Все файлы (*)",
        )
        if path:
            self.db_edit.setText(path)

    def result_config(self) -> Config:
        cfg = Config(**{name: getattr(self._config, name) for name in Config.__dataclass_fields__})
        cfg.api_key = self.key_edit.text().strip()
        cfg.plan = self.plan_combo.currentData() or "go"
        cfg.daily_budget_percent = float(self.budget_spin.value())
        cfg.refresh_interval_sec = int(self.refresh_spin.value())
        cfg.day_start_hour = int(self.day_start_spin.value())
        cfg.sync_url = self.sync_url_edit.text().strip()
        cfg.sync_token = self.sync_token_edit.text().strip()
        cfg.device_name = self.device_name_edit.text().strip()
        cfg.local_db_path = self.db_edit.text().strip()
        cfg.normalize()
        return cfg


class _Bridge(QObject):
    refreshed = Signal(object)


class TrayApp:
    def __init__(self, config_path: str | Path | None = None):
        self.config_path = resolve_config_path(config_path)
        self.config = Config.load(self.config_path)
        self.tracker = Tracker(self.config)

        app = QApplication.instance()
        if app is None:
            app = QApplication(sys.argv[:1])
        self.app = app
        self.app.setApplicationName(APP_NAME)
        self.app.setQuitOnLastWindowClosed(False)

        self._state: State | None = None
        self._refreshing = False
        self._quitting = False
        self._positioned = False
        self._last_icon_key: object = object()
        self._last_tooltip: str | None = None

        self.bridge = _Bridge()
        self.bridge.refreshed.connect(self._on_state)

        self.dashboard = DashboardWindow(self.refresh_async, self.open_settings)

        self.menu = QMenu()
        act_open = QAction("Открыть панель", self.menu)
        act_open.triggered.connect(self.show_dashboard)
        self.menu.addAction(act_open)
        act_refresh = QAction("Обновить", self.menu)
        act_refresh.triggered.connect(lambda: self.refresh_async(True))
        self.menu.addAction(act_refresh)
        self.menu.addSeparator()
        act_settings = QAction("Настройки…", self.menu)
        act_settings.triggered.connect(self.open_settings)
        self.menu.addAction(act_settings)
        act_console = QAction("Открыть консоль Go", self.menu)
        act_console.triggered.connect(lambda: webbrowser.open(CONSOLE_GO_URL))
        self.menu.addAction(act_console)
        self.menu.addSeparator()
        act_quit = QAction("Выход", self.menu)
        act_quit.triggered.connect(self.quit)
        self.menu.addAction(act_quit)

        self.tray: QSystemTrayIcon | None = None
        if QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = QSystemTrayIcon(make_tray_icon(None), self.app)
            self.tray.setToolTip("OpenCode Go — лимиты")
            self.tray.setContextMenu(self.menu)
            self.tray.activated.connect(self._on_tray_activated)
            self.tray.show()
        else:
            print(
                "OpenCode Limits Meter: системный трей недоступен — открываю окно панели.",
                file=sys.stderr,
            )
            self.app.setQuitOnLastWindowClosed(True)
            self.show_dashboard()

        self.timer = QTimer()
        self.timer.timeout.connect(lambda: self.refresh_async(False))
        self.timer.start(self.config.refresh_interval_sec * 1000)
        QTimer.singleShot(0, lambda: self.refresh_async(False))

    # ---------- tray / window actions ----------
    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self.toggle_dashboard()

    def toggle_dashboard(self) -> None:
        if self.dashboard.isVisible():
            self.dashboard.hide()
        else:
            self.show_dashboard()

    def show_dashboard(self) -> None:
        if self._state is not None:
            self.dashboard.update_state(self._state)
        if not self._positioned:
            self._positioned = True
            screen = self.app.primaryScreen()
            if screen is not None:
                geo = screen.availableGeometry()
                self.dashboard.adjustSize()
                x = geo.right() - self.dashboard.width() - 24
                y = geo.bottom() - self.dashboard.height() - 56
                self.dashboard.move(max(geo.left(), x), max(geo.top(), y))
        self.dashboard.show()
        self.dashboard.raise_()
        self.dashboard.activateWindow()

    def open_settings(self) -> None:
        dialog = SettingsDialog(self.config, parent=self.dashboard if self.dashboard.isVisible() else None)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            new_config = dialog.result_config()
            try:
                new_config.save(self.config_path)
            except OSError as exc:
                self._show_error_state(f"не удалось сохранить настройки: {exc}")
                return
            self.config = new_config
            self.tracker = Tracker(new_config)
            self.timer.start(new_config.refresh_interval_sec * 1000)
            self.refresh_async(True)

    def quit(self) -> None:
        self._quitting = True
        self.dashboard.allow_close = True
        if self.tray is not None:
            self.tray.hide()
        self.app.quit()

    # ---------- data refresh ----------
    def refresh_async(self, force: bool = False) -> None:
        if self._refreshing:
            return
        self._refreshing = True
        if force and self.dashboard.isVisible():
            self.dashboard.set_loading()
        tracker = self.tracker

        def work() -> None:
            try:
                state = tracker.refresh(fetch_models=force, force_api=force)
            except Exception as exc:  # noqa: BLE001
                state = tracker.error_state(f"внутренняя ошибка: {exc}")
            self.bridge.refreshed.emit(state)

        threading.Thread(target=work, name="oc-limits-refresh", daemon=True).start()

    def _show_error_state(self, message: str) -> None:
        state = self.tracker.error_state(message)
        if self._state is not None:
            state.today_percent = self._state.today_percent
            state.today_source = self._state.today_source
            state.budget_fraction = self._state.budget_fraction
            state.history = self._state.history
            state.local_db_available = self._state.local_db_available
        self._on_state(state)

    def _on_state(self, state: State) -> None:
        self._refreshing = False
        self._state = state
        if self.tray is not None:
            frac = state.budget_fraction
            if frac is None or not isinstance(frac, (int, float)) or not math.isfinite(frac) or frac < 0:
                icon_key: object = None
            else:
                # Icon only shows the integer percent: skip re-rendering and the tray DBus call
                # when that percent has not changed since the previous refresh.
                icon_key = int(round(min(frac, 999.0) * 100))
            if icon_key != self._last_icon_key:
                self._last_icon_key = icon_key
                self.tray.setIcon(make_tray_icon(state))
            tip = build_tooltip(state)[:250]
            if tip != self._last_tooltip:
                self._last_tooltip = tip
                self.tray.setToolTip(tip)
        # The hidden dashboard is updated lazily in show_dashboard(); when visible we refresh it.
        if self.dashboard.isVisible():
            self.dashboard.update_state(state)

    def exec(self) -> int:
        return self.app.exec()


def _instance_server_name() -> str:
    user = os.getuid() if hasattr(os, "getuid") else os.environ.get("USERNAME", "user")
    return f"opencode-limits-meter-{user}"


def _notify_running_instance(server_name: str) -> bool:
    """If another instance is listening, ask it to show the dashboard."""
    sock = QLocalSocket()
    sock.connectToServer(server_name)
    if not sock.waitForConnected(250):
        return False
    sock.write(b"show\n")
    sock.flush()
    sock.waitForBytesWritten(250)
    sock.waitForReadyRead(500)
    sock.disconnectFromServer()
    return True


def run_gui(config_path: str | Path | None = None) -> int:
    server_name = _instance_server_name()
    if _notify_running_instance(server_name):
        return 0

    # QLockFile creates instance.lock inside the config directory; on a fresh
    # Windows (or Linux) profile that directory does not exist yet, and Qt would
    # fail with "Got unexpected locking error 3" (ERROR_PATH_NOT_FOUND).
    cfg_dir = config_dir()
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

    # Cross-platform guard against duplicate tray icons (also covers the tiny
    # race before QLocalServer starts listening).
    lock = QLockFile(str(cfg_dir / "instance.lock"))
    lock.setStaleLockTime(0)
    locked = lock.tryLock(200)
    if not locked and lock.error() == QLockFile.LockError.LockFailedError:
        return 0  # another instance really holds the lock

    app = TrayApp(config_path)
    app._lock = lock if locked else None

    server = QLocalServer(app.app)
    QLocalServer.removeServer(server_name)
    if server.listen(server_name):
        def on_new_connection() -> None:
            while server.hasPendingConnections():
                conn = server.nextPendingConnection()
                if conn is not None:
                    conn.waitForReadyRead(150)
                    conn.readAll()
                    app.show_dashboard()
                    conn.write(b"ok\n")
                    conn.flush()
                    conn.waitForBytesWritten(150)
                    conn.disconnectFromServer()

        server.newConnection.connect(on_new_connection)
    app._server = server
    return app.exec()
