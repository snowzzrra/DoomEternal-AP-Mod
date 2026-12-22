"""Render diagnostic state and dispatch Help actions by enum."""

from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ..events import ActionId
from ..presenters.diagnostics_presenter import DiagnosticsModel
from .controls import ActionFeedback, ToggleSwitch, _card, _label, readable_tooltip
from .doom_style import DoomButton as QPushButton
from .strings import text as player_text


class _SetupDetail(QLabel):
    def __init__(self):
        super().__init__()
        self.setObjectName("muted")
        self.setWordWrap(True)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.hide()

    def setText(self, value):
        super().setText(value)
        self.setVisible(bool(value.strip()))


class HelpView(QScrollArea):
    repair_confirmed = Signal()
    _label = staticmethod(_label)
    _card = staticmethod(_card)

    def __init__(self, controller, actions, ap_save_button, session_log, session_card, inventory_status, inventory_button, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.actions = actions
        self.ap_save_button = ap_save_button
        self.room_card = session_card
        self.room_card.hide()
        self.inventory_status = inventory_status
        self.inventory_button = inventory_button
        self.symptom_toggles = []
        self.symptom_buttons = {}
        self._build(session_log, session_card)
        self.viewport().installEventFilter(self)

    def render(self, model: DiagnosticsModel, colors):
        self.doctor_status.setText(model.title)
        self.doctor_status.setStyleSheet(f"color:{colors[model.color]};")
        self.doctor_evidence.setText(model.summary)
        self.doctor_action.setText(model.action)
        self.fix_button.setEnabled(model.can_fix)
        hint = "" if model.can_fix else player_text("launcher.help", "check_first")
        self.fix_button.setToolTip(readable_tooltip(hint))

    def show_report_status(self, message, *, busy=False):
        self.report_button.setEnabled(not busy)
        self.report_status.setText(message)
        self.report_status.setVisible(bool(message))
        self.report_progress.setVisible(busy)

    def _button(self, label, action, kind="secondary"):
        button = QPushButton(label)
        button.setObjectName(kind)
        button.clicked.connect(self.actions[action])
        return button

    def _build(self, session_log, session_card):
        body = QWidget()
        self.columns = QGridLayout(body)
        self.columns.setContentsMargins(24, 24, 24, 24)
        self.columns.setHorizontalSpacing(32)
        self.columns.setVerticalSpacing(24)
        self.left = QWidget()
        self.right = QWidget()
        self.columns.addWidget(self.left, 0, 0)
        self.columns.addWidget(self.right, 1, 0)
        self._two_columns = None
        layout = QVBoxLayout(self.left)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._label(player_text("launcher.navigation", "help"), "title"))
        self._heading(layout, "launcher.help", "your_setup", gap=16)
        self._setup(layout)
        self._heading(layout, "launcher.help", "whats_wrong")
        self._symptoms(layout)
        self.advanced_toggle = QPushButton(player_text("launcher.help", "advanced"))
        self.advanced_toggle.setObjectName("link")
        self.advanced_toggle.setProperty("compact", True)
        self.advanced_toggle.setCheckable(True)
        self.advanced_toggle.toggled.connect(self._toggle_advanced)
        layout.addWidget(self.advanced_toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        self._heading(layout, "launcher.ui", "report_a_problem")
        layout.addWidget(self._label(player_text("launcher.help", "report_help")))
        layout.addSpacing(12)
        reports = QHBoxLayout()
        reports.setSpacing(12)
        self.report_button = self._button(player_text('launcher.ui', 'save_support_report'), ActionId.SAVE_REPORT)
        reports.addWidget(self.report_button)
        reports.addWidget(self._button(player_text('launcher.ui', 'open_github_issue'), ActionId.OPEN_ISSUE, 'link'))
        reports.addStretch()
        sections = QVBoxLayout()
        sections.setSpacing(24)
        sections.addLayout(reports)
        self.report_status = self._label("")
        self.report_progress = QProgressBar()
        self.report_progress.setRange(0, 0)
        self.report_progress.setTextVisible(False)
        self.report_progress.setFixedSize(320, 4)
        activity = QVBoxLayout()
        activity.setSpacing(8)
        activity.addWidget(self.report_status)
        activity.addWidget(self.report_progress)
        sections.addLayout(activity)
        self.show_report_status("")
        sections.addWidget(session_card)
        log = session_log.findChild(QPlainTextEdit)
        session_log.setVisible(not log.document().isEmpty())
        log.textChanged.connect(lambda: session_log.setVisible(not log.document().isEmpty()))
        sections.addWidget(session_log)
        layout.addLayout(sections)
        layout.addSpacing(16)
        layout.addStretch()
        self.advanced = self.right
        self.advanced.hide()
        self._advanced(self.advanced)
        self.setWidgetResizable(True)
        self.setWidget(body)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._arrange_columns(self.viewport().width(), self.viewport().height())

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.Resize:
            self._arrange_columns(event.size().width(), event.size().height())
        return super().eventFilter(watched, event)

    def _arrange_columns(self, width, height):
        two = width - 48 >= 1100
        if two:
            self.right.setFixedHeight(max(0, height - 48))
        else:
            self.right.setMinimumHeight(0)
            self.right.setMaximumHeight(16777215)
        if two == self._two_columns:
            return
        self._two_columns = two
        self.columns.removeWidget(self.left)
        self.columns.removeWidget(self.right)
        self.columns.addWidget(self.left, 0, 0)
        self.columns.addWidget(self.right, 0 if two else 1, 1 if two else 0, Qt.AlignmentFlag.AlignTop)
        self.columns.setColumnStretch(0, 1)
        self.columns.setColumnStretch(1, int(two))

    def _setup(self, layout):
        section = QWidget()
        layout.addWidget(section)
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        self.doctor_status = self._label(player_text("launcher.support", "not_checked"))
        self.doctor_room_status = self._label(player_text("launcher.support", "not_checked"))
        for key, state in (("game_setup", self.doctor_status), ("room_mod", self.doctor_room_status)):
            row = QHBoxLayout()
            row.setSpacing(12)
            label = self._label(player_text("common", "room_mod") if key == "room_mod" else player_text("launcher.ui", key))
            label.setFixedWidth(168)
            row.addWidget(label)
            state.setProperty("tone", "muted")
            row.addWidget(state, 1)
            layout.addLayout(row)
        buttons = QHBoxLayout()
        buttons.setSpacing(12)
        buttons.addWidget(self._button(player_text('common', 'check_setup'), ActionId.DIAGNOSE, 'primary'))
        self.fix_button = self._button(player_text('launcher.ui', 'fix_setup'), ActionId.FIX_SETUP)
        self.fix_button.setEnabled(False)
        self.fix_button.setToolTip(readable_tooltip(player_text("launcher.help", "check_first")))
        buttons.addWidget(self.fix_button)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.doctor_evidence = _SetupDetail()
        self.doctor_room_evidence = _SetupDetail()
        self.doctor_action = _SetupDetail()
        for detail in (self.doctor_evidence, self.doctor_room_evidence, self.doctor_action):
            layout.addWidget(detail)
        self.repair_preview = QWidget()
        preview = QVBoxLayout(self.repair_preview)
        preview.setContentsMargins(0, 0, 0, 0)
        preview.setSpacing(12)
        self.repair_changes = self._label("")
        self.repair_changes.setTextFormat(Qt.TextFormat.PlainText)
        preview.addWidget(self.repair_changes)
        apply = QPushButton(player_text("launcher.ui", "apply_repair"))
        apply.clicked.connect(self.repair_confirmed.emit)
        cancel = QPushButton(player_text("launcher.items", "cancel"))
        cancel.clicked.connect(self.repair_preview.hide)
        self._action_row(preview, (apply, cancel))
        self.repair_preview.hide()
        layout.addWidget(self.repair_preview)
        self.doctor_proton_button = self._button(player_text('launcher.ui', 'select_proton'), ActionId.SELECT_PROTON)
        self.doctor_proton_button.hide()
        self.uninstall_button = self._button(player_text('launcher.ui', 'uninstall_mod'), ActionId.UNINSTALL, 'danger')
        self.uninstall_button.setEnabled(False)
        self.uninstall_button.setToolTip(readable_tooltip(player_text("launcher.play", "connect_guidance")))

    def _symptoms(self, layout):
        section = QWidget()
        layout.addWidget(section)
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        for key, button_text, action in (
            ('connection', player_text('launcher.help', 'go_play'), ActionId.SHOW_PLAY),
            ('game', 'Choose game folder', ActionId.CHOOSE_GAME_FOLDER),
            ('item', player_text('common', 'repair_inventory'), ActionId.REPAIR_INVENTORY),
            ('mod', player_text('launcher.setup', 'install_again'), ActionId.REINSTALL),
            ('game_connection', player_text('common', 'check_setup'), ActionId.DIAGNOSE),
            ('other', player_text('launcher.ui', 'save_support_report'), ActionId.SAVE_REPORT),
        ):
            self._symptom(layout, key, button_text, action)

    def _symptom(self, layout, key, button_text, action):
        title = player_text("launcher.help", key)
        toggle = QPushButton("▶  " + title)
        toggle.setAccessibleName(title)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setObjectName("symptom")
        toggle.setCheckable(True)
        layout.addWidget(toggle, alignment=Qt.AlignmentFlag.AlignLeft)
        expanded = QWidget()
        copy = QVBoxLayout(expanded)
        copy.setContentsMargins(16, 0, 0, 0)
        copy.setSpacing(12)
        description = player_text("launcher.help", key + "_help")
        if key == "game_connection" and sys.platform.startswith("linux"):
            description += " " + player_text("launcher.help", "game_connection_linux")
        copy.addWidget(self._label(description))
        if action is ActionId.REPAIR_INVENTORY:
            button = self.inventory_button
            copy.addWidget(self.inventory_status)
            self.repair_feedback = ActionFeedback()
            self._action_row(copy, (button, self.repair_feedback))
        else:
            button = self._button(button_text, action)
            copy.addWidget(button, alignment=Qt.AlignmentFlag.AlignLeft)
        self.symptom_buttons[action] = button
        expanded.hide()
        toggle.toggled.connect(expanded.setVisible)
        toggle.toggled.connect(lambda checked: toggle.setText(("▼  " if checked else "▶  ") + title))
        layout.addWidget(expanded)
        self.symptom_toggles.append(toggle)

    def _toggle_advanced(self, checked):
        self.advanced.setVisible(checked)
        self.advanced_toggle.setText(player_text('launcher.help', 'advanced_open') if checked else player_text("launcher.help", "advanced"))

    def _advanced(self, advanced):
        advanced_layout = QVBoxLayout(advanced)
        advanced_layout.setContentsMargins(0, 0, 0, 0)
        advanced_layout.setSpacing(0)
        self._heading(advanced_layout, "launcher.help", "connection_section")
        self.core_auto_update = ToggleSwitch(player_text("launcher.help", "automatic_updates"))
        self.core_auto_update.setChecked(bool(self.controller.config.get("core_auto_update", True)))
        self.core_auto_update.toggled.connect(
            lambda checked: self.controller.save_config({"core_auto_update": checked})
        )
        advanced_layout.addWidget(self.core_auto_update)
        advanced_layout.addSpacing(4)
        description = self._label(player_text("launcher.help", "downloaded_during_setup"), "muted")
        description.setContentsMargins(44, 0, 0, 0)
        advanced_layout.addWidget(description)
        advanced_layout.addSpacing(12)
        connection_actions = QVBoxLayout()
        connection_actions.setSpacing(12)
        self._action_row(connection_actions, (
            self._button(player_text('common', 'repair_game_connection'), ActionId.REPAIR_CORE),
            self._button(player_text('launcher.help', 'restore_version'), ActionId.ROLLBACK_CORE, 'danger'),
        ))
        self._action_row(connection_actions, (
            self._button(player_text('launcher.ui', 'local_build'), ActionId.LOCAL_BUILD),
            self._button(player_text('launcher.help', 'automatic_downloads'), ActionId.AUTOMATIC_CORE),
        ))
        connection_actions.addWidget(self.doctor_proton_button, alignment=Qt.AlignmentFlag.AlignLeft)
        advanced_layout.addLayout(connection_actions)
        self.core_status = self._label(
            player_text("launcher.ui", "using_local_game_connection_files")
            if self.controller.config.get("core_runtime_manifest")
            else "",
            "muted",
        )
        self.core_status.setVisible(bool(self.core_status.text()))
        advanced_layout.addWidget(self.core_status)
        self._heading(advanced_layout, "launcher.help", "saves_section")
        self.ap_save_button.setText(player_text("launcher.help", "saves_backups"))
        self._action_row(advanced_layout, (
            self.ap_save_button,
            self._button(player_text('launcher.help', 'repair_saves'), ActionId.REPAIR_SESSION),
        ))
        self._heading(advanced_layout, "launcher.help", "remove_section")
        advanced_layout.addWidget(self.uninstall_button, alignment=Qt.AlignmentFlag.AlignLeft)
        advanced_layout.addSpacing(24)
        details = self._card("plain")
        details_layout = QVBoxLayout(details)
        details_layout.setSpacing(8)
        details_layout.setContentsMargins(0, 0, 0, 0)
        heading = QHBoxLayout()
        title = self._label(player_text("launcher.ui", "technical_details"), "section")
        title.setWordWrap(False)
        heading.addWidget(title, 1)
        copy = QPushButton(player_text("launcher.ui", "copy"))
        copy.setObjectName("link")
        copy.setProperty("compact", True)
        self.copy_feedback = ActionFeedback()
        heading.addWidget(self.copy_feedback)
        copy.clicked.connect(self._copy_details)
        copy.setEnabled(False)
        heading.addWidget(copy)
        details_layout.addLayout(heading)
        details_layout.addWidget(
            self._label(
                player_text("launcher.ui", "support_privacy_help"),
                "muted",
            )
        )
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.textChanged.connect(lambda: copy.setEnabled(not self.log.document().isEmpty()))
        self.log.setMinimumHeight(80)
        self.log.setObjectName("technicalDetails")
        self.log.setFont(QFont("Consolas", 9))
        self.log.setPlaceholderText(player_text("launcher.ui", "select_check_setup_to_collect_details"))
        details_layout.addWidget(self.log, 1)
        advanced_layout.addWidget(details, 1)

    def _copy_details(self):
        value = self.log.toPlainText()
        clipboard = QApplication.clipboard()
        clipboard.setText(value)
        key = "copied" if clipboard.text() == value else "copy_failed"
        self.copy_feedback.show_message(player_text("launcher.ui", key), duration=1800)

    @staticmethod
    def _heading(layout, category, key, gap=24):
        layout.addSpacing(gap)
        layout.addWidget(_label(player_text(category, key), "eyebrow"))
        layout.addSpacing(8)

    @staticmethod
    def _action_row(layout, buttons):
        row = QHBoxLayout()
        row.setSpacing(8)
        for button in buttons:
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
