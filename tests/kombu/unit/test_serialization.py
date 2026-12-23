from base64 import b64decode

import pytest

from kombu.exceptions import ContentDisallowed, DecodeError, EncodeError
from kombu.serialization import (
    SerializerNotInstalled,
    disable_insecure_serializers,
    dumps,
    enable_insecure_serializers,
    loads,
    pickle,
    pickle_protocol,
    prepare_accept_content,
    raw_encode,
    register,
    register_msgpack,
    register_pickle,
    register_yaml,
    registry,
    unregister,
)
from kombu.utils.encoding import str_to_bytes

# For content_encoding tests
unicode_string = "abcdé\u8463"
unicode_string_as_utf8 = unicode_string.encode("utf-8")
latin_string = "abcdé"
latin_string_as_latin1 = latin_string.encode("latin-1")
latin_string_as_utf8 = latin_string.encode("utf-8")


# For serialization tests
py_data = {
    "string": "The quick brown fox jumps over the lazy dog",
    "int": 10,
    "float": 3.14159265,
    "unicode": "Thé quick brown fox jumps over thé lazy dog",
    "list": ["george", "jerry", "elaine", "cosmo"],
}

# JSON serialization tests
json_data = """\
{"int": 10, "float": 3.1415926500000002, \
"list": ["george", "jerry", "elaine", "cosmo"], \
"string": "The quick brown fox jumps over the lazy \
dog", "unicode": "Th\\u00e9 quick brown fox jumps over \
th\\u00e9 lazy dog"}\
"""

# Pickle serialization tests
pickle_data = pickle.dumps(py_data, protocol=pickle_protocol)

# YAML serialization tests
yaml_data = """\
float: 3.1415926500000002
int: 10
list: [george, jerry, elaine, cosmo]
string: The quick brown fox jumps over the lazy dog
unicode: "Th\\xE9 quick brown fox jumps over th\\xE9 lazy dog"
"""


msgpack_py_data = dict(py_data)
msgpack_py_data["unicode"] = "Th quick brown fox jumps over th lazy dog"
# Unicode chars are lost in transmit :(
msgpack_data = b64decode(
    str_to_bytes("""\
haNpbnQKpWZsb2F0y0AJIftTyNTxpGxpc3SUpmdlb3JnZaVqZXJyeaZlbGFpbmWlY29zbW+mc3Rya\
W5n2gArVGhlIHF1aWNrIGJyb3duIGZveCBqdW1wcyBvdmVyIHRoZSBsYXp5IGRvZ6d1bmljb2Rl2g\
ApVGggcXVpY2sgYnJvd24gZm94IGp1bXBzIG92ZXIgdGggbGF6eSBkb2c=\
"""),
)


registry.register("testS", lambda s: s, lambda s: "decoded", "application/testS", "utf-8")


@pytest.fixture
def restore_disabled_content_types():
    disabled = registry._disabled_content_types
    saved = set(disabled)
    yield disabled
    disabled.clear()
    disabled.update(saved)


@pytest.fixture
def insecure_serializers(restore_disabled_content_types):
    """Enable pickle, yaml and msgpack, which kombu disables by default.

    Other tests in the same process may have disabled them again, so a test
    that loads one of them cannot rely on the order tests run in.
    """
    enable_insecure_serializers(["pickle", "yaml", "msgpack"])


