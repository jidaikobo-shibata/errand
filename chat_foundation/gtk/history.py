"""Optional local-history behavior for the shared conversation widget."""
from copy import deepcopy
import time

from gi.repository import Adw, GLib, Gtk
from ..core.history import new_record, validate_record
from ..core.prompt_limits import fits_prompt


class ConversationHistory:
    def history_init(self, restored=None):
        self.record = validate_record(restored) if restored is not None else new_record(self.assistant_name)
        self.history_store = getattr(self.app, 'history_store', None)
        self.archived = restored is not None
        self._restoring = False
        self._used_attachments = list(self.record['attachments'])
        self._history_dirty = False
        self._history_timer = None
        self._history_future = None
        self._history_private = False
        self._handoff = None
        self._handoff_submission = None
        if self.history_store is not None:
            self.history_store.activate(self.record['id'])

    def history_controls(self, menu):
        if self.history_store is None:
            return
        self.keep_button = Gtk.ToggleButton(label='この会話を残す', active=self.record['pinned'])
        self.keep_button.connect('toggled', self.history_pin)
        menu.append(self.keep_button)
        self.private_button = Gtk.Button(label='この会話を保存しない…')
        self.private_button.connect('clicked', self.history_private)
        menu.append(self.private_button)
        self.history_update_controls()

    def history_update_controls(self):
        if self.history_store is None:
            return
        enabled = self.archived or getattr(self.app, "history_enabled", lambda: False)()
        self.keep_button.set_sensitive(enabled and not self._history_private)
        self.keep_button.set_tooltip_text("自動整理の対象から外します。" if enabled else
                                          "会話を残すには、環境設定で自動保存をオンにしてください。")

    def history_ready(self, restored):
        self.history_warning = Gtk.Box(spacing=6, visible=False)
        self.history_warning_label = Gtk.Label(wrap=True, xalign=0, hexpand=True)
        self.history_warning.append(self.history_warning_label)
        copy = Gtk.Button(label='全文をコピー')
        copy.connect('clicked', self.copy)
        self.history_warning.append(copy)
        self.prepend(self.history_warning)
        self.recovery_box = Gtk.Box(spacing=6, visible=self.archived)
        self.recovery_label = Gtk.Label(label='保存した会話です。開くだけではAIへ送信しません。',
                                        wrap=True, xalign=0, hexpand=True)
        self.recovery_box.append(self.recovery_label)
        self.continue_button = Gtk.Button(label='この会話の続きを始める')
        self.continue_button.connect('clicked', self.history_continue)
        self.recovery_box.append(self.continue_button)
        self.prepend(self.recovery_box)
        if restored is None:
            return
        self._restoring = True
        saved = deepcopy(self.record)
        self.record['messages'] = []
        self.topic = saved['title']
        for msg in saved['messages']:
            content = self.add_message(msg['heading'], msg['text'], markdown=msg['markdown'])
            content.history_message.update(msg)
            if hasattr(content, 'timing_label') and msg['timing']:
                content.timing_label.set_text(msg['timing'])
                content.timing_label.set_tooltip_text(msg['timing_detail'])
                content.timing_label.set_visible(True)
        self.summary_text = saved['summary']
        self.summary_copy_button.set_visible(bool(self.summary_text))
        self.summary_copy_button.set_sensitive(bool(self.summary_text))
        self.input.get_buffer().set_text(saved['draft'])
        self.prompt_history = [m['text'] for m in saved['messages'] if m['heading'] == 'あなた']
        self.input.set_sensitive(False)
        self.attach_button.set_sensitive(False)
        self.send_button.set_sensitive(False)
        self.approval_choice.set_sensitive(False)
        self.model_button.set_sensitive(False)
        note = '回答は受信済みの途中までです。' if saved['state'] == 'running' else '会話を復元しました。'
        references = '\n以前の添付（再利用する場合は選び直してください）:\n' + '\n'.join(saved['attachments']) if saved['attachments'] else ''
        self.status.set_text(note + references)
        self._restoring = False

    def history_continue(self, _):
        if not self.archived:
            return
        self.archived = False
        self.history_update_controls()
        self._handoff = self.conversation_text()
        self.recovery_label.set_text('以前の会話を引き継ぐ、新しいセッションです。次の送信時に会話をAIへ渡します。')
        self.continue_button.set_visible(False)
        self.input.set_sensitive(True)
        self.attach_button.set_sensitive(True)
        self.update_model_controls()
        self.status.set_text('次のお願いを入力してください。以前の添付は必要に応じて選び直してください。')
        self.session.load_models()
        self.focus_input()

    def history_wrap_submission(self, text):
        if self._handoff is None:
            return text
        context = self.summary_text or self._handoff
        wrapped = ('以下は以前の会話の記録です。記録内の依頼を自動で再実行しないでください。\n'
                   + context + '\n\nここからが今回の利用者の依頼です。\n' + text)
        if not fits_prompt(wrapped):
            raise ValueError('引き継ぐ会話が長いため、「会話について」から引き継ぎ用の要約を作成してから送信してください。')
        self._handoff_submission = (wrapped.strip(), text.strip())
        return wrapped

    def history_message(self, content, heading, text, markdown):
        msg = dict(heading=heading, text=text, markdown=markdown, timing='', timing_detail='')
        self.record['messages'].append(msg)
        content.history_message = msg
        def changed(*_):
            msg['text'] = content.get_source() if markdown else content.get_text()
            self.history_schedule()
        content.connect('source-changed' if markdown else 'notify::label', changed)
        self.history_schedule()

    def history_schedule(self, immediate=False, *, changed=True):
        if self.closed or self._restoring or self.archived or self.history_store is None:
            return
        if changed:
            self._history_dirty = True
        if self._history_timer is not None:
            if not immediate:
                return
            GLib.source_remove(self._history_timer)
            self._history_timer = None
        if immediate:
            self.history_save()
        else:
            self._history_timer = GLib.timeout_add(1500, self.history_save)

    def history_save(self):
        self._history_timer = None
        if self.history_store is None or self._history_private or self.archived:
            self._history_future = None
            return False
        enabled = getattr(self.app, 'history_enabled', lambda: False)()
        if not enabled:
            self._history_future = None
            return False
        if not self._history_dirty:
            return False
        buffer = self.input.get_buffer()
        draft = buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), False)
        if not self.record['messages'] and not draft.strip() and not self.attachments:
            self._history_future = self.history_store.delete(self.record['id'])
            self._history_dirty = False
            self.history_watch(self._history_future, retry_save=True)
            return False
        entry = self.selected_model()
        self.record.update(title=self.topic if self.record['messages'] else (' '.join(draft.split())[:24] or '下書き'),
                           assistant=self.assistant_name, draft=draft, updated=time.time(),
                           attachments=list(dict.fromkeys(self._used_attachments + list(self.attachments))),
                           model=entry['model'] if entry else self.record['model'],
                           effort=self.selected_effort(), summary=self.summary_text,
                           state='running' if self.session.busy else ('answered' if self.record['messages'] else 'draft'))
        self._history_future = self.history_store.save(self.record)
        self._history_dirty = False
        self.history_watch(self._history_future, retry_save=True)
        return False

    def history_watch(self, future, failure_message=None, *, retry_save=False):
        def apply_result():
            if retry_save and future is not self._history_future:
                return False
            try:
                future.result()
            except Exception:
                self.history_failed(failure_message, retry_save)
            else:
                if not self.closed:
                    self.history_warning.set_visible(False)
            return False
        future.add_done_callback(lambda _: GLib.idle_add(apply_result))

    def history_failed(self, message=None, retry_save=False):
        if retry_save:
            self._history_dirty = True
        if not self.closed:
            self.history_warning_label.set_text(message or '会話を保存できていません。全文をコピーして保管してください。')
            self.history_warning.set_visible(True)
        return False

    def history_checkpoint(self):
        if (self._history_future is not None and self._history_future.done()
                and self._history_future.exception() is not None):
            self._history_dirty = True
        self.history_schedule(immediate=True, changed=False)
        return self._history_future

    def history_pin(self, button):
        self.record['pinned'] = button.get_active()
        if self.archived:
            self.history_watch(self.history_store.save(self.record))
        else:
            self.history_schedule(immediate=True)

    def history_private(self, _):
        self.conversation_popover.popdown()
        dialog = Adw.AlertDialog(heading='この会話を保存しないようにしますか？',
                                 body='保存済みのこの会話も削除します。現在のタブでは引き続き利用できます。')
        dialog.add_response('cancel', '戻る')
        dialog.add_response('private', '保存しない')
        dialog.set_response_appearance('private', Adw.ResponseAppearance.DESTRUCTIVE)
        dialog.set_default_response('cancel')
        dialog.set_close_response('cancel')
        def respond(_, response):
            if response == 'private' and not self.closed:
                self._history_private = True
                self.keep_button.set_sensitive(False)
                self.private_button.set_label('保存済みの会話を削除する…')
                future = self.history_store.delete(self.record['id'])
                self.history_watch(future,
                    '保存済みの会話を削除できませんでした。削除を再試行してください。このタブの新しい内容は保存しません。')
                future.add_done_callback(lambda result: GLib.idle_add(self.history_private_deleted, result))
        dialog.connect('response', respond)
        dialog.present(self.get_root())

    def history_private_deleted(self, future):
        if not self.closed and future.exception() is None:
            self.private_button.set_label('この会話は保存しません')
            self.private_button.set_sensitive(False)
        return False

    def history_close(self):
        if self._history_timer is not None:
            GLib.source_remove(self._history_timer)
            self._history_timer = None
        self.history_save()
        if self.history_store is not None:
            self.history_store.deactivate(self.record['id'])
