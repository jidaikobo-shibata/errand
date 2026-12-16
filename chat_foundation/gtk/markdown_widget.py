"""Markdown prose and framed, independently copyable fenced code blocks."""
import csv
import io
from gi.repository import GObject, GLib, Gtk, Pango

from ..core.markdown import blocks, inline, render
from .math_widget import MathBlock


class CodeBlock(Gtk.Frame):
    def __init__(self, block):
        super().__init__()
        self.add_css_class("card")
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8,
                       margin_start=12, margin_end=12, margin_top=10, margin_bottom=10)
        self.set_child(body)
        header = Gtk.Box(spacing=8)
        self.language = Gtk.Label(xalign=0, hexpand=True)
        self.language.set_ellipsize(Pango.EllipsizeMode.END)
        self.language.set_max_width_chars(28)
        self.language.add_css_class("dim-label")
        header.append(self.language)
        self.copy_button = Gtk.Button(label="コードをコピー")
        self.copy_button.connect("clicked", self.copy)
        header.append(self.copy_button)
        body.append(header)
        self.code = Gtk.Label(xalign=0, selectable=True, wrap=True)
        self.code.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
        attributes = Pango.AttrList()
        attributes.insert(Pango.attr_family_new("monospace"))
        self.code.set_attributes(attributes)
        body.append(self.code)
        self.copy_to_clipboard = lambda text: self.get_clipboard().set(text)
        self.update(block)

    def update(self, block):
        if getattr(self, "block", None) == block:
            return
        self.block = block
        self.language.set_text((block.language or "コード") + (" — 受信中" if not block.complete else ""))
        self.code.set_text(block.text.removesuffix("\n").removesuffix("\r"))
        self.copy_button.set_label("コードをコピー")
        self.copy_button.update_property([Gtk.AccessibleProperty.LABEL],
                                        [f"{block.language or 'コード'}ブロックをコピー"])

    def copy(self, _):
        self.copy_to_clipboard(self.block.text)
        self.copy_button.set_label("コピーしました")


class TableBlock(Gtk.Grid):
    def __init__(self, block):
        super().__init__(column_homogeneous=True, hexpand=True)
        self.add_css_class("card")
        self.cells = []
        self.update(block)

    def update(self, block):
        old = getattr(self, 'block', None)
        if old == block:
            return
        columns = len(block.rows[0])
        if old is not None and len(old.rows[0]) != columns:
            for cell in self.cells:
                self.remove(cell)
            self.cells = []
            old = None
        self.block = block
        header_changed = old is None or old.rows[0] != block.rows[0]
        alignment_changed = old is None or old.alignments != block.alignments
        if header_changed:
            self.update_property([Gtk.AccessibleProperty.LABEL], ["表: " + "、".join(block.rows[0])])
        needed = len(block.rows) * columns
        for cell in self.cells[needed:]:
            self.remove(cell)
        self.cells = self.cells[:needed]
        for row_index, row in enumerate(block.rows):
            previous = old.rows[row_index] if old is not None and row_index < len(old.rows) else None
            if previous == row and not header_changed and not alignment_changed:
                continue
            for column, text in enumerate(row):
                index = row_index * columns + column
                created = index >= len(self.cells)
                if created:
                    cell = Gtk.Label(wrap=True, selectable=True, hexpand=True, valign=Gtk.Align.FILL)
                    cell.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                    cell.set_max_width_chars(24)
                    cell.add_css_class("errand-table-cell")
                    if row_index == 0:
                        cell.add_css_class("errand-table-header")
                    self.attach(cell, column, row_index, 1, 1)
                    self.cells.append(cell)
                cell = self.cells[index]
                changed = created or previous is None or previous[column] != text
                if changed:
                    cell.set_markup(inline(text))
                if created or alignment_changed:
                    cell.set_xalign({"left": 0, "center": 0.5, "right": 1}[block.alignments[column]])
                if row_index and (changed or header_changed):
                    cell.update_property([Gtk.AccessibleProperty.LABEL],
                                         [block.rows[0][column] + ": " + cell.get_text()])

    def get_text(self):
        return "\n".join(" | ".join(cell.get_text() for cell in self.cells[start:start + len(self.block.rows[0])])
                         for start in range(0, len(self.cells), len(self.block.rows[0])))

    def get_label(self):
        return "\n".join(cell.get_label() for cell in self.cells)

    def get_copy_text(self):
        output = io.StringIO()
        writer = csv.writer(output, delimiter='\t', lineterminator='\n')
        columns = len(self.block.rows[0])
        for start in range(0, len(self.cells), columns):
            writer.writerow(cell.get_text() for cell in self.cells[start:start + columns])
        return output.getvalue().removesuffix('\n')


