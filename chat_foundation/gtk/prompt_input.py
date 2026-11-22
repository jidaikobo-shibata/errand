"""Bounded asynchronous paste and text drop for prompt text views."""
from gi.repository import Gdk, Gio, GLib, GObject, Gtk

from ..core.prompt_limits import (MAX_PROMPT_CHARACTERS, MAX_PROMPT_LINE_CHARACTERS,
                                  fits_prompt, prompt_lines)

MAX_PASTE_BYTES = 4 * MAX_PROMPT_CHARACTERS
PASTE_TIMEOUT_MS = 5_000
TEXT_DROP_ACTIONS = Gdk.DragAction.COPY | Gdk.DragAction.MOVE
TEXT_FORMATS = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain")


class PromptInput:
    def __init__(self, view, report_limit, report_error):
        self.view = view
        self.report_limit = report_limit
        self.report_error = report_error
        self.pending = None
        self.pending_drop = None
        self.timeout = None
        self.revision = 0
        self.replaced_selection = None
        self.selection_idle = None
        self.preediting = False
        self.rejected_redo = None
        self.pending_restore = None
        self.restore_idle = None
        buffer = view.get_buffer()
        self.insertion_guard = buffer.connect("insert-text", self.check_insertion)
        self.deletion_guard = buffer.connect("delete-range", self.check_deletion)
        buffer.connect("changed", self.invalidate)
        self.redo_guard = buffer.connect("redo", self.check_redo)
        buffer.connect_after("notify::can-redo", self.redo_changed)
        buffer.connect_after("changed", self.sync_redo_action)
        view.connect_after("notify::editable", lambda *_: self.sync_redo_action(buffer))
        buffer.connect("mark-set", self.mark_changed)
        view.connect("paste-clipboard", self.paste)
        view.connect("unmap", self.cancel)
        view.connect("unmap", self.clear_replaced_selection)
        view.connect("preedit-changed", self.preedit_changed)
        middle_click = Gtk.GestureClick(button=Gdk.BUTTON_MIDDLE)
        middle_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        middle_click.connect("pressed", self.paste_primary)
        view.add_controller(middle_click)

        # The default string target reads the whole payload before insertion.
        for controller in view.observe_controllers():
            if isinstance(controller, Gtk.DropTarget) and GObject.TYPE_STRING in controller.get_gtypes():
                controller.set_propagation_phase(Gtk.PropagationPhase.NONE)
        formats = Gdk.ContentFormats.new(TEXT_FORMATS).union(Gdk.ContentFormats.new_for_gtype(Gtk.TextBuffer))
        text_drop = Gtk.DropTargetAsync.new(formats, TEXT_DROP_ACTIONS)
        text_drop.connect("accept", self.accept_text_drop)
        text_drop.connect("drag-enter", self.text_drop_motion)
        text_drop.connect("drag-motion", self.text_drop_motion)
        text_drop.connect("drop", self.drop_text)
        view.add_controller(text_drop)

    def fits(self, text):
        if fits_prompt(text):
            return True
        self.report_limit()
        return False

    def mark_changed(self, buffer, _location, mark):
        if mark in (buffer.get_insert(), buffer.get_selection_bound()):
            self.invalidate()

    def invalidate(self, *_):
        self.revision += 1
        self.cancel()

    def finish(self, request):
        if request is self.pending:
            self.pending = None
            drop, self.pending_drop = self.pending_drop, None
            if self.timeout is not None:
                GLib.source_remove(self.timeout)
                self.timeout = None
            return drop
        return None

    def cancel(self, *_):
        request = self.pending
        if request is not None:
            drop = self.finish(request)
            request.cancel()
            if drop is not None:
                drop.finish(Gdk.DragAction(0))

    def timed_out(self):
        source = self.source_name()
        self.timeout = None
        self.cancel()
        self.report_error(f"{source}の読み取りが時間切れになりました。")
        return GLib.SOURCE_REMOVE

    def clear_replaced_selection(self, *_):
        if self.selection_idle is not None:
            GLib.source_remove(self.selection_idle)
            self.selection_idle = None
        self.replaced_selection = None

    def expire_selection(self):
        self.selection_idle = None
        if not self.preediting:
            self.clear_replaced_selection()
        return GLib.SOURCE_REMOVE

    def preedit_changed(self, _view, text):
        self.preediting = bool(text)
        if self.replaced_selection is not None and self.selection_idle is None:
            self.selection_idle = GLib.idle_add(self.expire_selection)

    def check_insertion(self, buffer, location, text, length):
        # GTK may delete the old selection before committing replacement text.
        replacement = self.replaced_selection
        self.clear_replaced_selection()
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        offset = location.get_offset()
        if self.fits(current[:offset] + text + current[offset:]):
            return
        buffer.stop_emission_by_name("insert-text")
        if replacement is not None:
            expected, removed, left, cursor_at_left = replacement
            if current == expected and offset == left:
                self.pending_restore = replacement
                if self.restore_idle is None:
                    self.restore_idle = GLib.idle_add(self.restore_when_idle, buffer, priority=GLib.PRIORITY_HIGH_IDLE)

    def restore_when_idle(self, buffer):
        self.restore_idle = None
        replacement, self.pending_restore = self.pending_restore, None
        if replacement is not None:
            self.restore_rejected_selection(buffer, replacement)
        return GLib.SOURCE_REMOVE

    def restore_rejected_selection(self, buffer, replacement):
        expected, removed, left, cursor_at_left = replacement
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        if current != expected:
            return
        cursor, bound = (buffer.get_iter_at_mark(mark).get_offset()
                         for mark in (buffer.get_insert(), buffer.get_selection_bound()))
        original = expected[:left] + removed + expected[left:]
        # Undo GTK's deletion after it has closed the input action. This keeps
        # the restoration out of the undo stack.
        with buffer.handler_block(self.insertion_guard), buffer.handler_block(self.deletion_guard):
            if buffer.get_can_undo():
                buffer.undo()
                current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
                if current == original:
                    self.rejected_redo = original
                else:
                    # A coalesced undo may include earlier edits.
                    with buffer.handler_block(self.redo_guard):
                        buffer.redo()
                    buffer.insert(buffer.get_iter_at_offset(left), removed)
            else:
                buffer.insert(buffer.get_iter_at_offset(left), removed)
        if cursor == bound == left:
            cursor, bound = (left, left + len(removed)) if cursor_at_left else (left + len(removed), left)
        else:
            cursor += len(removed) if cursor > left else 0
            bound += len(removed) if bound > left else 0
        buffer.select_range(buffer.get_iter_at_offset(cursor), buffer.get_iter_at_offset(bound))
        self.sync_redo_action(buffer)

    def redo_is_rejected(self, buffer):
        return (self.rejected_redo is not None
                and buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True) == self.rejected_redo)

    def check_redo(self, buffer):
        if self.redo_is_rejected(buffer):
            buffer.stop_emission_by_name("redo")

    def sync_redo_action(self, buffer):
        enabled = self.view.get_editable() and buffer.get_can_redo() and not self.redo_is_rejected(buffer)
        self.view.action_set_enabled("text.redo", enabled)

    def redo_changed(self, buffer, _property):
        if not buffer.get_can_redo():
            self.rejected_redo = None
        self.sync_redo_action(buffer)

    def check_deletion(self, buffer, start, end):
        self.clear_replaced_selection()
        left, right = start.get_offset(), end.get_offset()
        selection = buffer.get_selection_bounds()
        replaces_selection = selection and tuple(it.get_offset() for it in selection) == (left, right)
        joins_lines = start.get_line() != end.get_line()
        if not joins_lines and not replaces_selection:
            return
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        result = current[:left] + current[right:]
        if joins_lines:
            original_max = max(map(len, prompt_lines(current)))
            if max(map(len, prompt_lines(result))) > max(original_max, MAX_PROMPT_LINE_CHARACTERS):
                self.report_limit()
                buffer.stop_emission_by_name("delete-range")
                return
        if replaces_selection:
            cursor_at_left = buffer.get_iter_at_mark(buffer.get_insert()).get_offset() == left
            self.replaced_selection = (result, current[left:right], left, cursor_at_left)
            self.selection_idle = GLib.idle_add(self.expire_selection)

    def paste(self, view):
        # Check before deleting the selection, so a rejected paste keeps the draft.
        view.stop_emission_by_name("paste-clipboard")
        if view.get_editable():
            self.read_text(view.get_clipboard())

    def paste_primary(self, gesture, _count, x, y):
        view = self.view
        if not view.get_settings().get_property("gtk-enable-primary-paste"):
            return
        # Claim before GtkTextView can read the primary clipboard itself.
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        if not view.get_editable():
            return
        view.grab_focus()
        self.read_text(view.get_primary_clipboard(), self.offset_at(x, y))

    def offset_at(self, x, y):
        bx, by = self.view.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        _, location = self.view.get_iter_at_location(bx, by)
        return location.get_offset()

    def accept_text_drop(self, _target, drop):
        formats = drop.get_formats()
        return (self.view.get_editable()
                and bool(drop.get_actions() & TEXT_DROP_ACTIONS)
                and not formats.contain_gtype(Gdk.FileList)
                and not formats.contain_mime_type("text/uri-list")
                and (any(formats.contain_mime_type(mime) for mime in TEXT_FORMATS)
                     or (drop.get_drag() is not None and formats.contain_gtype(Gtk.TextBuffer))))

    def drop_hits_selection(self, offset):
        bounds = self.view.get_buffer().get_selection_bounds()
        return bool(bounds and bounds[0].get_offset() <= offset <= bounds[1].get_offset())

    def text_drop_motion(self, _target, drop, x, y):
        if self.drop_hits_selection(self.offset_at(x, y)):
            return Gdk.DragAction(0)
        return self.text_drop_action(drop)

    def text_drop_action(self, drop):
        actions = drop.get_actions() & TEXT_DROP_ACTIONS
        drag = drop.get_drag()
        # Prefer moving text within the application, and copying from outside.
        if drag is not None and actions & Gdk.DragAction.MOVE:
            return Gdk.DragAction.MOVE
        if actions & Gdk.DragAction.COPY:
            return Gdk.DragAction.COPY
        return actions

    def drop_text(self, target, drop, x, y):
        if not self.accept_text_drop(target, drop):
            return False
        offset = self.offset_at(x, y)
        if self.drop_hits_selection(offset):
            return False
        action = self.text_drop_action(drop)
        drag = drop.get_drag()
        if drag is not None:
            selected = drag.get_selected_action()
            if selected in (Gdk.DragAction.COPY, Gdk.DragAction.MOVE) and selected & drop.get_actions():
                action = selected
        self.read_text(drop, offset, drop=drop, action=action)
        return True

    def source_name(self):
        return "ドロップしたテキスト" if self.pending_drop is not None else "クリップボード"

    def read_text(self, source, offset=None, *, drop=None, action=Gdk.DragAction(0)):
        self.cancel()
        cancel = self.pending = Gio.Cancellable()
        self.pending_drop = drop
        revision = self.revision
        data = bytearray()
        self.timeout = GLib.timeout_add(PASTE_TIMEOUT_MS, self.timed_out)

        def is_current():
            return cancel is self.pending and revision == self.revision

        def read_failed():
            if is_current():
                self.report_error(f"{self.source_name()}の内容を読み取れませんでした。")

        def read_next(stream):
            remaining = MAX_PASTE_BYTES + 1 - len(data)
            stream.read_bytes_async(min(16384, remaining), GLib.PRIORITY_DEFAULT, cancel, chunk_ready)

        def chunk_ready(stream, result):
            try:
                chunk = stream.read_bytes_finish(result).get_data()
                if is_current() and chunk:
                    data.extend(chunk)
                    if len(data) <= MAX_PASTE_BYTES:
                        read_next(stream)
                        return
                    self.report_limit()
                elif is_current():
                    text = data.decode('utf-8')
                    if '\x00' in text:
                        read_failed()
                    else:
                        completed_drop = self.finish(cancel)
                        inserted = self.insert_pasted_prompt(
                            text, revision, offset, replace_selection=completed_drop is None)
                        if completed_drop is not None:
                            completed_drop.finish(action if inserted else Gdk.DragAction(0))
            except (GLib.Error, UnicodeError):
                read_failed()
            failed_drop = self.finish(cancel)
            if failed_drop is not None:
                failed_drop.finish(Gdk.DragAction(0))
            stream.close_async(GLib.PRIORITY_DEFAULT, None, None)

        def stream_ready(clipboard, result):
            try:
                stream, _mime = clipboard.read_finish(result)
                if is_current():
                    read_next(stream)
                else:
                    stream.close_async(GLib.PRIORITY_DEFAULT, None, None)
            except GLib.Error:
                read_failed()
                failed_drop = self.finish(cancel)
                if failed_drop is not None:
                    failed_drop.finish(Gdk.DragAction(0))

        def local_buffer_ready(source, result):
            try:
                origin = source.read_value_finish(result)
                if isinstance(origin, GObject.Value):
                    origin = origin.get_object()
            except GLib.Error:
                origin = None
            if not is_current():
                return
            if origin == self.view.get_buffer():
                self.finish(cancel)
                # This is a local edit. End the transfer without asking GTK
                # to delete the source range after we have rearranged it.
                drop.finish(Gdk.DragAction(0))
                if revision == self.revision:
                    self.move_selection(offset)
            else:
                read_stream()

        def read_stream():
            source.read_async(TEXT_FORMATS, GLib.PRIORITY_DEFAULT, cancel, stream_ready)

        drag = drop.get_drag() if drop is not None else None
        if (drag is not None and action == Gdk.DragAction.MOVE
                and drag.get_content().ref_formats().contain_gtype(Gtk.TextBuffer)):
            drop.read_value_async(Gtk.TextBuffer, GLib.PRIORITY_DEFAULT, cancel, local_buffer_ready)
        else:
            read_stream()

    def move_selection(self, offset):
        buffer = self.view.get_buffer()
        selection = buffer.get_selection_bounds()
        if not self.view.get_editable() or not selection or self.drop_hits_selection(offset):
            return False
        start, end = selection
        left, right = start.get_offset(), end.get_offset()
        text = buffer.get_text(start, end, True)
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        remaining = current[:left] + current[right:]
        target = offset if offset < left else offset - (right - left)
        if not self.fits(remaining[:target] + text + remaining[target:]):
            return False
        buffer.begin_user_action()
        try:
            with buffer.handler_block(self.deletion_guard):
                buffer.delete(start, end)
            location = buffer.get_iter_at_offset(target)
            buffer.insert(location, text)
            buffer.place_cursor(location)
        finally:
            buffer.end_user_action()
        return True

    def insert_pasted_prompt(self, text, revision, offset=None, *, replace_selection=True):
        if revision != self.revision or not self.view.get_editable():
            return False
        if not text:
            return False
        buffer = self.view.get_buffer()
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        selection = buffer.get_selection_bounds()
        if offset is None:
            offset = buffer.get_iter_at_mark(buffer.get_insert()).get_offset()
        start = end = offset
        if selection and replace_selection:
            left, right = (mark.get_offset() for mark in selection)
            if left <= offset <= right:
                start, end = left, right
        if not self.fits(current[:start] + text + current[end:]):
            return False
        buffer.begin_user_action()
        try:
            buffer.select_range(buffer.get_iter_at_offset(start), buffer.get_iter_at_offset(end))
            with buffer.handler_block(self.deletion_guard):
                buffer.delete_selection(True, True)
            buffer.insert_at_cursor(text)
        finally:
            buffer.end_user_action()
        return True
