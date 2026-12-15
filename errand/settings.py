"""Local UI preferences; never changes Codex configuration or credentials."""
import json
from copy import deepcopy
from .shortcuts import ACTIONS
from .product import ERRAND
import os
from pathlib import Path
import tempfile

DEFAULTS = {'font-size': 10, 'codex-path': '', 'open-errand': '', 'shortcuts': {},
            'completion-notifications': True, 'save-conversations': True,
            'approval-reviewer': 'user', 'ai-provider': 'codex',
            'gemini-cli-path': '', 'gemini-mcp-config': '', 'gemini-approval-mode': 'default',
            'gemini-env-path': str(Path.home() / '.gemini/.env')}


def validate_path_text(value):
    if not isinstance(value, str) or '\x00' in value:
        raise ValueError('パスに表示できない文字が含まれています。')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError as error:
        raise ValueError('パスに表示できない文字が含まれています。') from error


def validate(values):
    result = deepcopy(DEFAULTS)
    result.update({key: values[key] for key in DEFAULTS if key in values})
    size = result['font-size']
    if isinstance(size, bool) or not isinstance(size, int) or not 8 <= size <= 28:
        raise ValueError('文字サイズは8〜28ptで指定してください。')
    if not isinstance(result['save-conversations'], bool):
        raise ValueError('会話の保存設定が正しくありません。')
    if not isinstance(result['completion-notifications'], bool):
        raise ValueError('作業完了通知の設定が正しくありません。')
    for key in ('codex-path', 'open-errand'):
        if not isinstance(result[key], str):
            raise ValueError('設定の形式が正しくありません。')
    for key in ('codex-path', 'gemini-env-path', 'gemini-cli-path', 'gemini-mcp-config'):
        validate_path_text(result[key])
    # Legacy text-only Gemini preferences now use the single CLI backend.
    if result['ai-provider'] == 'gemini':
        result['ai-provider'] = 'gemini-cli'
    if result['ai-provider'] not in ('codex', 'gemini-cli'):
        raise ValueError('AIの選択が正しくありません。')
    env_path = result['gemini-env-path']
    if not isinstance(env_path, str) or (env_path and not Path(env_path).is_absolute()):
        raise ValueError('Geminiのキー設定ファイルは絶対パスで指定してください。')
    for name in ('gemini-cli-path', 'gemini-mcp-config'):
        value = result[name]
        if not isinstance(value, str) or (value and not Path(value).is_absolute()):
            raise ValueError('Gemini CLIの設定は絶対パスで指定してください。')
    shortcuts = result['shortcuts']
    if (not isinstance(shortcuts, dict) or set(shortcuts) - set(ACTIONS)
            or any(not isinstance(value, str) for value in shortcuts.values())):
        raise ValueError('キーボード・ショートカットの設定が正しくありません。')
    result['shortcuts'] = dict(shortcuts)
    if result['approval-reviewer'] not in ('user', 'auto_review'):
        raise ValueError('承認方法の設定が正しくありません。')
    if result['gemini-approval-mode'] not in ('default', 'autoEdit', 'yolo'):
        raise ValueError('Geminiの承認方法の設定が正しくありません。')
    path = result['codex-path']
    if path and (not Path(path).is_absolute() or not Path(path).is_file() or not os.access(path, os.X_OK)):
        raise ValueError('Codexの実行可能なファイルを絶対パスで指定してください。')
    return result


class Settings:
    def __init__(self, path=None, isolated=False):
        self.gnome = None
        self.error = None
        self.values = deepcopy(DEFAULTS)
        self.isolated = isolated
        self.path = path or ERRAND.settings_path()
        if not isolated:
            try:
                data = json.loads(self.path.read_text())
                # Do not reject a stored path simply because Codex was moved.
                if not isinstance(data, dict):
                    raise ValueError('設定の形式が正しくありません。')
                saved_path = data.get('codex-path', '')
                validate_path_text(saved_path)
                self.values = validate({**data, 'codex-path': ''})
                self.values['codex-path'] = saved_path
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                self.error = f'設定を読み込めませんでした: {exc}'

    def get(self, key):
        if self.gnome and key in self.gnome.props.settings_schema.list_keys():
            if key == 'open-errand':
                entries = self.gnome.get_strv(key)
                return entries[0] if entries else ''
            return self.gnome.get_int(key) if key == 'font-size' else self.gnome.get_string(key)
        return deepcopy(self.values[key])

    def save(self, values):
        values = validate(values)
        self._store(values)

    def set_font_size(self, size):
        # Font changes must not reject or modify a previously stored Codex path.
        values = {key: self.get(key) for key in DEFAULTS}
        checked = validate({**values, 'font-size': size, 'codex-path': ''})
        checked['codex-path'] = values['codex-path']
        self._store(checked)

    def set_approval_reviewer(self, reviewer):
        values = {key: self.get(key) for key in DEFAULTS}
        checked = validate({**values, 'approval-reviewer': reviewer, 'codex-path': ''})
        checked['codex-path'] = values['codex-path']
        self._store(checked)

    def set_gemini_approval_mode(self, mode):
        values = {key: self.get(key) for key in DEFAULTS}
        checked = validate({**values, 'gemini-approval-mode': mode, 'codex-path': ''})
        checked['codex-path'] = values['codex-path']
        self._store(checked)

    def _store(self, values):
        if self.error:
            raise ValueError('読み込めなかった既存の設定を保護するため、保存できません。設定ファイルを確認してください。')
        if not self.isolated:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix='.settings-', dir=self.path.parent)
            try:
                with os.fdopen(descriptor, 'w') as stream:
                    json.dump(values, stream, ensure_ascii=False, indent=2)
                    stream.write('\n')
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
        self.values = values
        if self.gnome:
            self.gnome.delay()
            for key in self.gnome.props.settings_schema.list_keys():
                if key == 'open-errand':
                    self.gnome.set_strv(key, [values[key]] if values[key] else [])
                elif key == 'font-size':
                    self.gnome.set_int(key, values[key])
                elif key == 'codex-path':
                    self.gnome.set_string(key, values[key])
            self.gnome.apply()
