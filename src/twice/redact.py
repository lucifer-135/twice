"""Removes AWS account details from everything that Twice saves."""

import re

ARN = re.compile(r"arn:aws[a-z-]*:[^\s\"'<>,)\]}]+")
ACCOUNT_ID = re.compile(r"(?<!\d)\d{12}(?!\d)")


def redact_text(text: str) -> str:
    return ACCOUNT_ID.sub("<account>", ARN.sub("<arn>", text))


def redact_strings(document: object) -> object:
    """Redact every text inside a JSON document.

    Numbers stay: "<account>" in place of a bare number would not be valid JSON.
    """
    if isinstance(document, str):
        return redact_text(document)
    if isinstance(document, dict):
        return {
            redact_text(name): redact_strings(value) for name, value in document.items()
        }
    if isinstance(document, list | tuple):
        return [redact_strings(value) for value in document]
    return document
