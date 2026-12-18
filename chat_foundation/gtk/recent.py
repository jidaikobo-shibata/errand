"""Small, lazy recent-conversation list. Opening records never launches an AI."""
from datetime import datetime
from gi.repository import Adw, GLib, Gtk


class RecentConversations(Adw.Dialog):
    def __init__(self, store, open_record, delete_record):
        super().__init__(title='最近の会話', content_width=540, content_height=480)
        self.store, self.open_record, self.delete_record = store, open_record, delete_record
        self._closed = False
        self._opening = False
        self.connect('closed', lambda *_: setattr(self, '_closed', True))
        toolbar = Adw.ToolbarView()
        toolbar.add_top_bar(Adw.HeaderBar())
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12,
                          margin_start=16, margin_end=16, margin_top=12, margin_bottom=16)
        self.status = Gtk.Label(label='会話を読み込んでいます…', wrap=True, xalign=0)
        content.append(self.status)
        self.warning = Gtk.Label(wrap=True, xalign=0, selectable=True, focusable=True, visible=False)
        self.warning.add_css_class('warning')
        content.append(self.warning)
        self.list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.list.add_css_class('boxed-list')
        scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        scroll.set_child(self.list)
        content.append(scroll)
        toolbar.set_content(content)
        self.set_child(toolbar)
        self.reload()

    def reload(self):
        future = self.store.recent_metadata()
        def done(result):
            try:
                records = result.result()
            except Exception:
                GLib.idle_add(self.list_failed)
            else:
                GLib.idle_add(self.loaded, records)
        future.add_done_callback(done)

    def list_failed(self):
        if not self._closed:
            self.warning.set_visible(False)
            while (child := self.list.get_first_child()) is not None:
                self.list.remove(child)
            self.failed()
        return False

    def failed(self, message=None):
        if not self._closed:
            self._opening = False
            self.list.set_sensitive(True)
            self.status.set_text(message or '会話を読み込めませんでした。保存ファイルを確認してください。')
        return False

    def loaded(self, records):
        if self._closed:
            return False
        while (child := self.list.get_first_child()) is not None:
            self.list.remove(child)
        unreadable = getattr(records, 'unreadable_count', 0)
        warning = f'読み込めなかった会話が{unreadable}件あります。' if unreadable else ''
        self.warning.set_text(warning)
        self.warning.update_property([Gtk.AccessibleProperty.LABEL], [warning])
        self.warning.set_visible(bool(unreadable))
        if unreadable and hasattr(self.warning, 'announce'):
            self.warning.announce(warning, Gtk.AccessibleAnnouncementPriority.MEDIUM)
        self.status.set_text('開くだけではAIへ送信しません。' if records else
                             '表示できる会話はありません。' if unreadable else '保存した会話はまだありません。')
        for record in records:
            state = {'draft': '下書き', 'running': '回答途中で終了', 'answered': '回答済み'}.get(record['state'], '')
            date = datetime.fromtimestamp(record['updated']).strftime('%Y/%m/%d %H:%M')
            row = Adw.ActionRow(title=record['title'],
                                subtitle=f'{date} · {record["assistant"]} · {state}' + (' · 残す' if record['pinned'] else ''))
            row.set_use_markup(False)
            row.set_title_lines(1)
            row.set_subtitle_lines(2)
            row.set_activatable(True)
            row.connect('activated', lambda _, value=record: self.open(value))
            delete = Gtk.Button(icon_name='user-trash-symbolic', tooltip_text='この会話を削除',
                                valign=Gtk.Align.CENTER)
            delete.update_property([Gtk.AccessibleProperty.LABEL], [record['title'] + 'を削除'])
            delete.connect('clicked', lambda _, value=record: self.confirm_delete(value))
            row.add_suffix(delete)
            self.list.append(row)
        return False

    def open(self, record):
        if self._closed or self._opening:
            return
        self._opening = True
        self.list.set_sensitive(False)
        self.status.set_text('会話を開いています…')
        future = self.store.load(record['id'])
        def done(result):
            try:
                value = result.result()
            except Exception:
                GLib.idle_add(self.failed, 'この会話を開けませんでした。一覧を開き直してください。')
            else:
                GLib.idle_add(self.open_loaded, value)
        future.add_done_callback(done)

    def open_loaded(self, record):
        if self._closed:
            return False
        self._opening = False
        self.list.set_sensitive(True)
        try:
            self.open_record(record)
        except Exception:
            self.status.set_text('この会話を開けませんでした。保存した会話は残っています。')
        else:
            self.close()
        return False

    def confirm_delete(self, record):
        dialog = Adw.AlertDialog(heading='この会話を削除しますか？',
                                 body='保存した会話と下書きを削除します。開いているタブは保存しない会話になります。')
        dialog.add_response('cancel', '戻る')
        dialog.add_response('delete', '削除')
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        dialog.set_response_appearance('delete', Adw.ResponseAppearance.DESTRUCTIVE)
        def respond(_, response):
            if response != 'delete' or self._closed:
                return
            future = self.delete_record(record['id'])
            def done(result):
                try:
                    result.result()
                except Exception:
                    GLib.idle_add(self.failed, '削除を完了できませんでした。一覧を開き直して状態を確認してください。')
                else:
                    GLib.idle_add(lambda: self.reload() if not self._closed else None)
            future.add_done_callback(done)
        dialog.connect('response', respond)
        dialog.present(self.get_root())
