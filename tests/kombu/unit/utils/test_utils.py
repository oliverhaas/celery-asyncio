import pytest

from kombu import version_info_t
from kombu.utils.compat import fileno
from kombu.utils.text import version_string_as_tuple


def test_dir():
    import kombu

    assert dir(kombu)


def test_every_name_in_all_is_importable():
    import kombu.utils

    for name in kombu.utils.__all__:
        assert getattr(kombu.utils, name, None) is not None, name


def test_reprkwargs_is_exported():
    from kombu.utils import reprkwargs

    assert reprkwargs({"a": 1}) == "a=1"


@pytest.mark.parametrize(
    "version,expected",
    [
        ("3", version_info_t(3, 0, 0, "", "")),
        ("3.3", version_info_t(3, 3, 0, "", "")),
        ("3.3.1", version_info_t(3, 3, 1, "", "")),
        ("3.3.1a3", version_info_t(3, 3, 1, "a3", "")),
        ("3.3.1.a3.40c32", version_info_t(3, 3, 1, "a3", "40c32")),
        ("3.3.1.a3.40c32.7", version_info_t(3, 3, 1, "a3", "40c32.7")),
        ("4.0.0+beta.2.6.g65c3daf", version_info_t(4, 0, 0, "", "")),
    ],
)
def test_version_string_as_tuple(version, expected):
    assert version_string_as_tuple(version) == expected


def test_fileno_of_none_is_a_value_error():
    with pytest.raises(ValueError, match="None"):
        fileno(None)
