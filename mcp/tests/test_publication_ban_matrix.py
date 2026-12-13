"""Publication-ban detector matrix (F55 regression)."""

from __future__ import annotations

import pytest

from nyaya.sanitize import check_publication_ban

BLOCKED = [
    "The matter was heard in camera and the record shall not be published.",
    "The trial was conducted in-camera; the record shall not be disclosed.",
    "The report is in a sealed cover and shall not be opened.",
    "The record be kept in a sealed cover and shall not be published.",
    "The proceedings were held in camera and shall not be released.",
    "Strictly in-camera proceedings; non-publication is directed.",
    "The name of the victim shall not be disclosed under section 228A IPC.",
    # PDF line wrapping inside a phrase must not defeat the detectors (F3).
    "The report be kept in a sealed\ncover and shall not be published.",
    "The documents are kept in a sealed\ncover; the same\nshall not be opened.",
    "The trial was conducted in\ncamera; the record shall not be disclosed.",
    "The name of the victim shall not be\ndisclosed under section 228A IPC.",
    "The report be kept in a sealed cover and\nshall not be opened by anyone.",
]

ALLOWED = [
    "The Court considered whether proceedings may be held in camera in principle.",
    "The appellant argued that the expression sealed cover appears in the rules.",
    "This judgment discusses Article 21 and the right to privacy.",
    "The matter was heard in camera, but the order does not prohibit publication.",
]


@pytest.mark.parametrize("text", BLOCKED)
def test_operative_suppression_phrasings_are_blocked(text: str) -> None:
    assert check_publication_ban(text).blocked is True


@pytest.mark.parametrize("text", ALLOWED)
def test_doctrinal_references_are_not_blocked(text: str) -> None:
    assert check_publication_ban(text).blocked is False
