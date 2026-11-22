"""Bounded asynchronous paste and text drop for prompt text views."""
from weakref import ref

from gi.repository import Gdk, Gio, GLib, GObject, Gtk

from ..core.prompt_limits import (MAX_PROMPT_CHARACTERS, MAX_PROMPT_LINE_CHARACTERS,
                                  fits_prompt, prompt_lines)

MAX_PASTE_BYTES = 4 * MAX_PROMPT_CHARACTERS
PASTE_TIMEOUT_MS = 5_000
TEXT_DROP_ACTIONS = Gdk.DragAction.COPY | Gdk.DragAction.MOVE
TEXT_FORMATS = ("text/plain;charset=utf-8", "UTF8_STRING", "text/plain")


class PromptTextView(Gtk.TextView):
    """Use the same explicit delete path for the context menu and keyboard."""

    def is_composing(self):
        tracker_ref = getattr(self.get_buffer(), "_prompt_input", None)
        tracker = tracker_ref() if tracker_ref is not None else None
        return tracker is not None and tracker.preediting

    def delete_selection_action(self, _name, _parameter):
        if self.get_editable() and self.get_buffer().get_has_selection():
            self.emit("delete-from-cursor", Gtk.DeleteType.CHARS, 1)


PromptTextView.install_action("selection.delete", None, PromptTextView.delete_selection_action)


