#!/usr/bin/env python3
"""Offline incremental rendering and lazy-history checks on a separate display."""
from concurrent.futures import Future
from pathlib import Path
import sys
from unittest.mock import Mock, patch
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from errand.ui import Application, GLib
from chat_foundation.core.markdown import blocks, inline
from chat_foundation.gtk.markdown_widget import MarkdownView, TableBlock
from chat_foundation.gtk.recent import RecentConversations

app = Application(isolated=True, smoke=True)
failures, ran = [], []


def check():
    ran.append(True)
    try:
        text = ('**変わらない文章**です。\n' * 200) + '\n最後の行'
        view = MarkdownView(text)
        with patch('chat_foundation.gtk.markdown_widget.inline',
                   wraps=inline) as parse:
            view.set_source(text + '1', immediate=True)
            assert parse.call_count <= 2, parse.call_count
        assert sum(map(len, view._inline_cache)) <= 65536
        assert len(view._inline_cache) <= 512
        original = view.get_first_child()
        with patch('chat_foundation.gtk.markdown_widget.render') as render:
            view.set_source(text + '1', immediate=True)
            render.assert_not_called()
        assert view.get_first_child() is original
        # Formatting across line and block boundaries must still be re-evaluated.
        for text in ('題名\n===', '```text\n**コード**\n```', '> **引用**\n> 続き', r'数式\[x^2\]'):
            view.set_source(text, immediate=True)
            fresh = MarkdownView(text)
            assert view.get_copy_text() == fresh.get_copy_text()
        source = '| A | B |\n| --- | --- |\n| one | **two** |\n'
        table = TableBlock(blocks(source)[0])
        initial = list(table.cells)
        table.update(blocks(source + '| three | four |')[0])
        assert table.cells[:4] == initial
        assert 'three\tfour' in table.get_copy_text()
        table.update(blocks(source.replace('**two**', 'changed'))[0])
        assert len(table.cells) == 4 and table.cells == initial
        assert table.get_copy_text() == 'A\tB\none\tchanged'
        table.update(blocks('| A |\n| ---: |\n| 1 |')[0])
        assert len(table.cells) == 2 and table.cells[1].get_xalign() == 1
        assert table.get_copy_text() == 'A\n1'
        # Metadata rows cannot hold or send bodies. Only selection requests a body.
        store = Mock()
        listing, body = Future(), Future()
        store.recent_metadata.return_value = listing
        store.load.return_value = body
        opened = Mock()
        dialog = RecentConversations(store, opened, Mock())
        record = {'id': 'a' * 32, 'title': '相談', 'updated': 1, 'assistant': 'Codex',
                  'state': 'answered', 'pinned': False}
        store.load.assert_not_called()
        dialog.present(app.window)
        dialog.loaded([record])
        dialog.open(record)
        store.load.assert_called_once_with(record['id'])
        opened.assert_not_called()
        full = {**record, 'messages': [{'text': '選んだ本文'}]}
        dialog.open_loaded(full)
        opened.assert_called_once_with(full)
        view = app.window.current
        view.event('models', {'models': [{'model': 'test', 'supportedReasoningEfforts': []}], 'default_model': 'test'})
        view.record['messages'] = [{'heading': 'あなた', 'text': '会話', 'markdown': False}]
        with patch.object(view, 'conversation_text', side_effect=AssertionError('full transcript copied')):
            view.update_model_controls()
        assert view.summary_button.get_sensitive()
        print('PASS: cached inline rendering, Markdown boundaries, stable table cells, TSV, lazy bodies and constant-time controls')
    except Exception as error:
        import traceback
        traceback.print_exc()
        failures.append(error)
    finally:
        app.quit()
    return False

app.connect('activate', lambda _: GLib.idle_add(check))
app.run([sys.argv[0]])
assert ran, 'performance smoke did not execute'
raise SystemExit(bool(failures))