class test_Serialization:
    def test_disable(self):
        disabled = registry._disabled_content_types
        try:
            registry.disable("testS")
            assert "application/testS" in disabled
            disabled.clear()

            registry.disable("application/testS")
            assert "application/testS" in disabled
        finally:
            disabled.clear()

    def test_enable(self):
        registry._disabled_content_types.add("application/json")
        registry.enable("json")
        assert "application/json" not in registry._disabled_content_types
        registry._disabled_content_types.add("application/json")
        registry.enable("application/json")
        assert "application/json" not in registry._disabled_content_types

    def test_loads_when_disabled(self):
        disabled = registry._disabled_content_types
        try:
            registry.disable("testS")

            with pytest.raises(SerializerNotInstalled):
                loads("xxd", "application/testS", "utf-8", force=False)

            ret = loads("xxd", "application/testS", "utf-8", force=True)
            assert ret == "decoded"
        finally:
            disabled.clear()

    def test_loads_when_data_is_None(self):
        assert loads(None, "application/testS", "utf-8") is None

    def test_content_type_decoding(self):
        assert loads(unicode_string_as_utf8, content_type="plain/text", content_encoding="utf-8") == unicode_string
        assert (
            loads(latin_string_as_latin1, content_type="application/data", content_encoding="latin-1") == latin_string
        )

    def test_content_type_binary(self):
        assert isinstance(
            loads(unicode_string_as_utf8, content_type="application/data", content_encoding="binary"),
            bytes,
        )

        assert (
            loads(unicode_string_as_utf8, content_type="application/data", content_encoding="binary")
            == unicode_string_as_utf8
        )

    def test_content_type_encoding(self):
        # Using the 'raw' serializer
        assert dumps(unicode_string, serializer="raw")[-1] == unicode_string_as_utf8
        assert dumps(latin_string, serializer="raw")[-1] == latin_string_as_utf8
        # And again w/o a specific serializer to check the
        # code where we force unicode objects into a string.
        assert dumps(unicode_string)[-1] == unicode_string_as_utf8
        assert dumps(latin_string)[-1] == latin_string_as_utf8

    def test_enable_insecure_serializers(self, restore_disabled_content_types):
        disabled = restore_disabled_content_types
        insecure = {"application/x-python-serialize", "application/x-yaml", "application/x-msgpack"}

        disable_insecure_serializers()
        assert insecure <= disabled

        enable_insecure_serializers()
        assert not insecure & disabled

        disable_insecure_serializers()
        enable_insecure_serializers(["msgpack"])
        assert "application/x-msgpack" not in disabled
        assert "application/x-python-serialize" in disabled

    def test_enable_insecure_serializers_unknown_name(self, restore_disabled_content_types):
        with pytest.raises(SerializerNotInstalled, match="nosuchserializer"):
            enable_insecure_serializers(["nosuchserializer"])

    def test_disable_insecure_serializers(self, restore_disabled_content_types):
        disabled = restore_disabled_content_types

        disable_insecure_serializers(allowed=["pickle"])
        assert "application/json" in disabled
        assert "application/x-yaml" in disabled
        assert "application/x-python-serialize" not in disabled

        disable_insecure_serializers(allowed=None)
        assert "application/x-python-serialize" in disabled

    def test_disable_insecure_serializers_unknown_name_changes_nothing(self, restore_disabled_content_types):
        before = set(restore_disabled_content_types)
        with pytest.raises(SerializerNotInstalled, match="nosuchserializer"):
            disable_insecure_serializers(allowed=["json", "nosuchserializer"])
        assert restore_disabled_content_types == before

    def test_reraises_EncodeError(self):
        with pytest.raises(EncodeError):
            dumps([object()], serializer="json")

    def test_reraises_DecodeError(self):
        with pytest.raises(DecodeError):
            loads(object(), content_type="application/json", content_encoding="utf-8")

    def test_json_loads(self):
        assert loads(json_data, content_type="application/json", content_encoding="utf-8") == py_data

    def test_json_dumps(self):
        a = loads(
            dumps(py_data, serializer="json")[-1],
            content_type="application/json",
            content_encoding="utf-8",
        )
        b = loads(
            json_data,
            content_type="application/json",
            content_encoding="utf-8",
        )
        assert a == b

    def test_msgpack_loads(self, insecure_serializers):
        pytest.importorskip("msgpack")
        register_msgpack()
        res = loads(msgpack_data, content_type="application/x-msgpack", content_encoding="binary")
        assert res == msgpack_py_data

    def test_msgpack_dumps(self, insecure_serializers):
        pytest.importorskip("msgpack")
        register_msgpack()
        a = loads(
            dumps(msgpack_py_data, serializer="msgpack")[-1],
            content_type="application/x-msgpack",
            content_encoding="binary",
        )
        b = loads(
            msgpack_data,
            content_type="application/x-msgpack",
            content_encoding="binary",
        )
        assert a == b

    def test_yaml_loads(self, insecure_serializers):
        pytest.importorskip("yaml")
        register_yaml()
        assert loads(yaml_data, content_type="application/x-yaml", content_encoding="utf-8") == py_data

    @pytest.mark.parametrize("buffer_type", [bytearray, memoryview])
    @pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
    def test_yaml_loads__buffer(self, insecure_serializers, buffer_type, encoding):
        pytest.importorskip("yaml")
        register_yaml()
        data = buffer_type(yaml_data.encode(encoding))
        assert loads(data, content_type="application/x-yaml", content_encoding=encoding) == py_data

    def test_yaml_dumps(self, insecure_serializers):
        pytest.importorskip("yaml")
        register_yaml()
        a = loads(
            dumps(py_data, serializer="yaml")[-1],
            content_type="application/x-yaml",
            content_encoding="utf-8",
        )
        b = loads(
            yaml_data,
            content_type="application/x-yaml",
            content_encoding="utf-8",
        )
        assert a == b

    def test_pickle_loads(self, insecure_serializers):
        assert loads(pickle_data, content_type="application/x-python-serialize", content_encoding="binary") == py_data

    def test_pickle_dumps(self, insecure_serializers):
        a = (pickle.loads(pickle_data),)
        b = (pickle.loads(dumps(py_data, serializer="pickle")[-1]),)
        assert a == b

    def test_register_without_encoder_or_decoder(self):
        register("noop", None, None, "application/noop")
        try:
            assert registry.name_to_type["noop"] == "application/noop"
            assert registry.type_to_name["application/noop"] == "noop"
            assert "noop" not in registry._encoders
            assert "application/noop" not in registry._decoders
        finally:
            unregister("noop")

    def test_unregister(self):
        with pytest.raises(SerializerNotInstalled):
            unregister("nonexisting")
        dumps("foo", serializer="pickle")
        unregister("pickle")
        with pytest.raises(SerializerNotInstalled):
            dumps("foo", serializer="pickle")
        register_pickle()

    def test_set_default_serializer_missing(self):
        with pytest.raises(SerializerNotInstalled):
            registry._set_default_serializer("nonexisting")

    def test_dumps_missing(self):
        with pytest.raises(SerializerNotInstalled):
            dumps("foo", serializer="nonexisting")

    def test_dumps__no_serializer(self):
        ctyp, cenc, data = dumps(str_to_bytes("foo"))
        assert ctyp == "application/data"
        assert cenc == "binary"

    def test_loads__trusted_content(self):
        assert loads("tainted", "application/data", "binary", accept=[]) == "tainted"
        assert loads("tainted", "application/text", "utf-8", accept=[]) == "tainted"

    @pytest.mark.parametrize("accept", [None, ["json"]])
    @pytest.mark.parametrize("content_type", ["application/json; charset=utf-8", b"application/json;charset=utf-8"])
    def test_loads__content_type_with_a_parameter(self, content_type, accept):
        assert loads(b'{"a": 1}', content_type, None, accept=accept) == {"a": 1}

    @pytest.mark.parametrize("accept", [None, ["json"]])
    def test_loads__a_parameter_does_not_get_a_disabled_type_through(self, restore_disabled_content_types, accept):
        disable_insecure_serializers()
        with pytest.raises(ContentDisallowed):
            loads(pickle.dumps(1), "application/x-python-serialize; a=b", "binary", accept=accept)

    def test_loads__not_accepted(self):
        with pytest.raises(ContentDisallowed):
            loads("tainted", "application/x-evil", "binary", accept=[])
        with pytest.raises(ContentDisallowed):
            loads("tainted", "application/x-evil", "binary", accept=["application/x-json"])
        assert loads("tainted", "application/x-doomsday", "binary", accept=["application/x-doomsday"])

    def test_raw_encode(self):
        assert raw_encode(b"foo") == (
            "application/data",
            "binary",
            b"foo",
        )

    def test_loads__accept_by_serializer_name(self):
        content_type, content_encoding, data = dumps(py_data, serializer="json")
        assert loads(data, content_type, content_encoding, accept=["json"]) == py_data
        assert loads(data, content_type, content_encoding, accept=["application/json"]) == py_data

    def test_loads__accept_by_serializer_name_still_refuses_other_types(self):
        content_type, content_encoding, data = dumps(py_data, serializer="json")
        with pytest.raises(ContentDisallowed):
            loads(data, content_type, content_encoding, accept=["pickle"])

    def test_loads__accept_with_unknown_serializer_name(self):
        with pytest.raises(SerializerNotInstalled, match="nosuchserializer"):
            loads("{}", "application/json", "utf-8", accept=["nosuchserializer"])

    def test_prepare_accept_content(self):
        assert {"application/json"} == prepare_accept_content(["json"])
        assert {"application/json"} == prepare_accept_content(["application/json"])

    def test_prepare_accept_content_bad_serializer(self):
        with pytest.raises(SerializerNotInstalled):
            prepare_accept_content(["bad_serializer"])