class PromptInput:
    def __init__(self, view, report_limit, report_error, *, accepts_text=fits_prompt,
                 max_read_bytes=MAX_PASTE_BYTES):
        self.view = view
        self.report_limit = report_limit
        self.report_error = report_error
        self.accepts_text = accepts_text
        self.max_read_bytes = max_read_bytes
        self.pending = None
        self.pending_drop = None
        self.timeout = None
        self.revision = 0
        self.drag_selection = None
        self.replaced_selection = None
        self.selection_idle = None
        self.preediting = False
        self.user_action = False
        self.explicit_deletion_depth = 0
        self.history_replay_depth = 0
        buffer = self.buffer = view.get_buffer()
        buffer._prompt_input = ref(self)
        self.mark_offsets = self.cursor_offsets(buffer)
        self.insertion_guard = buffer.connect("insert-text", self.check_insertion)
        self.deletion_guard = buffer.connect("delete-range", self.check_deletion)
        buffer.connect("changed", self.buffer_changed)
        buffer.connect("begin-user-action", self.begin_user_action)
        buffer.connect("end-user-action", self.end_user_action)
        buffer.connect("mark-set", self.mark_changed)
        for signal in ("undo", "redo"):
            buffer.connect(signal, self.begin_history_replay)
            buffer.connect_after(signal, self.end_history_replay)
        view.connect("paste-clipboard", self.paste)
        view.connect("unmap", self.cancel)
        view.connect("unmap", self.clear_replaced_selection)
        view.connect("preedit-changed", self.preedit_changed)
        view.connect("cut-clipboard", self.check_cut)
        for signal in ("delete-from-cursor", "backspace", "cut-clipboard"):
            view.connect(signal, self.begin_explicit_deletion)
            view.connect_after(signal, self.end_explicit_deletion)
        selection_press = Gtk.GestureClick(button=Gdk.BUTTON_PRIMARY)
        selection_press.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        selection_press.connect("pressed", self.capture_drag_selection)
        view.add_controller(selection_press)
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

    def ready_for(self, action):
        if self.preediting:
            self.report_error(f"文字の変換を確定してから{action}してください。")
            return False
        if self.pending is not None:
            self.report_error(f"テキストを読み取っています。入力欄に反映されてから{action}してください。")
            return False
        return True

    def fits(self, text):
        if self.accepts_text(text):
            return True
        self.report_limit()
        return False

    @staticmethod
    def cursor_offsets(buffer):
        return tuple(buffer.get_iter_at_mark(mark).get_offset()
                     for mark in (buffer.get_insert(), buffer.get_selection_bound()))

    def mark_changed(self, buffer, _location, mark):
        if mark in (buffer.get_insert(), buffer.get_selection_bound()):
            offsets = self.cursor_offsets(buffer)
            if offsets != self.mark_offsets:
                self.mark_offsets = offsets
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

    def begin_user_action(self, _buffer):
        self.user_action = True

    def end_user_action(self, _buffer):
        self.user_action = False

    def buffer_changed(self, buffer):
        self.mark_offsets = self.cursor_offsets(buffer)
        self.clear_replaced_selection()
        self.invalidate()

    def expire_selection(self):
        self.selection_idle = None
        if not self.preediting and self.replaced_selection is not None:
            left, right = self.replaced_selection
            self.clear_replaced_selection()
            buffer = self.view.get_buffer()
            start, end = buffer.get_iter_at_offset(left), buffer.get_iter_at_offset(right)
            if self.deletion_fits(buffer, start, end):
                buffer.begin_user_action()
                try:
                    with buffer.handler_block(self.deletion_guard):
                        buffer.delete(start, end)
                finally:
                    buffer.end_user_action()
        return GLib.SOURCE_REMOVE

    def preedit_changed(self, _view, text):
        was_preediting = self.preediting
        self.preediting = bool(text)
        if was_preediting and not self.preediting and self.replaced_selection is not None:
            # A cancelled composition must leave the original selection intact.
            if self.selection_idle is not None:
                GLib.source_remove(self.selection_idle)
            self.selection_idle = GLib.idle_add(self.clear_replaced_selection)

    def begin_history_replay(self, _buffer):
        self.history_replay_depth += 1

    def end_history_replay(self, _buffer):
        self.history_replay_depth -= 1

    def check_insertion(self, buffer, location, text, length):
        # GTK can temporarily exceed a limit while replaying a grouped edit.
        if self.history_replay_depth:
            return
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        offset = location.get_offset()
        replacement = self.replaced_selection
        self.clear_replaced_selection()
        if replacement is not None:
            left, right = replacement
            selection = self.selection_offsets(buffer)
            replacing_selection = selection == replacement and offset in replacement
            overwriting = not selection and self.view.get_overwrite() and offset == left
            if replacing_selection or overwriting:
                buffer.stop_emission_by_name("insert-text")
                if self.fits(current[:left] + text + current[right:]):
                    self.replace_range(buffer, left, right, text)
                return
        if not self.fits(current[:offset] + text + current[offset:]):
            buffer.stop_emission_by_name("insert-text")

    @staticmethod
    def selection_offsets(buffer):
        return tuple(it.get_offset() for it in buffer.get_selection_bounds())

    def deletion_fits(self, buffer, start, end):
        if start.get_line() == end.get_line() and "\u2028" not in buffer.get_text(start, end, True):
            return True
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        result = current[:start.get_offset()] + current[end.get_offset():]
        if max(map(len, prompt_lines(result))) <= max(max(map(len, prompt_lines(current))),
                                                     MAX_PROMPT_LINE_CHARACTERS):
            return True
        self.report_limit()
        return False

    def check_cut(self, view):
        buffer = view.get_buffer()
        bounds = buffer.get_selection_bounds()
        if not bounds:
            # GTK also supports cutting from its keyboard selection anchor.
            anchor = buffer.get_mark("anchor")
            if anchor is None:
                return
            bounds = [buffer.get_iter_at_mark(mark) for mark in (anchor, buffer.get_insert())]
            bounds.sort(key=lambda it: it.get_offset())
        if not self.deletion_fits(buffer, *bounds):
            view.stop_emission_by_name("cut-clipboard")

    def begin_explicit_deletion(self, *_):
        self.explicit_deletion_depth += 1

    def end_explicit_deletion(self, *_):
        self.explicit_deletion_depth -= 1

    def check_deletion(self, buffer, start, end):
        if self.history_replay_depth:
            return
        self.clear_replaced_selection()
        bounds = (start.get_offset(), end.get_offset())
        selection = self.selection_offsets(buffer)
        overwriting = False
        if not selection and self.view.get_overwrite() and bounds[0] == self.mark_offsets[0]:
            following = start.copy()
            following.forward_cursor_position()
            overwriting = start.get_line() == end.get_line() and following.equal(end)
        if self.user_action and not self.explicit_deletion_depth and (bounds == selection or overwriting):
            # GTK deletes the old text before committing a replacement.
            # Wait so we can validate and apply both steps together.
            buffer.stop_emission_by_name("delete-range")
            self.replaced_selection = bounds
            self.selection_idle = GLib.idle_add(self.expire_selection, priority=GLib.PRIORITY_HIGH_IDLE)
        elif not self.deletion_fits(buffer, start, end):
            buffer.stop_emission_by_name("delete-range")

    def replace_range(self, buffer, start, end, text):
        buffer.begin_user_action()
        try:
            with buffer.handler_block(self.deletion_guard):
                buffer.delete(buffer.get_iter_at_offset(start), buffer.get_iter_at_offset(end))
            location = buffer.get_iter_at_offset(start)
            with buffer.handler_block(self.insertion_guard):
                buffer.insert(location, text)
            buffer.place_cursor(location)
        finally:
            buffer.end_user_action()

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

    def capture_drag_selection(self, _gesture, count, x, y):
        self.drag_selection = None
        bounds = self.selection_offsets(self.buffer)
        if count == 1 and bounds and bounds[0] <= self.offset_at(x, y) < bounds[1]:
            # GTK starts native selection drags from this press. It retains
            # its own source marks, so later selection changes invalidate it.
            self.drag_selection = (self.revision, bounds)

    def drag_selection_is_current(self):
        return (self.view.get_editable() and self.view.get_buffer() == self.buffer
                and self.drag_selection == (self.revision, self.selection_offsets(self.buffer)))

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
        move_origin = None
        origin_snapshot = None
        self.timeout = GLib.timeout_add(PASTE_TIMEOUT_MS, self.timed_out)

        def is_current():
            return cancel is self.pending and revision == self.revision

        def read_failed():
            if is_current():
                self.report_error(f"{self.source_name()}の内容を読み取れませんでした。")

        def origin_allows_move(origin, text=None):
            selection = origin.get_selection_bounds()
            tracker_ref = getattr(origin, "_prompt_input", None)
            tracker = tracker_ref() if tracker_ref is not None else None
            if (tracker is None or not tracker.drag_selection_is_current()
                    or tracker.drag_selection != origin_snapshot
                    or (text is not None and origin.get_text(*selection, True) != text)):
                self.report_error("ドラッグ元の選択を確認できませんでした。選び直してから移動してください。")
                return False
            return self.deletion_fits(origin, *selection)

        def read_next(stream):
            remaining = self.max_read_bytes + 1 - len(data)
            stream.read_bytes_async(min(16384, remaining), GLib.PRIORITY_DEFAULT, cancel, chunk_ready)

        def chunk_ready(stream, result):
            try:
                chunk = stream.read_bytes_finish(result).get_data()
                if is_current() and chunk:
                    data.extend(chunk)
                    if len(data) <= self.max_read_bytes:
                        read_next(stream)
                        return
                    self.report_limit()
                elif is_current():
                    text = data.decode('utf-8')
                    if '\x00' in text:
                        read_failed()
                    elif move_origin is None or origin_allows_move(move_origin, text):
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
            nonlocal move_origin, origin_snapshot
            try:
                origin = source.read_value_finish(result)
                if isinstance(origin, GObject.Value):
                    origin = origin.get_object()
            except GLib.Error:
                origin = None
            if not is_current():
                return
            tracker_ref = getattr(origin, "_prompt_input", None)
            tracker = tracker_ref() if tracker_ref is not None else None
            if tracker is None or not tracker.drag_selection_is_current():
                self.report_error("ドラッグ元の選択を確認できませんでした。選び直してから移動してください。")
                self.finish(cancel)
                drop.finish(Gdk.DragAction(0))
                return
            origin_snapshot = tracker.drag_selection
            if origin == self.view.get_buffer():
                self.finish(cancel)
                # This is a local edit. End the transfer without asking GTK
                # to delete the source range after we have rearranged it.
                drop.finish(Gdk.DragAction(0))
                if revision == self.revision and tracker.drag_selection_is_current():
                    self.move_selection(offset)
            elif origin_allows_move(origin):
                move_origin = origin
                read_stream()
            else:
                self.finish(cancel)
                drop.finish(Gdk.DragAction(0))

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
        self.replace_range(buffer, start, end, text)
        return True
