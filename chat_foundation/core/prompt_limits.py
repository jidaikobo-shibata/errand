"""Limits shared by the conversation editor and saved prompts."""
import re

MAX_PROMPT_CHARACTERS = 100_000
MAX_PROMPT_LINES = 2_000
PROMPT_LIMIT_MESSAGE = '依頼文は10万文字・2,000行まで入力できます。'


def fits_prompt(text):
    return (len(text) <= MAX_PROMPT_CHARACTERS
            and len(re.findall(r'\r\n|[\r\n\u2029]', text)) < MAX_PROMPT_LINES)
