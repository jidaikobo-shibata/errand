"""Shared conversation view; services and product behavior come from its host.

The host supplies product display settings, services, runtime, settings, command,
smoke and create_bookmark_menu. The owner supplies current, new_tab and get_width.
The view never imports a product or creates a Codex implementation itself.
"""
import json
import random
import sys
import time
from pathlib import Path

import gi
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango

from .history import ConversationHistory
from .markdown_widget import MarkdownView
from .elicitation_widget import ElicitationView
from ..core.controller import ConversationController
from ..core.timing import ResponseTiming
from ..core.prompt_limits import PROMPT_LIMIT_MESSAGE, fits_prompt
from .prompt_input import PromptInput, PromptTextView




def label(text):
    widget = Gtk.Label(label=text, xalign=0, wrap=True, selectable=True)
    widget.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
    return widget


def status_label(text=""):
    widget = label(text)
    widget.set_visible(bool(text))
    widget.connect("notify::label", lambda item, _: item.set_visible(bool(item.get_label())))
    return widget


def effort_title(value):
    names = {"none": "なし", "minimal": "最小", "low": "低", "medium": "中",
             "high": "高", "xhigh": "とても高", "max": "最大", "ultra": "最高"}
    return f"{value}（{names[value]}）" if value in names else value


class Conversation(Gtk.Box, ConversationHistory):
    def __init__(self, owner, app, codex, *, restored=None, services=None):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=10,
                         margin_start=16, margin_end=16, margin_bottom=16)
        self.owner = owner
        self.app = app
        self.page = None
        self.closed = False
        self.topic = "新しいお願い"
        self.messages = {}
        self._active_copy_group = None
        self._response_timing = None
        self._response_failed = False
        self.summary_text = None
        self.message_widgets = []
        self._navigation_index = None
        self._highlight_widget = None
        self._highlight_timeout = None
        self.requests = {}
        self.attachments = {}
        self._attachment_selection = None
        self.pending_submission = None
        self._draft_revision = 0
        self.prompt_history = []
        self._prompt_history_index = None
        self._recalling_prompt = False
        services = services or app.services
        self.session: ConversationController = services.conversation(
            self.event, dispatch=GLib.idle_add, codex=codex, command=app.command)
        self.login = services.login(
            self.login_event, dispatch=GLib.idle_add, codex=codex, command=app.command)
        name = getattr(self.session, 'assistant_name', None)
        self.assistant_name = name if isinstance(name, str) else 'Codex'
        notice = getattr(self.session, 'notice', None)
        self.backend_notice = notice if isinstance(notice, str) else ''
        self.history_init(restored)
        self.login_url = None
        self.model_entries = []
        self.effort_values = [None]
        self.models_loading = False
        self.updating_selectors = False
        body = self
        selection = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                            margin_start=12, margin_end=12, margin_top=12, margin_bottom=12)
        model_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self.model_choice = Gtk.DropDown.new_from_strings([])
        self.model_choice.set_sensitive(False)
        self.model_choice.set_enable_search(True)
        self.model_choice.update_property([Gtk.AccessibleProperty.LABEL], ["モデル"])
        self.model_choice.connect("notify::selected", self.model_changed)
        model_box.append(self.model_choice)
        selection.append(model_box)
        effort_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        self.effort_choice = Gtk.DropDown.new_from_strings([])
        self.effort_choice.set_sensitive(False)
        self.effort_choice.update_property([Gtk.AccessibleProperty.LABEL], ["推論の強さ"])
        self.effort_choice.connect("notify::selected", self.effort_changed)
        effort_box.append(self.effort_choice)
        selection.append(effort_box)
        effort_box.set_visible(getattr(self.session, 'supports_reasoning', True) is not False)
        self.model_status = status_label("現在のモデルと推論の強さを取得中…")
        selection.append(self.model_status)
        self.approval_choice = Gtk.DropDown.new_from_strings(["自分で承認", "自動レビュー"])
        reviewer = app.settings.get('approval-reviewer')
        self.session.set_approval_reviewer(reviewer)
        self.approval_choice.set_selected(1 if self.session.approvals_reviewer == 'auto_review' else 0)
        self._updating_approval = False
        self.approval_choice.update_property([Gtk.AccessibleProperty.LABEL], ["このタブの承認方法"])
        self.approval_choice.connect("notify::selected", self.approval_changed)
        self.approval_choice.set_tooltip_text("このタブの承認方法。選択は新しいタブと次回起動にも引き継ぎます。自動レビューはApprove for meに相当し、全許可ではありません。")
        if getattr(self.session, 'supports_auto_review', True) is False:
            self.approval_choice.set_sensitive(False)
            self.approval_choice.set_tooltip_text('このAIでは自分で承認します。自動レビューには対応していません。')
        self.approval_modes = getattr(self.session, 'approval_modes', ())
        if self.approval_modes:
            self._updating_approval = True
            self.approval_choice.set_model(Gtk.StringList.new([name for _, name in self.approval_modes]))
            self.approval_choice.set_selected(next(
                i for i, (mode, _) in enumerate(self.approval_modes) if mode == self.session.approval_mode))
            self._updating_approval = False
            self.approval_choice.set_sensitive(True)
            self.approval_choice.set_tooltip_text(
                ('選択は新しいタブと次回起動にも引き継ぎます。既存の別タブは変更しません。'
                 if getattr(self.session, 'save_approval_mode', None) else 'このタブだけに適用します。') +
                '編集の自動承認は編集ツールを許可し、その他は確認します。'
                'YOLOはコマンド実行なども自動承認します。AIによる安全審査ではありません。')
        self.model_popover = Gtk.Popover(autohide=True)
        self.model_pointer = Gtk.GestureClick(button=0)
        self.model_pointer.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.model_pointer.connect("pressed", self.model_pointer_pressed)
        self.model_popover.add_controller(self.model_pointer)
        self.model_popover.set_child(selection)
        self.model_button = Gtk.MenuButton(label="モデル取得中…", tooltip_text="モデルと推論の強さを変更")
        self.model_button.set_popover(self.model_popover)
        self.scroll = Gtk.ScrolledWindow(vexpand=True, min_content_height=220,
                                        hscrollbar_policy=Gtk.PolicyType.NEVER)
        self._scroll_idle = None
        self._follow_bottom = True
        self._scroll_setting = False
        self._scroll_layout = False
        # GTK can restore the old value after emitting changed during layout.
        # Defer moving to the bottom until that allocation has finished.
        self.scroll.get_vadjustment().connect("changed", self.scroll_layout_changed)
        self.scroll.get_vadjustment().connect("value-changed", self.scroll_position_changed)
        self.scroll_controller = Gtk.EventControllerScroll.new(Gtk.EventControllerScrollFlags.VERTICAL)
        self.scroll_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.scroll_controller.connect("scroll", self.user_scroll)
        self.scroll.add_controller(self.scroll_controller)
        self.history = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        self.history_viewport = Gtk.Viewport(scroll_to_focus=True)
        self.history_viewport.set_child(self.history)
        self.scroll.set_child(self.history_viewport)
        self.history_pointer = Gtk.GestureClick(button=0)
        self.history_pointer.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.history_pointer.connect("pressed", self.history_pointer_pressed)
        self.history.add_controller(self.history_pointer)
        self.history_keys = Gtk.EventControllerKey()
        self.history_keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.history_keys.connect("key-pressed", self.history_key_pressed)
        self.add_controller(self.history_keys)
        history_focus = Gtk.EventControllerFocus()
        history_focus.connect("enter", self.history_focus_entered)
        self.history.add_controller(history_focus)
        body.append(self.scroll)
        self.backend_label = status_label(self.backend_notice)
        self.backend_label.set_visible(bool(self.backend_notice))
        body.append(self.backend_label)
        self.request_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        body.append(self.request_box)
        self.status = status_label(getattr(self.session, 'startup_message', None) or (
            'お願いを入力してください。' if self.backend_notice else random.choice(self.app.product.startup_tips)))
        self.status.add_css_class("errand-status")
        self.status.update_property([Gtk.AccessibleProperty.LABEL], ["実行状況"])
        self.status_scroll = Gtk.ScrolledWindow(
            max_content_height=160, propagate_natural_height=True,
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            vscrollbar_policy=Gtk.PolicyType.NEVER)
        self.status_scroll.set_child(self.status)
        self.status_scroll.set_visible(self.status.get_visible())
        self.status.connect("notify::visible", lambda item, _: self.status_scroll.set_visible(item.get_visible()))
        self.status.connect("notify::label", lambda *_: self.update_status_size())
        status_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        body.append(status_area)
        navigation = Gtk.Box(spacing=4, halign=Gtk.Align.CENTER)
        navigation.add_css_class("errand-navigation")
        self.navigation_buttons = {}
        for action, title, shortcut in (("first", "最初の発言へ", "Ctrl+Alt+Shift+↑"),
                                       ("previous", "前の発言へ", "Ctrl+Alt+↑"),
                                       ("next", "次の発言へ", "Ctrl+Alt+↓"),
                                       ("latest", "最新へ移動して自動追従", "Ctrl+Alt+Shift+↓")):
            button = Gtk.Button(tooltip_text=f"{title}（{shortcut}）", sensitive=False)
            button.add_css_class("flat")
            button.update_property([Gtk.AccessibleProperty.LABEL], [title])
            icon = Gtk.DrawingArea(width_request=16, height_request=16)
            def draw_arrow(widget, context, width, height, direction=action):
                color = widget.get_color()
                context.set_source_rgba(color.red, color.green, color.blue, color.alpha)
                context.set_line_width(1.5)
                upward = direction in {"first", "previous"}
                # Two concentric chevrons, like a rotated 《 / 》, share one footprint.
                offsets = (0, 4) if direction in {"first", "latest"} else (2,)
                for offset in offsets:
                    edge = 11 - offset if upward else 5 + offset
                    tip = edge - 5 if upward else edge + 5
                    context.move_to(3, edge)
                    context.line_to(width / 2, tip)
                    context.line_to(width - 3, edge)
                context.stroke()
            icon.set_draw_func(draw_arrow)
            button.set_child(icon)
            button.connect("clicked", lambda _, direction=action: self.navigate_messages(direction))
            navigation.append(button)
            self.navigation_buttons[action] = button
        status_area.append(navigation)
        self.status_row = Gtk.Box(spacing=8)
        self.status_scroll.set_hexpand(True)
        self.status_row.append(self.status_scroll)
        self.summary_copy_button = Gtk.Button(label='要約をコピー', visible=False, sensitive=False,
                                              valign=Gtk.Align.CENTER)
        self.summary_copy_button.connect('clicked', self.copy_summary)
        self.status_row.append(self.summary_copy_button)
        status_area.append(self.status_row)
        self.setup_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, visible=False)
        self.setup_description = label(app.product.setup_description)
        self.setup_box.append(self.setup_description)
        self.setup_progress = Gtk.ProgressBar(show_text=True, visible=False)
        self.setup_progress.update_property([Gtk.AccessibleProperty.LABEL], ["動作環境の準備"])
        self.setup_box.append(self.setup_progress)
        setup_buttons = Gtk.Box(spacing=8)
        self.setup_button = Gtk.Button(label="動作環境を準備する")
        self.setup_button.add_css_class("suggested-action")
        self.setup_button.connect("clicked", lambda _: app.runtime.start())
        setup_buttons.append(self.setup_button)
        self.setup_cancel_button = Gtk.Button(label="準備を中止", visible=False)
        self.setup_cancel_button.connect("clicked", lambda _: self.cancel_setup())
        setup_buttons.append(self.setup_cancel_button)
        self.setup_box.append(setup_buttons)
        body.append(self.setup_box)
        self.login_box = Gtk.Box(spacing=8, visible=False)
        self.login_button = Gtk.Button(label="ChatGPTにログイン")
        self.login_button.connect("clicked", lambda _: self.login.start())
        self.login_box.append(self.login_button)
        self.login_browser_button = Gtk.Button(label="ブラウザを開く", visible=False)
        self.login_browser_button.connect("clicked", lambda _: self.open_login_browser())
        self.login_box.append(self.login_browser_button)
        self.login_cancel_button = Gtk.Button(label="ログインを中止", visible=False)
        self.login_cancel_button.connect("clicked", lambda _: self.login.cancel())
        self.login_box.append(self.login_cancel_button)
        body.append(self.login_box)
        input_scroll = Gtk.ScrolledWindow(min_content_height=100, max_content_height=140)
        input_scroll.add_css_class("errand-input")
        self.input_css = Gtk.CssProvider()
        self.input_css.load_from_data(b"""
            .errand-navigation button {
                min-height: 20px;
                min-width: 24px;
                padding: 2px 4px;
            }
            .errand-table-cell {
                padding: 8px;
                border-bottom: 1px solid alpha(@window_fg_color, 0.15);
                border-right: 1px solid alpha(@window_fg_color, 0.10);
            }
            .errand-table-header {
                background-color: alpha(@window_fg_color, 0.06);
                font-weight: bold;
            }
            .errand-message {
                padding: 8px 0;
            }
            .errand-message-user {
                background-color: @window_fg_color;
                color: @window_bg_color;
                border-radius: 20px;
                padding: 10px 16px;
            }
            .errand-message-codex {
                background-color: transparent;
            }
            .errand-approval {
                background-color: alpha(@window_fg_color, 0.07);
                border: 1px solid alpha(@window_fg_color, 0.20);
                border-radius: 12px;
                padding: 12px;
            }
            .errand-status {
                color: alpha(@window_fg_color, 0.75);
                background-color: alpha(@window_fg_color, 0.05);
                border-left: 3px solid alpha(@window_fg_color, 0.25);
                border-radius: 4px;
                padding: 3px 10px;
                font-size: 0.9em;
            }
            .errand-input {
                background-color: @view_bg_color;
                border: 1px solid alpha(@window_fg_color, 0.30);
                border-radius: 16px;
                padding: 10px;
            }
            .errand-input textview,
            .errand-input textview text {
                background-color: transparent;
            }
            .errand-input.editing {
                border-color: alpha(@window_fg_color, 0.65);
                box-shadow: 0 0 0 1px alpha(@window_fg_color, 0.15);
            }
        """)
        Gtk.StyleContext.add_provider_for_display(
            self.get_display(), self.input_css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.input = PromptTextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False)
        self.prompt_input = PromptInput(self.input, self.report_prompt_limit, self.status.set_text)
        self.input.get_buffer().connect("changed", self.prompt_buffer_changed)
        self.input.get_buffer().connect("mark-set", self.prompt_cursor_moved)
        self.prompt_pointer = Gtk.GestureClick(button=0)
        self.prompt_pointer.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.prompt_pointer.connect("pressed", self.prompt_edited)
        self.input.add_controller(self.prompt_pointer)
        self.prompt_keys = Gtk.EventControllerKey()
        self.prompt_keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.prompt_keys.connect("key-pressed", self.prompt_key_pressed)
        self.input.add_controller(self.prompt_keys)
        self.input.update_property([Gtk.AccessibleProperty.LABEL, Gtk.AccessibleProperty.DESCRIPTION],
                                   ["お願い", self.app.product.startup_tips[0]])
        input_focus = Gtk.EventControllerFocus()
        input_focus.connect("enter", lambda _: input_scroll.add_css_class("editing"))
        input_focus.connect("leave", lambda _: input_scroll.remove_css_class("editing"))
        self.input.add_controller(input_focus)
        input_scroll.set_child(self.input)
        self.attachment_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.attachment_scroll = Gtk.ScrolledWindow(max_content_height=100,
                                                    propagate_natural_height=True,
                                                    hscrollbar_policy=Gtk.PolicyType.NEVER,
                                                    visible=False)
        self.attachment_scroll.set_child(self.attachment_box)
        body.append(self.attachment_scroll)
        body.append(input_scroll)
        self.file_drop = Gtk.DropTarget.new(Gdk.FileList, Gdk.DragAction.COPY)
        self.file_drop.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        self.file_drop.connect("drop", self.drop_files)
        self.add_controller(self.file_drop)
        row = Gtk.Box(spacing=8)
        self.attach_button = Gtk.Button(label="ファイルを添付…",
                                        visible=getattr(self.session, 'supports_files', True) is not False)
        self.attach_button.connect("clicked", self.choose_attachments)
        row.append(self.attach_button)
        self.send_button = Gtk.Button(label="送信", sensitive=False, focus_on_click=False)
        self.send_button.add_css_class("suggested-action")
        self.send_button.connect("clicked", self.send)
        self.bookmark_button = app.create_bookmark_menu(self)
        row.append(self.bookmark_button)
        self.stop = Gtk.Button(label="中断", sensitive=False, visible=False)
        self.stop.connect("clicked", lambda _: self.session.interrupt())
        row.append(self.stop)
        self.conversation_menu = Gtk.MenuButton(label="会話について")
        self.conversation_popover = Gtk.Popover()
        menu = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.copy_button = Gtk.Button(label="会話全文をコピー")
        self.copy_button.connect("clicked", self.copy)
        menu.append(self.copy_button)
        self.summary_button = Gtk.Button(label="引き継ぎ用の要約を作成", sensitive=False)
        self.summary_button.connect("clicked", self.create_summary)
        menu.append(self.summary_button)
        self.history_controls(menu)
        self.conversation_popover.set_child(menu)
        self.conversation_menu.set_popover(self.conversation_popover)
        row.append(self.conversation_menu)
        row.append(Gtk.Box(hexpand=True))
        row.append(self.model_button)
        row.append(self.approval_choice)
        self.approval_choice.set_visible(getattr(self.session, 'supports_approvals', True) is not False)
        row.append(self.send_button)
        body.append(row)
        app.runtime.subscribe(self.setup_event)
        self.history_ready(restored)
        if not app.smoke and not self.archived:
            self.session.load_models()

    def model_pointer_pressed(self, controller, count, x, y):
        # Use popover-local bounds here; window picking uses different
        # coordinates and can mistake a dropdown click for an outside click.
        width, height = self.model_popover.get_width(), self.model_popover.get_height()
        if not self.model_popover.get_visible() or width <= 0 or height <= 0:
            return
        if not (0 <= x < width and 0 <= y < height):
            self.model_popover.popdown()
            GLib.idle_add(self.focus_input)

    def close(self):
        if self.closed:
            return
        self.history_close()
        self.closed = True
        if self._attachment_selection is not None:
            self._attachment_selection.cancel()
        self.prompt_input.cancel()
        self.clear_navigation_highlight()
        self.app.runtime.unsubscribe(self.setup_event)
        self.bookmark_button.menu.popdown()
        self.login.close()
        if self._scroll_idle is not None:
            GLib.source_remove(self._scroll_idle)
            self._scroll_idle = None
        self.model_popover.popdown()
        self.conversation_popover.popdown()
        Gtk.StyleContext.remove_provider_for_display(self.get_display(), self.input_css)
        self.session.close(wait=False)

    def cancel_setup(self):
        self.status.set_text("動作環境の準備を中止しています…")
        self.setup_cancel_button.set_sensitive(False)
        self.app.runtime.cancel()

    def setup_event(self, kind, data):
        if self.closed or not self.setup_box.get_visible():
            return
        if kind == "state":
            self.setup_button.set_sensitive(not data["active"])
            self.setup_cancel_button.set_visible(data["active"])
            if data["active"]:
                self.setup_cancel_button.set_sensitive(True)
                self.setup_progress.set_visible(True)
                self.status.set_text("動作環境を確認しています…")
        elif kind == "progress":
            fraction = data["fraction"]
            self.setup_progress.set_visible(True)
            self.setup_progress.set_fraction(fraction or 0)
            if fraction is None:
                self.setup_progress.pulse()
            self.setup_progress.set_text(data["message"] + (f"（{fraction:.0%}）" if fraction is not None else ""))
            self.status.set_text(self.setup_progress.get_text())
        elif kind == "ready":
            self.session.codex = self.login.codex = data["path"]
            self.setup_box.set_visible(False)
            self.status.set_text("動作環境の準備が完了しました。ログイン状態を確認しています…")
            self.session.load_models()
        elif kind == "error":
            self.setup_progress.set_visible(False)
            self.status.set_text(data["message"])
        elif kind == "cancelled":
            self.setup_progress.set_visible(False)
            self.status.set_text("動作環境の準備を中止しました。ボタンからもう一度準備できます。")

    def open_login_browser(self):
        if self.login_url:
            try:
                Gio.AppInfo.launch_default_for_uri(self.login_url, None)
            except Exception:
                self.status.set_text("ブラウザを開けませんでした。「ブラウザを開く」で再試行してください。")

    def login_event(self, kind, data):
        if self.closed:
            return
        if kind == "state":
            self.login_button.set_sensitive(not data["active"])
            self.login_cancel_button.set_visible(data["active"])
            if data["active"]:
                self.status.set_text("ログイン画面を準備しています…")
            else:
                self.login_url = None
                self.login_browser_button.set_visible(False)
                if data.get("cancelled"):
                    self.status.set_text("ログインを中止しました。必要なときにもう一度ログインできます。")
        elif kind == "browser":
            self.login_url = data["url"]
            self.login_browser_button.set_visible(True)
            self.status.set_text("ブラウザでログインを完了してください。終わったらこの画面へ戻ってください。")
            self.open_login_browser()
        elif kind == "success":
            self.login_box.set_visible(False)
            self.status.set_text("ログインできました。モデル一覧を取得しています…")
            self.session.load_models()
        elif kind == "error":
            self.status.set_text(data["message"])

    def focus_input(self):
        if self.owner.current is self:
            self.input.grab_focus()

    def prompt_buffer_changed(self, *_):
        self._draft_revision += 1
        self.history_schedule()
        self.prompt_edited()

    def prompt_edited(self, *_):
        if not self._recalling_prompt:
            self._prompt_history_index = None

    def prompt_cursor_moved(self, buffer, location, mark):
        if mark in (buffer.get_insert(), buffer.get_selection_bound()):
            self.prompt_edited()

    def prompt_key_pressed(self, controller, keyval, keycode, state):
        # End recall even if a navigation/editing key cannot move at a boundary.
        if keyval in (Gdk.KEY_Left, Gdk.KEY_Right, Gdk.KEY_Home, Gdk.KEY_End,
                      Gdk.KEY_Page_Up, Gdk.KEY_Page_Down, Gdk.KEY_BackSpace,
                      Gdk.KEY_Delete, Gdk.KEY_KP_Left, Gdk.KEY_KP_Right,
                      Gdk.KEY_KP_Home, Gdk.KEY_KP_End, Gdk.KEY_KP_Page_Up,
                      Gdk.KEY_KP_Page_Down, Gdk.KEY_KP_Delete):
            self.prompt_edited()
        return False

    def prompt_fits(self, text):
        if fits_prompt(text):
            return True
        self.report_prompt_limit()
        return False

    def report_prompt_limit(self):
        if getattr(self.session, 'supports_files', True) is False:
            advice = '長い文章は分割して送信してください。'
        else:
            advice = ('長いテキストは改行で分けるか、ファイルとして保存してください。'
                      '「ファイルを添付…」から選ぶか、入力欄へドロップできます。')
        self.status.set_text(PROMPT_LIMIT_MESSAGE + advice)

    def recall_prompt(self, direction):
        if self.prompt_input.preediting or self.prompt_input.pending is not None:
            return False
        buffer = self.input.get_buffer()
        if not self.prompt_history or (self._prompt_history_index is None and buffer.get_char_count()):
            return False
        if self._prompt_history_index is None:
            if direction > 0:
                return False
            index = len(self.prompt_history)
        else:
            index = self._prompt_history_index
        index = max(0, min(len(self.prompt_history), index + direction))
        self._recalling_prompt = True
        try:
            buffer.set_text(self.prompt_history[index] if index < len(self.prompt_history) else "")
            buffer.place_cursor(buffer.get_end_iter())
            self.input.scroll_mark_onscreen(buffer.get_insert())
        finally:
            self._recalling_prompt = False
        self._prompt_history_index = index if index < len(self.prompt_history) else None
        return True

    def choose_attachments(self, _):
        if self.closed or self.archived or self._attachment_selection is not None:
            return
        dialog = Gtk.FileDialog(title="添付するファイルを選択", accept_label="添付")
        self._attachment_selection = Gio.Cancellable()
        dialog.open_multiple(self.get_root(), self._attachment_selection, self.attachments_chosen)

    def attachments_chosen(self, dialog, result):
        self._attachment_selection = None
        try:
            files = dialog.open_multiple_finish(result)
        except GLib.Error as error:
            if not self.closed and not (
                error.matches(Gtk.DialogError.quark(), Gtk.DialogError.DISMISSED)
                or error.matches(Gtk.DialogError.quark(), Gtk.DialogError.CANCELLED)
            ):
                self.status.set_text(f"ファイル選択を完了できませんでした。{error.message}")
            return
        self.attach_files(files)

    def drop_files(self, target, file_list, x, y):
        return self.attach_files(file_list.get_files())

    def attach_files(self, files):
        if self.closed or self.archived:
            return False
        if getattr(self.session, 'supports_files', True) is False:
            self.status.set_text('このAI接続ではファイルを扱えません。本文を入力するか、Codexのタブを使ってください。')
            return False
        try:
            paths = []
            for file in files:
                path = file.get_path()
                if path is None and sys.platform == "darwin":
                    uri = file.get_uri()
                    # GTK 4.22's macOS backend escapes the scheme's colon.
                    # Correct that prefix only; let Gio decode the path once.
                    if uri.startswith("file%3A///"):
                        path = Gio.File.new_for_uri("file:" + uri[len("file%3A"):]).get_path()
                if path is None or not Path(path).is_file():
                    raise ValueError("ローカルのファイルを指定してください。")
                paths.append(str(Path(path).absolute()))
            if not paths:
                return False
            for path in paths:
                if path in self.attachments:
                    continue
                row = Gtk.Box(spacing=8)
                name = Gtk.Label(label=Path(path).name, xalign=0, hexpand=True,
                                 ellipsize=Pango.EllipsizeMode.MIDDLE)
                name.set_max_width_chars(48)
                name.set_tooltip_text(path)
                name.update_property([Gtk.AccessibleProperty.LABEL], ["対象ファイル: " + path])
                row.append(name)
                remove = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="対象から外す")
                remove.update_property([Gtk.AccessibleProperty.LABEL], [Path(path).name + "を対象から外す"])
                remove.connect("clicked", lambda _, value=path: self.remove_attachment(value))
                row.append(remove)
                self.attachments[path] = row
                self.attachment_box.append(row)
            self.attachment_scroll.set_visible(bool(self.attachments))
            self.history_schedule()
            self.focus_input()
            return True
        except Exception as error:
            self.status.set_text(str(error))
            return False

    def remove_attachment(self, path):
        row = self.attachments.pop(path, None)
        if row:
            self.attachment_box.remove(row)
        self.attachment_scroll.set_visible(bool(self.attachments))
        self.history_schedule()

    def clear_attachments(self):
        for path in list(self.attachments):
            self.remove_attachment(path)

    def send(self, _):
        if self.archived:
            return
        if not self.prompt_input.ready_for("送信"):
            return
        buffer = self.input.get_buffer()
        text = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        try:
            if self.session.busy:
                raise RuntimeError("現在のお願いが終わるまでお待ちください。")
            if not text.strip():
                raise ValueError("ファイルについてのお願いを入力してください。" if self.attachments else "お願いを入力してください。")
            entry = self.selected_model()
            if entry is None:
                raise RuntimeError("モデルを取得して選択してから送信してください。")
            draft, revision = text, self._draft_revision
            attachments = dict(self.attachments)
            if attachments and getattr(self.session, 'supports_files', True) is False:
                raise ValueError('このAI接続ではファイルを扱えません。')
            for path in attachments:
                if not Path(path).is_file():
                    raise ValueError(f'添付ファイル「{Path(path).name}」が見つかりません。添付を外すか、追加し直してください。')
            extra = {}
            if attachments and getattr(self.session, 'supports_file_references', False) is True:
                extra['files'] = list(attachments)
            elif attachments:
                text += "\n\n対象ファイル（ローカルの絶対パス、JSON配列）:\n" + json.dumps(list(attachments), ensure_ascii=False)
            text = self.history_wrap_submission(text)
            self.history_schedule(immediate=True)
            self.session.send(text,
                              model=entry["model"] if entry else None, effort=self.selected_effort(), **extra)
            self.pending_submission = (draft, attachments, text.strip(), revision)
            self.model_popover.popdown()
            self.clear_navigation_highlight()
            self._navigation_index = None
            self._follow_bottom = True
            self.queue_scroll_bottom()
        except Exception as error:
            self.status.set_text(str(error))

    def reset(self, _):
        try:
            self.session.reset()
        except Exception as error:
            self.status.set_text(str(error))

    def selected_model(self):
        index = self.model_choice.get_selected()
        return self.model_entries[index] if index < len(self.model_entries) else None

    def selected_effort(self):
        index = self.effort_choice.get_selected()
        return self.effort_values[index] if index < len(self.effort_values) else None

    def update_model_controls(self):
        self.summary_button.set_sensitive(not self.session.busy and self.selected_model() is not None
                                          and bool(self.conversation_text()))
        locked = self.session.busy
        self.approval_choice.set_sensitive(not locked and (bool(self.approval_modes) or getattr(self.session, 'supports_auto_review', True) is not False))
        self.model_button.set_sensitive(not locked)
        if locked:
            self.model_popover.popdown()
        self.model_choice.set_sensitive(not locked and not self.models_loading and bool(self.model_entries))
        self.effort_choice.set_sensitive(not locked and not self.models_loading and
                                         self.selected_model() is not None and any(self.effort_values))
        self.send_button.set_sensitive(not self.session.busy and self.selected_model() is not None)
        self.update_model_label()

    def update_model_label(self):
        entry = self.selected_model()
        if entry is None:
            self.model_button.set_label("モデル取得中…" if self.models_loading else "モデルを選択")
            return
        name = entry["model"]
        if name.startswith("gpt-"):
            name = "GPT-" + name[4:].title()
        effort = self.selected_effort()
        self.model_button.set_label(name + (" · " + effort if effort else ""))
        self.model_button.update_property([Gtk.AccessibleProperty.LABEL],
                                         ["モデルと推論の強さを変更: " + self.model_button.get_label()])

    def set_efforts(self, entry, preferred=None):
        options = entry.get("supportedReasoningEfforts", []) if entry else []
        self.effort_values = [option["reasoningEffort"] for option in options] or [None]
        names = [effort_title(value) for value in self.effort_values if value is not None]
        if not names:
            names = ["設定なし"] if entry else []
        self.effort_choice.set_model(Gtk.StringList.new(names))
        default = preferred if preferred in self.effort_values else entry.get("defaultReasoningEffort") if entry else None
        index = self.effort_values.index(default) if default in self.effort_values else 0
        self.effort_choice.set_selected(index)
        self.effort_changed(None, None)

    def model_changed(self, *_):
        if self.updating_selectors:
            return
        entry = self.selected_model()
        self.model_choice.set_tooltip_text(entry.get("description", "") if entry else "モデルを取得してください。")
        self.set_efforts(entry)
        self.update_model_controls()

    def effort_changed(self, *_):
        entry = self.selected_model()
        effort = self.selected_effort()
        options = entry.get("supportedReasoningEfforts", []) if entry else []
        description = next((option.get("description", "") for option in options
                            if option["reasoningEffort"] == effort), "")
        self.effort_choice.set_tooltip_text(description or "モデルを選ぶと、対応する強さを選べます。")
        self.update_model_label()

    def approval_changed(self, *_):
        modes = getattr(self, 'approval_modes', ())
        if modes:
            if self._updating_approval:
                return
            previous = self.session.approval_mode
            try:
                self.session.set_approval_mode(modes[self.approval_choice.get_selected()][0])
            except Exception as error:
                self._updating_approval = True
                self.approval_choice.set_selected(next(i for i, (mode, _) in enumerate(modes) if mode == previous))
                self._updating_approval = False
                self.status.set_text(str(error))
            return
        if self._updating_approval or getattr(self.session, 'supports_auto_review', True) is False:
            return
        previous = self.session.approvals_reviewer
        try:
            self.session.set_approval_reviewer("auto_review" if self.approval_choice.get_selected() == 1 else "user")
            self.app.settings.set_approval_reviewer(self.session.approvals_reviewer)
            self.update_model_label()
        except Exception as error:
            self.session.approvals_reviewer = previous
            self._updating_approval = True
            self.approval_choice.set_selected(1 if previous == 'auto_review' else 0)
            self._updating_approval = False
            self.status.set_text(str(error))

    def approval_details(self, box, params):
        reason = params.get("reason")
        if reason:
            box.append(label(str(reason)))
        else:
            box.append(label(str(params.get("command") or params.get("grantRoot") or "操作の理由は提供されていません。")))
        expander = Gtk.Expander(label="詳細", expanded=False)
        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        for key, title in (("command", "実行コマンド"), ("cwd", "作業場所"),
                           ("grantRoot", "書き込み許可の対象"), ("permissions", "要求された権限"),
                           ("networkApprovalContext", "接続先"), ("item", "操作内容")):
            value = params.get(key)
            if value:
                details.append(label(title))
                details.append(label(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)))
        detail_scroll = Gtk.ScrolledWindow(max_content_height=180, propagate_natural_height=True)
        detail_scroll.set_child(details)
        expander.set_child(detail_scroll)
        box.append(expander)

    def add_message(self, heading, text, markdown=False, complete=True, *, preserve_summary=False):
        if not preserve_summary:
            self.invalidate_summary()
        if heading == 'あなた':
            self._active_copy_group = None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        box.add_css_class("errand-message")
        if heading == "あなた":
            box.add_css_class("errand-message-user")
            box.set_halign(Gtk.Align.END)
            box.set_margin_start(48)
        elif heading == self.assistant_name:
            box.add_css_class("errand-message-codex")
        title = label(heading)
        title.add_css_class("caption")
        if heading in {"あなた", self.assistant_name}:
            title.set_visible(False)
            box.update_property([Gtk.AccessibleProperty.LABEL], [heading + "の発言"])
        box.append(title)
        content = MarkdownView(text) if markdown else label(text)
        if markdown:
            content.connect("rendered", lambda *_: self.queue_scroll_bottom())
        box.append(content)
        if heading == self.assistant_name:
            if self._active_copy_group is None:
                self._active_copy_group = []
            group = self._active_copy_group
            group.append(content)
            content.copy_group = group
            copy_button = Gtk.Button(tooltip_text='この回答をコピー', halign=Gtk.Align.START)
            copy_button.set_visible(complete and bool(text))
            content.message_copy_button = copy_button
            copy_button.add_css_class('flat')
            copy_button.update_property([Gtk.AccessibleProperty.LABEL], [heading + 'の回答をコピー'])
            icon = Gtk.DrawingArea(width_request=20, height_request=20)
            def draw_copy(widget, context, width, height):
                color = widget.get_color()
                context.set_source_rgba(color.red, color.green, color.blue, color.alpha)
                context.set_line_width(1.4)
                context.set_line_cap(1)
                context.set_line_join(1)
                # Rear sheet, with the covered edges omitted.
                context.move_to(7, 5)
                context.line_to(7, 4)
                context.curve_to(7, 2.9, 7.9, 2, 9, 2)
                context.line_to(16, 2)
                context.curve_to(17.1, 2, 18, 2.9, 18, 4)
                context.line_to(18, 11)
                context.curve_to(18, 12.1, 17.1, 13, 16, 13)
                context.line_to(15, 13)
                context.stroke()
                # Front sheet, with matching rounded corners.
                context.move_to(4, 7)
                context.line_to(11, 7)
                context.curve_to(12.1, 7, 13, 7.9, 13, 9)
                context.line_to(13, 16)
                context.curve_to(13, 17.1, 12.1, 18, 11, 18)
                context.line_to(4, 18)
                context.curve_to(2.9, 18, 2, 17.1, 2, 16)
                context.line_to(2, 9)
                context.curve_to(2, 7.9, 2.9, 7, 4, 7)
                context.close_path()
                context.stroke()
            icon.set_draw_func(draw_copy)
            copy_button.set_child(icon)
            def copy_message(_):
                value = '\n\n'.join(part.get_copy_text() if isinstance(part, MarkdownView) else part.get_text()
                                    for part in group if (part.get_source() if isinstance(part, MarkdownView) else part.get_text()))
                self.copy_message_to_clipboard(value)
                copy_button.set_tooltip_text('コピーしました')
                copy_button.update_property([Gtk.AccessibleProperty.LABEL], [heading + 'の回答をコピーしました'])
            copy_button.connect('clicked', copy_message)
            footer = Gtk.Box(spacing=6)
            footer.append(copy_button)
            content.response_timing = self._response_timing
            content.timing_label = Gtk.Label(visible=False, valign=Gtk.Align.CENTER)
            content.timing_label.add_css_class('caption')
            content.timing_label.add_css_class('dim-label')
            footer.append(content.timing_label)
            box.append(footer)
            self.update_copy_group(group, complete)
        if heading in {"あなた", self.assistant_name}:
            row = Gtk.Overlay()
            row.add_css_class("errand-message-row")
            row.set_child(box)
            self.history.append(row)
            self.message_widgets.append(row)
        else:
            self.history.append(box)
        self.history_message(content, heading, text, markdown)
        self.queue_scroll_bottom()
        self.update_navigation()
        return content

    def update_copy_group(self, group, complete):
        last = None
        for part in group:
            part.message_copy_button.set_visible(False)
            part.timing_label.set_visible(False)
            text = part.get_source() if isinstance(part, MarkdownView) else part.get_text()
            if text:
                last = part
        if complete and last is not None:
            last.message_copy_button.set_visible(True)
            if last.response_timing:
                text, details = last.response_timing.display()
                last.timing_label.set_text(text)
                last.timing_label.set_tooltip_text(details)
                last.timing_label.update_property([Gtk.AccessibleProperty.LABEL], [details])
                last.timing_label.set_visible(bool(text))
                if hasattr(last, 'history_message'):
                    last.history_message.update(timing=text, timing_detail=details)

    def copy_message_to_clipboard(self, text):
        self.get_clipboard().set(text)

    def message_positions(self):
        positions = []
        for widget in self.message_widgets:
            valid, bounds = widget.compute_bounds(self.history)
            positions.append(bounds.get_y() if valid else 0)
        return positions

    def update_status_size(self):
        width = self.status_scroll.get_width() or max(200, self.owner.get_width() - 32)
        _, natural, _, _ = self.status.measure(Gtk.Orientation.VERTICAL, width)
        policy = Gtk.PolicyType.AUTOMATIC if natural > 160 else Gtk.PolicyType.NEVER
        self.status_scroll.set_policy(Gtk.PolicyType.NEVER, policy)

    def navigation_index(self):
        if not self.message_widgets:
            return None
        if self._navigation_index is not None:
            return min(self._navigation_index, len(self.message_widgets) - 1)
        if self._follow_bottom:
            return len(self.message_widgets) - 1
        value = self.scroll.get_vadjustment().get_value()
        return max((index for index, y in enumerate(self.message_positions()) if y <= value + 2), default=0)

    def update_navigation(self):
        if not hasattr(self, "navigation_buttons"):
            return
        index = self.navigation_index()
        adjustment = self.scroll.get_vadjustment()
        at_bottom = adjustment.get_upper() - adjustment.get_page_size() - adjustment.get_value() <= 2
        enabled = {"first": index is not None and (index > 0 or adjustment.get_value() > 2),
                   "previous": index is not None and index > 0,
                   "next": index is not None and index < len(self.message_widgets) - 1,
                   "latest": index is not None and (not self._follow_bottom or not at_bottom)}
        for action, button in self.navigation_buttons.items():
            button.set_sensitive(enabled[action])

    def navigate_messages(self, action):
        index = self.navigation_index()
        if index is None:
            return
        if action == "latest":
            self.highlight_message(len(self.message_widgets) - 1)
            self._navigation_index = None
            self._follow_bottom = True
            self.queue_scroll_bottom()
            self.update_navigation()
            return
        target = 0 if action == "first" else max(0, min(len(self.message_widgets) - 1,
                                                       index + (-1 if action == "previous" else 1)))
        self._follow_bottom = False
        self._navigation_index = target
        self._scroll_setting = True
        try:
            adjustment = self.scroll.get_vadjustment()
            bottom = max(0, adjustment.get_upper() - adjustment.get_page_size())
            adjustment.set_value(min(bottom, self.message_positions()[target]))
        finally:
            self._scroll_setting = False
        self.highlight_message(target)
        self.update_navigation()

    def clear_navigation_highlight(self):
        if self._highlight_timeout is not None:
            GLib.source_remove(self._highlight_timeout)
            self._highlight_timeout = None
        if self._highlight_widget is not None:
            self._highlight_widget.set_opacity(1)
            self._highlight_widget.remove_css_class("errand-navigation-target")
            self._highlight_widget = None

    def highlight_message(self, index):
        self.clear_navigation_highlight()
        self._highlight_widget = self.message_widgets[index]
        self._highlight_widget.add_css_class("errand-navigation-target")
        self._highlight_widget.set_opacity(.5)
        started = GLib.get_monotonic_time()
        def restore():
            elapsed = GLib.get_monotonic_time() - started
            # Hold the cue long enough to see it after the scroll has rendered.
            progress = max(0, min(1, (elapsed - 200_000) / 600_000))
            if progress >= 1:
                self._highlight_timeout = None
                self.clear_navigation_highlight()
                return False
            eased = progress * progress * (3 - 2 * progress)
            self._highlight_widget.set_opacity(.5 + .5 * eased)
            return True
        self._highlight_timeout = GLib.timeout_add(16, restore)

    def history_pointer_pressed(self, controller, count, x, y):
        # Run before the label/link takes focus; never claim the gesture.
        self.history_viewport.set_scroll_to_focus(False)
        self._follow_bottom = False
        self._navigation_index = None
        self.update_navigation()

    def history_key_pressed(self, controller, keyval, keycode, state):
        root = self.get_root()
        focus = root.get_focus() if root else None
        in_history = focus is not None and focus.is_ancestor(self.history)
        if keyval in (Gdk.KEY_Tab, Gdk.KEY_ISO_Left_Tab) or (in_history and keyval in (
                Gdk.KEY_Up, Gdk.KEY_Down, Gdk.KEY_Left, Gdk.KEY_Right,
                Gdk.KEY_Home, Gdk.KEY_End, Gdk.KEY_Page_Up, Gdk.KEY_Page_Down)):
            self.history_viewport.set_scroll_to_focus(True)
            if in_history:
                self.history_focus_entered(None)
        return False

    def history_focus_entered(self, _controller):
        if self.history_viewport.get_scroll_to_focus():
            self._follow_bottom = False
            self._navigation_index = None
            self.update_navigation()

    def queue_scroll_bottom(self):
        if (self._follow_bottom or self._scroll_layout) and self._scroll_idle is None:
            self._scroll_idle = GLib.idle_add(self.scroll_bottom)

    def user_scroll(self, controller, dx, dy):
        if dy < 0:
            self._follow_bottom = False
        self._navigation_index = None
        if dy > 0:
            adjustment = self.scroll.get_vadjustment()
            if adjustment.get_upper() - adjustment.get_page_size() - adjustment.get_value() <= 2:
                self._follow_bottom = True
                self.queue_scroll_bottom()
        return False

    def scroll_layout_changed(self, adjustment):
        self.update_status_size()
        self._scroll_layout = True
        self.queue_scroll_bottom()

    def scroll_position_changed(self, adjustment):
        if not self._scroll_setting and not self._scroll_layout:
            self._navigation_index = None
            bottom = max(0, adjustment.get_upper() - adjustment.get_page_size())
            self._follow_bottom = bottom - adjustment.get_value() <= 2
        self.update_navigation()

    def scroll_bottom(self):
        self._scroll_idle = None
        adjustment = self.scroll.get_vadjustment()
        self._scroll_setting = True
        try:
            if self._follow_bottom:
                adjustment.set_value(max(0, adjustment.get_upper() - adjustment.get_page_size()))
        finally:
            self._scroll_setting = False
            self._scroll_layout = False
        self.update_navigation()
        return False

    def event(self, kind, data):
        if self.closed:
            return
        if kind == "submitted":
            if self._handoff_submission and data['text'] == self._handoff_submission[0]:
                self._handoff = None
                self._handoff_submission = None
            pending = self.pending_submission
            if pending and pending[2] == data["text"]:
                draft, attachments, _, revision = pending
                self._used_attachments = list(dict.fromkeys(self._used_attachments + list(attachments)))
                self.pending_submission = None
                self.prompt_history.append(draft)
                self._prompt_history_index = None
                if self._draft_revision == revision and not self.input.is_composing():
                    self.input.get_buffer().set_text("")
                for path, row in attachments.items():
                    if self.attachments.get(path) is row:
                        self.remove_attachment(path)
        elif kind == "models_state":
            self.models_loading = data["loading"]
            if self.models_loading:
                self.model_status.set_text("モデル一覧を取得中…")
            self.update_model_controls()
        elif kind == "models":
            self.login_box.set_visible(False)
            self.setup_box.set_visible(False)
            previous = self.selected_model()
            previous_model = previous["model"] if previous else None
            previous_effort = self.selected_effort()
            self.updating_selectors = True
            self.model_entries = data["models"]
            names = [entry["model"] for entry in data["models"]]
            self.model_choice.set_model(Gtk.StringList.new(names))
            index = next((i for i, entry in enumerate(self.model_entries)
                          if entry["model"] == (previous_model or self.record["model"] or data.get("default_model"))), 0)
            self.model_choice.set_selected(index)
            self.set_efforts(self.selected_model(), previous_effort if previous else
                             self.record["effort"] or data.get("default_effort"))
            self.updating_selectors = False
            self.model_status.set_text("" if data["models"]
                                       else "選択できるモデルがありません。新しいタブでお試しください。")
            self.update_model_controls()
        elif kind == "models_error":
            if data.get("setup_required"):
                self.setup_box.set_visible(True)
                self.login_box.set_visible(False)
                self.model_status.set_text("動作環境の準備が必要です。")
                self.status.set_text("下の「動作環境を準備する」を押してください。")
                self.setup_event("state", {"active": self.app.runtime.active})
                if self.app.runtime.active:
                    message, fraction = self.app.runtime.progress
                    self.setup_event("progress", {"message": message, "fraction": fraction})
            elif data.get("login_required"):
                self.login_box.set_visible(True)
                self.model_status.set_text(data["message"])
                self.status.set_text(data["message"])
            else:
                self.model_status.set_text("モデル一覧を取得できませんでした: " + data["message"] + " 新しいタブでお試しください。")
                self.status.set_text(self.model_status.get_text())
        elif kind == "thread":
            self.update_model_controls()
        elif kind == "user":
            if self._handoff_submission:
                wire, visible = self._handoff_submission
                if data['text'] == wire or data['text'].startswith(wire + '\n\n対象ファイル:\n'):
                    data = {**data, 'text': visible + data['text'][len(wire):]}
            self._response_timing = ResponseTiming(data.get('started_at', time.monotonic()))
            self._response_failed = False
            if self.topic == "新しいお願い":
                self.topic = " ".join(data["text"].split())[:24]
                if self.page:
                    self.page.set_title(self.topic)
                    self.page.set_tooltip(data["text"][:200])
            self.add_message("あなた", data["text"])
            self.update_model_controls()
        elif kind == "summary":
            self.summary_text = data['text']
            self.summary_copy_button.set_sensitive(bool(self.summary_text))
            self.summary_copy_button.set_visible(bool(self.summary_text))
            self.status.set_text('要約しました。')
        elif kind in {"delta", "assistant"}:
            if data['text'] and self._response_timing:
                self._response_timing.text_received(data.get('received_at', time.monotonic()))
            self.invalidate_summary()
            item_id = data["item_id"]
            content = self.messages.get(item_id)
            if content is None:
                content = self.add_message(self.assistant_name, "", markdown=True, complete=False)
                self.messages[item_id] = content
            content.set_source(content.get_source() + data["text"] if kind == "delta" else data["text"],
                               immediate=kind == "assistant")
            self.update_copy_group(content.copy_group, complete=False)
            self.queue_scroll_bottom()
        elif kind == "progress":
            item = data["item"]
            description = item.get("command") or item.get("type", "作業")
            self.status.set_text(("完了: " if data["completed"] else "実行: ") + description)
        elif kind == "error":
            self._response_failed = True
            self.add_message("エラー", data["message"], preserve_summary=data.get("preserve_summary", False))
        elif kind == "state":
            busy = data["busy"]
            if not busy and not data.get("idle_disconnect"):
                self.pending_submission = None
                if self._response_timing:
                    first_finish = self._response_timing.finished_at is None
                    self._response_timing.finish(data.get('finished_at', time.monotonic()), data.get('status') or
                                                 ('failed' if self._response_failed else 'completed'))
                    if first_finish and data.get('status') == 'completed':
                        notify = getattr(self.owner, 'conversation_completed', None)
                        if notify is not None:
                            notify(self)
                self.update_copy_group(self._active_copy_group or [], complete=True)
            self.status.set_text(data["message"])
            self.send_button.set_sensitive(not busy)
            self.stop.set_sensitive(busy)
            self.stop.set_visible(busy)
            if self.page:
                self.page.set_loading(busy)
                self.page.set_needs_attention(bool(self.requests))
            self.update_model_controls()
        elif kind == "request":
            self.show_request(data)
        elif kind == "request_resolved":
            self.remove_request(data["request_id"])
        elif kind == "request_error":
            self.status.set_text(data["message"])
        elif kind == "requests_clear":
            for request_id in list(self.requests):
                self.remove_request(request_id)
        elif kind == "reset":
            self.history_close()
            self.history_init()
            self.topic = "新しいお願い"
            if self.page:
                self.page.set_title(self.topic)
            if hasattr(self, 'keep_button'):
                self.keep_button.set_active(False)
                self.keep_button.set_sensitive(True)
                self.private_button.set_sensitive(True)
                self.private_button.set_label('この会話を保存しない…')
                self.history_update_controls()
            self.recovery_box.set_visible(False)
            self.invalidate_summary()
            self.prompt_history.clear()
            self._prompt_history_index = None
            self.clear_navigation_highlight()
            self.message_widgets.clear()
            self._navigation_index = None
            self.pending_submission = None
            self.clear_attachments()
            self.focus_input()
            while (child := self.history.get_first_child()) is not None:
                self.history.remove(child)
            self.messages.clear()
            self._active_copy_group = None
            self._response_timing = None
            self._response_failed = False
            self.update_navigation()
            for request_id in list(self.requests):
                self.remove_request(request_id)
            self.status.set_text(getattr(self.session, 'startup_message', None) or (
                'お願いを入力してください。' if self.backend_notice else random.choice(self.app.product.startup_tips)))
            self.update_model_controls()
            self.focus_input()

        if kind in {"submitted", "user", "assistant", "state", "summary", "error"}:
            self.history_schedule(immediate=True)
        elif kind == "delta":
            self.history_schedule()

    def remove_request(self, request_id):
        widget = self.requests.pop(request_id, None)
        if widget:
            root = self.get_root()
            focused = root.get_focus() if root is not None else None
            move_focus = focused is not None and focused.is_ancestor(widget)
            self.request_box.remove(widget)
            if move_focus:
                if self.requests:
                    self.focus_request()
                else:
                    self.focus_input()
            if self.page:
                self.page.set_needs_attention(bool(self.requests))

    def show_request(self, data):
        request_id, method, params = data["request_id"], data["method"], data["params"]
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        if method != "item/tool/requestUserInput":
            box.add_css_class("errand-approval")
        self.requests[request_id] = box
        if self.page:
            self.page.set_needs_attention(True)
        self.request_box.append(box)
        def respond(result, remember=False):
            try:
                answer = getattr(self.session, 'answer_in_background', self.session.answer)
                if remember:
                    answer(request_id, result, remember=True)
                else:
                    answer(request_id, result)
            except Exception as error:
                self.status.set_text(str(error))
        if method == 'agent/permission':
            box.append(label('この操作を今回だけ許可しますか？'))
            self.approval_details(box, params)
            row = Gtk.Box(spacing=8)
            for option in params.get('options', []):
                title = '今回だけ許可' if option['kind'] == 'allow_once' else '拒否'
                button = Gtk.Button(label=title)
                button.connect('clicked', lambda _, value=option['optionId']: respond({'option_id': value}))
                row.append(button)
            cancel = Gtk.Button(label='作業を中止')
            cancel.connect('clicked', lambda _: respond({'cancel': True}))
            row.append(cancel)
            box.append(row)
        elif method == "mcpServer/elicitation/request":
            box.append(ElicitationView(params, respond, lambda result: respond(result, remember=True)))
        elif method == "item/tool/requestUserInput":
            box.append(label("Codexからの質問"))
            entries = []
            for question in params["questions"]:
                box.append(label(question["question"]))
                options = question.get("options") or []
                for option in options:
                    box.append(label(option["label"] + ": " + option["description"]))
                entry = Gtk.Entry(visibility=not question.get("isSecret", False),
                                  placeholder_text="選択肢名または回答を入力")
                entry.update_property([Gtk.AccessibleProperty.LABEL], [question["question"]])
                box.append(entry)
                entries.append((question["id"], entry))
            button = Gtk.Button(label="回答を送る")
            def submit(_):
                if any(not entry.get_text().strip() for _, entry in entries):
                    self.status.set_text("すべての質問に回答してください。")
                    return
                respond({"answers": {qid: {"answers": [entry.get_text()]} for qid, entry in entries}})
            button.connect("clicked", submit)
            box.append(button)
            box.response_entry = entries[0][1] if entries else button
        elif method == "item/permissions/requestApproval":
            box.append(label("要求された権限を許可しますか？"))
            self.approval_details(box, params)
            row = Gtk.Box(spacing=8)
            allow = Gtk.Button(label="今回の作業だけ許可")
            allow.connect("clicked", lambda _: respond({"permissions": params.get("permissions", {}), "scope": "turn"}))
            row.append(allow)
            session_allow = Gtk.Button(label="このタブで許可")
            session_allow.set_tooltip_text("要求された権限だけを、このタブを閉じるまで許可します。")
            session_allow.connect("clicked", lambda _: respond({"permissions": params.get("permissions", {}), "scope": "session"}))
            row.append(session_allow)
            deny = Gtk.Button(label="拒否")
            deny.connect("clicked", lambda _: respond({"permissions": {}, "scope": "turn"}))
            row.append(deny)
            box.append(row)
        else:
            box.append(label("この操作を今回だけ許可しますか？"))
            self.approval_details(box, params)
            row = Gtk.Box(spacing=8)
            for title, decision in [("今回だけ許可", "accept"), ("拒否", "decline"), ("作業を中止", "cancel")]:
                button = Gtk.Button(label=title)
                button.connect("clicked", lambda _, d=decision: respond({"decision": d}))
                row.append(button)
            box.append(row)
        GLib.idle_add(self.focus_request)

    def focus_request(self):
        if not self.closed and self.owner.current is self and self.requests:
            box = next(reversed(self.requests.values()))
            target = getattr(box, 'response_entry', None) or box.get_last_child()
            if isinstance(target, ElicitationView):
                fallback = target.decline_button
                target = (next(iter(target.controls.values()), None)
                          if target.mode == 'form' else getattr(target, 'browser_button', None)) or fallback
                if isinstance(target, Gtk.Box):
                    target = target.get_first_child() or fallback
            elif isinstance(target, Gtk.Box):
                target = target.get_first_child()
            target.grab_focus()
        return False

    def conversation_text(self):
        return "\n\n".join(msg['heading'] + "\n" + msg['text'] for msg in self.record['messages'])

    def copy(self, _):
        self.conversation_popover.popdown()
        self.get_clipboard().set(self.conversation_text())
        self.status.set_text("会話全文をコピーしました。")

    def invalidate_summary(self):
        self.summary_text = None
        if hasattr(self, 'summary_copy_button'):
            self.summary_copy_button.set_sensitive(False)
            self.summary_copy_button.set_visible(False)

    def create_summary(self, _):
        self.conversation_popover.popdown()
        try:
            entry = self.selected_model()
            if entry is None:
                raise ValueError("モデルを選んでください。")
            self.invalidate_summary()
            self.session.summarize(self.conversation_text(), model=entry["model"], effort=self.selected_effort())
        except Exception as error:
            self.status.set_text(str(error))

    def copy_summary(self, _):
        self.conversation_popover.popdown()
        if self.summary_text:
            self.get_clipboard().set(self.summary_text)
            self.invalidate_summary()
            self.status.set_text('要約をコピーしました。')