class QuoteBlock(Gtk.Box):
    def __init__(self, block, depth):
        super().__init__(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        self.add_css_class("errand-quote")
        self.line = Gtk.Separator(orientation=Gtk.Orientation.VERTICAL)
        self.line.set_size_request(3, -1)
        self.line.set_opacity(1.0)
        self.append(self.line)
        self.content = MarkdownView(depth=depth + 1)
        self.content.set_hexpand(True)
        self.append(self.content)
        self.update(block)

    def update(self, block):
        if getattr(self, "block", None) == block:
            return
        self.block = block
        self.content.set_source(block.text.rstrip("\r\n"), immediate=True)

    def get_text(self):
        return self.content.get_text()

    def get_label(self):
        return self.content.get_label()

    def get_copy_text(self):
        return self.content.get_copy_text()


class MarkdownView(Gtk.Box):
    __gsignals__ = {"rendered": (GObject.SignalFlags.RUN_LAST, None, ()),
                    "source-changed": (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, source="", depth=0):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.depth = depth
        self._source = source
        self._pending = None
        self._parts = []
        self._inline_cache = {}
        self.flush()

    def get_source(self):
        return self._source

    def get_copy_text(self):
        if self._pending is not None:
            self.set_source(self._source, immediate=True)
        return '\n'.join(part.get_copy_text() if hasattr(part, 'get_copy_text')
                         else part.block.text.rstrip('\r\n') if isinstance(part, CodeBlock)
                         else part.get_text() for part in self._parts)

    def get_text(self):
        return "\n".join(part.code.get_text() if isinstance(part, CodeBlock) else part.get_text()
                         for part in self._parts)

    def get_label(self):
        return "\n".join(part.code.get_label() if isinstance(part, CodeBlock) else part.get_label()
                         for part in self._parts)

    def set_source(self, source, immediate=False):
        self._source = source
        self.emit("source-changed")
        if immediate:
            if self._pending is not None:
                GLib.source_remove(self._pending)
                self._pending = None
            self.flush()
        elif self._pending is None:
            self._pending = GLib.timeout_add(50, self.flush)

    def flush(self):
        self._pending = None
        parsed = blocks(self._source)
        previous, current = self._inline_cache, {}
        cached_characters = 0
        def render_inline(text):
            nonlocal cached_characters
            markup = current.get(text)
            if markup is None:
                markup = previous.get(text)
            if markup is None:
                markup = inline(text)
            if (len(text) <= 4096 and len(current) < 512 and text not in current
                    and cached_characters + len(text) <= 65536):
                current[text] = markup
                cached_characters += len(text)
            return markup
        for index, block in enumerate(parsed):
            if index < len(self._parts) and self._parts[index].block_kind != block.kind:
                for part in self._parts[index:]:
                    self.remove(part)
                self._parts = self._parts[:index]
            if index == len(self._parts):
                if block.kind == "code":
                    part = CodeBlock(block)
                elif block.kind == "table":
                    part = TableBlock(block)
                elif block.kind == "math":
                    part = MathBlock(block)
                elif block.kind == "quote" and self.depth < 16:
                    part = QuoteBlock(block, self.depth)
                else:
                    part = Gtk.Label(xalign=0, wrap=True, selectable=True)
                    part.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
                part.block_kind = block.kind
                self._parts.append(part)
                self.append(part)
            part = self._parts[index]
            if getattr(part, "rendered_block", None) == block:
                continue
            if isinstance(part, (CodeBlock, TableBlock, MathBlock, QuoteBlock)):
                part.update(block)
            else:
                part.set_markup(render(block.text.rstrip("\r\n"), render_inline=render_inline))
            part.rendered_block = block
        for part in self._parts[len(parsed):]:
            self.remove(part)
        self._parts = self._parts[:len(parsed)]
        # Retain at most 64K input characters, scoped to this view, never a global transcript cache.
        self._inline_cache = current
        self.emit("rendered")
        return False
