"""Tests for the shared transport base."""

import base64
import json
import logging

import pytest

from kombu.transport.base import Envelope, decode_envelope, topic_match
from kombu.utils.json import dumps as json_dumps


class test_decode_envelope:
    def test_text_body(self):
        data = json_dumps(
            {
                "body": "hello",
                "content-type": "text/plain",
                "content-encoding": "utf-8",
                "properties": {"delivery_mode": 2},
                "headers": {"lang": "py"},
            },
        ).encode()

        assert decode_envelope(data, "q") == Envelope(
            b"hello",
            "text/plain",
            "utf-8",
            {"delivery_mode": 2},
            {"lang": "py"},
        )

    def test_base64_body(self):
        data = json_dumps(
            {
                "body": base64.b64encode(b"\x00\xff").decode(),
                "content-type": "application/data",
                "content-encoding": "binary",
                "headers": {"body_encoding": "base64", "lang": "py"},
            },
        ).encode()

        envelope = decode_envelope(data, "q")

        assert envelope.body == b"\x00\xff"
        assert envelope.headers == {"lang": "py"}

    def test_structured_body_is_reserialized(self):
        data = json_dumps({"body": [1, 2], "content-type": "application/json"}).encode()

        assert decode_envelope(data, "q").body == b"[1, 2]"

    def test_binary_content_encoding_keeps_the_string_bytes(self):
        data = json_dumps({"body": "hello", "content-encoding": "binary"}).encode()

        assert decode_envelope(data, "q").body == b"hello"

    def test_payload_that_is_not_json(self):
        assert decode_envelope(b"not json at all", "q") == Envelope(
            b"not json at all",
            "application/data",
            "binary",
            {},
            {},
        )

    def test_json_that_is_not_an_object(self, caplog):
        with caplog.at_level(logging.ERROR, logger="kombu.transport.base"):
            envelope = decode_envelope(b"[1, 2, 3]", "myqueue")

        assert envelope == Envelope(b"[1, 2, 3]", "application/data", "binary", {}, {})
        assert "myqueue" in caplog.text
        assert "JSON list" in caplog.text

    def test_body_that_cannot_be_decoded(self, caplog):
        data = json_dumps({"body": "hello", "content-encoding": "no-such-codec"}).encode()

        with caplog.at_level(logging.ERROR, logger="kombu.transport.base"):
            envelope = decode_envelope(data, "myqueue")

        assert envelope == Envelope(data, "application/data", "binary", {}, {})
        assert "myqueue" in caplog.text

    @pytest.mark.parametrize(
        "field",
        [
            {"headers": [1]},
            {"headers": {"price": {"__type__": "money", "__value__": 1}}},
            {"properties": "x"},
            {"content-type": ["application/json"]},
            {"content-encoding": 8},
        ],
    )
    def test_a_field_of_the_wrong_type_leaves_raw_bytes_and_a_null_one_counts_as_unset(self, field):
        broken = json.dumps({"body": "{}", **field}).encode()
        null = json.dumps({"body": "{}", **dict.fromkeys(field)}).encode()

        assert decode_envelope(broken, "q") == Envelope(broken, "application/data", "binary", {}, {})
        assert decode_envelope(null, "q")._replace(content_type=None) == Envelope(b"{}", None, "utf-8", {}, {})

    def test_body_defaults_to_the_whole_payload(self):
        data = json_dumps({"content-type": "application/json"}).encode()

        assert decode_envelope(data, "q").body == data


class test_topic_match:
    def test_exact(self):
        assert topic_match("user.created", "user.created") is True

    def test_star(self):
        assert topic_match("user.created", "user.*") is True
        assert topic_match("user.profile.updated", "user.*") is False

    def test_hash(self):
        assert topic_match("user.profile.updated", "user.#") is True
        assert topic_match("user.created", "user.#") is True

    def test_no_match(self):
        assert topic_match("user.created", "order.*") is False

    def test_hash_alone_matches_every_key(self):
        assert topic_match("user.created", "#") is True
        assert topic_match("", "#") is True

    @pytest.mark.parametrize("pattern", ["#.#", "#.#.#", "a.#.#", "#.#.a"])
    def test_two_hashes_match_what_one_matches(self, pattern):
        assert topic_match("a", pattern) is True
        assert topic_match("a.b.a", pattern) is True

    def test_leading_hash_matches_zero_or_more_words(self):
        assert topic_match("created", "#.created") is True
        assert topic_match("user.created", "#.created") is True
        assert topic_match("a.b.created", "#.created") is True
        assert topic_match("a.b.deleted", "#.created") is False

    def test_hash_between_words_matches_zero_or_more_words(self):
        assert topic_match("user.created", "user.#.created") is True
        assert topic_match("user.profile.created", "user.#.created") is True
        assert topic_match("user.profile.created.late", "user.#.created") is False

    @pytest.mark.parametrize("key", ["a(b", "a+b", "a[b", "a|b", "a$b", "a.b?"])
    def test_a_metacharacter_in_the_pattern_is_literal(self, key):
        assert topic_match(key, key) is True

    def test_a_metacharacter_does_not_widen_the_pattern(self):
        assert topic_match("aab", "a+b") is False
        assert topic_match("ab", "a?b") is False

    def test_a_metacharacter_in_the_routing_key_still_matches_a_wildcard(self):
        assert topic_match("user.a(b", "user.*") is True
        assert topic_match("user.a(b.c", "user.#") is True
