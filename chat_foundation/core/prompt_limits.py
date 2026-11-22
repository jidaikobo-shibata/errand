"""Limits shared by the conversation editor and saved prompts."""
import re

MAX_PROMPT_CHARACTERS = 100_000
MAX_PROMPT_LINES = 2_000
MAX_PROMPT_LINE_CHARACTERS = 4_096
PROMPT_LIMIT_MESSAGE = '依頼文は合計10万文字・2,000行、1行あたり4,096文字まで入力できます。'


def prompt_lines(text):
    # Pango displays U+2028 as a line break within a GTK paragraph.
    return re.split(r'\r\n|[\r\n\u2028\u2029]', text)


def fits_prompt(text):
    if len(text) > MAX_PROMPT_CHARACTERS:
        return False
    lines = prompt_lines(text)
    return (len(lines) <= MAX_PROMPT_LINES
            and all(len(line) <= MAX_PROMPT_LINE_CHARACTERS for line in lines))
