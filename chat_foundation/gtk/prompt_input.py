"""Bounded asynchronous paste for prompt text views."""
from gi.repository import Gdk, Gio, GLib, Gtk

from ..core.prompt_limits import MAX_PROMPT_CHARACTERS, fits_prompt

MAX_PASTE_BYTES = 4 * MAX_PROMPT_CHARACTERS
PASTE_TIMEOUT_MS = 5_000


class PromptInput:
    def __init__(self, view, report_limit, report_error):
        self.view = view
        self.report_limit = report_limit
        self.report_error = report_error
        self.pending = None
        self.timeout = None
        self.revision = 0
        buffer = view.get_buffer()
        buffer.connect("insert-text", self.check_insertion)
        buffer.connect("changed", self.invalidate)
        buffer.connect("mark-set", self.mark_changed)
        view.connect("paste-clipboard", self.paste)
        view.connect("unmap", self.cancel)
        middle_click = Gtk.GestureClick(button=Gdk.BUTTON_MIDDLE)
        middle_click.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        middle_click.connect("pressed", self.paste_primary)
        view.add_controller(middle_click)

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
            if self.timeout is not None:
                GLib.source_remove(self.timeout)
                self.timeout = None

    def cancel(self, *_):
        request = self.pending
        if request is not None:
            self.finish(request)
            request.cancel()

    def timed_out(self):
        self.timeout = None
        self.cancel()
        self.report_error("クリップボードの読み取りが時間切れになりました。")
        return GLib.SOURCE_REMOVE

    def check_insertion(self, buffer, location, text, length):
        # insert-text runs before GTK inserts or lays out the new text.
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        offset = location.get_offset()
        if not self.fits(current[:offset] + text + current[offset:]):
            buffer.stop_emission_by_name("insert-text")

    def paste(self, view):
        # Check before deleting the selection, so a rejected paste keeps the draft.
        view.stop_emission_by_name("paste-clipboard")
        if view.get_editable():
            self.read_clipboard(view.get_clipboard())

    def paste_primary(self, gesture, _count, x, y):
        view = self.view
        if not view.get_settings().get_property("gtk-enable-primary-paste"):
            return
        # Claim before GtkTextView can read the primary clipboard itself.
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        if not view.get_editable():
            return
        view.grab_focus()
        bx, by = view.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        _, location = view.get_iter_at_location(bx, by)
        self.read_clipboard(view.get_primary_clipboard(), location.get_offset())

    def read_clipboard(self, clipboard, offset=None):
        self.cancel()
        cancel = self.pending = Gio.Cancellable()
        revision = self.revision
        data = bytearray()
        self.timeout = GLib.timeout_add(PASTE_TIMEOUT_MS, self.timed_out)

        def is_current():
            return cancel is self.pending and revision == self.revision

        def read_failed():
            if is_current():
                self.report_error("クリップボードのテキストを読み取れませんでした。")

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
                        self.finish(cancel)
                        self.insert_pasted_prompt(text, revision, offset)
            except (GLib.Error, UnicodeError):
                read_failed()
            self.finish(cancel)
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
                self.finish(cancel)

        clipboard.read_async(
            ['text/plain;charset=utf-8', 'UTF8_STRING', 'text/plain'], GLib.PRIORITY_DEFAULT, cancel, stream_ready)

    def insert_pasted_prompt(self, text, revision, offset=None):
        if revision != self.revision or not self.view.get_editable():
            return
        if not text:
            return
        buffer = self.view.get_buffer()
        current = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)
        selection = buffer.get_selection_bounds()
        if offset is None:
            offset = buffer.get_iter_at_mark(buffer.get_insert()).get_offset()
        start = end = offset
        if selection:
            left, right = (mark.get_offset() for mark in selection)
            if left <= offset <= right:
                start, end = left, right
        if not self.fits(current[:start] + text + current[end:]):
            return
        buffer.begin_user_action()
        try:
            buffer.select_range(buffer.get_iter_at_offset(start), buffer.get_iter_at_offset(end))
            buffer.delete_selection(True, True)
            buffer.insert_at_cursor(text)
        finally:
            buffer.end_user_action()
