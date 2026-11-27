"""Replacing secret values in the files an export bundle holds."""

import pytest

from pro_e2e.campaign.domain.redaction import (
    SecretMarker,
    redact,
    redaction_markers,
)

TOKEN = "C1token"
LONGER_TOKEN = "C1token-and-more"
TOKEN_MARKER = SecretMarker(b"C1token", b"<REDACTED:contract_token>")
KEY_MARKER = SecretMarker(b"L1key", b"<REDACTED:landscape_registration_key>")


class TestRedactionMarkers:
    def test_one_marker_per_set_value(self):
        markers = redaction_markers({"contract_token": TOKEN})

        assert markers == (TOKEN_MARKER,)

    def test_a_shared_value_names_every_option(self):
        markers = redaction_markers(
            {"contract_token_staging": TOKEN, "contract_token": TOKEN}
        )

        assert markers == (
            SecretMarker(
                b"C1token",
                b"<REDACTED:contract_token,contract_token_staging>",
            ),
        )

    def test_an_empty_value_has_no_marker(self):
        # Replacing "" would put a marker between every byte.
        markers = redaction_markers({"contract_token": ""})

        assert markers == ()

    def test_longer_values_come_first(self):
        markers = redaction_markers(
            {"contract_token": TOKEN, "contract_token_legacy": LONGER_TOKEN}
        )

        assert markers == (
            SecretMarker(
                b"C1token-and-more", b"<REDACTED:contract_token_legacy>"
            ),
            TOKEN_MARKER,
        )


class TestRedact:
    @pytest.mark.parametrize(
        "data, expected",
        [
            pytest.param(b"no secrets here", b"no secrets here", id="absent"),
            pytest.param(
                b"attach C1token",
                b"attach <REDACTED:contract_token>",
                id="once",
            ),
            pytest.param(
                b"C1token then C1token",
                b"<REDACTED:contract_token> then <REDACTED:contract_token>",
                id="every-occurrence",
            ),
            pytest.param(
                b"\xff C1token \xfe",
                b"\xff <REDACTED:contract_token> \xfe",
                id="not-utf8",
            ),
        ],
    )
    def test_replaces_the_value(self, data, expected):
        assert redact(data, (TOKEN_MARKER,)) == expected

    def test_every_secret_is_replaced(self):
        redacted = redact(b"C1token L1key", (TOKEN_MARKER, KEY_MARKER))

        assert redacted == (
            b"<REDACTED:contract_token> <REDACTED:landscape_registration_key>"
        )

    def test_a_value_that_contains_another_is_replaced_whole(self):
        markers = redaction_markers(
            {"contract_token": TOKEN, "contract_token_legacy": LONGER_TOKEN}
        )

        redacted = redact(b"C1token-and-more", markers)

        assert redacted == b"<REDACTED:contract_token_legacy>"
