"""Conservative external-number normalization; short extension codes stay intact."""
import re


def normalize_dial_number(value: str, source_number: str = '') -> str:
    text = str(value or '').strip()
    if not re.fullmatch(r'[+0-9().\s-]+', text):
        return text  # validation at the caller rejects unsupported URI/control syntax
    number = re.sub(r'[().\s-]', '', text)
    if re.fullmatch(r'\+[1-9][0-9]{7,14}', number):
        return number
    if str(source_number).startswith('+1'):
        if re.fullmatch(r'[2-9][0-9]{2}[2-9][0-9]{6}', number):
            return '+1' + number
        if re.fullmatch(r'1[2-9][0-9]{2}[2-9][0-9]{6}', number):
            return '+' + number
    return number
