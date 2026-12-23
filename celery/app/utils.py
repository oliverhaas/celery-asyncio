# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""App utilities: Compat settings, bug-report tool, pickling apps."""

import os
import platform as _platform
import re
import ssl
import warnings
from collections import namedtuple
from collections.abc import Mapping
from copy import deepcopy
from types import ModuleType
from urllib.parse import urlsplit

from kombu.utils.url import _NEXT_URL, as_url, maybe_sanitize_url, safequote, url_to_parts

from celery.exceptions import CeleryWarning, ImproperlyConfigured
from celery.platforms import pyimplementation
from celery.utils.collections import ConfigurationView
from celery.utils.imports import import_from_cwd, qualname, symbol_by_name
from celery.utils.text import pretty

from .defaults import (
    _OLD_DEFAULTS,
    _OLD_SETTING_KEYS,
    _TO_NEW_KEY,
    _TO_OLD_KEY,
    DEFAULTS,
    REMOVED_SETTINGS,
    SETTING_KEYS,
    find,
)

__all__ = (
    "Settings",
    "appstr",
    "bugreport",
    "filter_hidden_settings",
    "find_app",
)

#: Format used to generate bug-report information.
BUGREPORT_INFO = """
software -> celery:{celery_v} kombu:{kombu_v} py:{py_v}
platform -> system:{system} arch:{arch}
            kernel version:{kernel_version} imp:{py_i}
loader   -> {loader}
settings -> transport:{transport} results:{results}

{human_settings}
"""

HIDDEN_SETTINGS = re.compile(
    "API|TOKEN|KEY|SECRET|PASS|PROFANITIES_LIST|SIGNATURE|DATABASE|BEAT_DBURI",
    re.IGNORECASE,
)

E_MIX_OLD_INTO_NEW = """

Cannot mix new and old setting keys, please rename the
following settings to the new format:

{renames}

"""

E_MIX_NEW_INTO_OLD = """

Cannot mix new setting names with old setting names, please
rename the following settings to use the old format:

{renames}

Or change all of the settings to use the new format :)

"""

FMT_REPLACE_SETTING = "{replace:<36} -> {with_}"

W_REMOVED_SETTINGS = """\
celery-asyncio does not have these settings of Celery, they do nothing:

{settings}

See "Removed settings" in the migration guide."""

E_SEVERAL_BROKERS = """\
`broker_use_ssl`, `broker_user`, `broker_password` and the like cannot be used with several broker URLs. \
Write the login and the TLS into each URL, such as `amqps://user:password@host/vhost`.\
"""

E_TLS_NOT_SUPPORTED = """\
`broker_use_ssl` works for RabbitMQ, Redis and Valkey, not for {url}\
"""

E_TLS_OPTIONS = """\
`broker_use_ssl` has options that the connection to RabbitMQ cannot use: {options}. \
Remove them, or set `broker_use_ssl` to an `ssl.SSLContext` that has them.\
"""

E_TLS_SERVER_HOSTNAME = """\
`broker_use_ssl` cannot set `server_hostname` for RabbitMQ, where the certificate has to be for the host in the URL. \
Remove it, and use the name in the certificate as the host in `broker_url`.\
"""

E_TLS_CONTEXT = """\
`broker_use_ssl` can be an `ssl.SSLContext` only for RabbitMQ. \
For Redis and Valkey set a dict, such as `{'ssl_ca_certs': '/path/to/ca.pem'}`.\
"""

E_LOGIN_METHOD = """\
`broker_login_method` has to be PLAIN or EXTERNAL, not {method}. \
Remove it to log in with the user and the password in `broker_url = '{url}'`.\
"""

#: How the URL asks for TLS.
TLS_SCHEMES = {"amqp": "amqps", "redis": "rediss", "valkey": "valkeys"}

#: How ``result_backend`` starts, where that is not the prefix of the removed settings of the backend.
_REMOVED_BACKENDS = {"database": ("db", "database"), "gcs": "gs"}

#: The options in ``broker_use_ssl`` that ``kombu.transport.amqp`` knows.
AMQP_TLS_OPTIONS = {"ca_certs", "cafile", "capath", "cadata", "certfile", "keyfile", "cert_reqs"}


def appstr(app):
    """String used in __repr__ etc, to id app instances."""
    return f"{app.main or '__main__'} at {id(app):#x}"


class Settings(ConfigurationView):
    """Celery settings object.

    .. seealso:

        :ref:`configuration` for a full list of configuration keys.

    """

    def __init__(self, *args, deprecated_settings=None, **kwargs):
        super().__init__(*args, **kwargs)

        self.deprecated_settings = deprecated_settings

    def copy(self):
        self.finalize()
        return super().copy()

    __copy__ = copy

    @property
    def broker_read_url(self):
        return os.environ.get("CELERY_BROKER_READ_URL") or self.get("broker_read_url") or self.broker_url

    @property
    def broker_write_url(self):
        return os.environ.get("CELERY_BROKER_WRITE_URL") or self.get("broker_write_url") or self.broker_url

    @property
    def broker_url(self):
        return os.environ.get("CELERY_BROKER_URL") or self.first("broker_url", "broker_host")

    @property
    def result_backend(self):
        return os.environ.get("CELERY_RESULT_BACKEND") or self.first("result_backend", "CELERY_RESULT_BACKEND")

    @property
    def task_default_exchange(self):
        return self.first(
            "task_default_exchange",
            "task_default_queue",
        )

    @property
    def task_default_routing_key(self):
        return self.first(
            "task_default_routing_key",
            "task_default_queue",
        )

    @property
    def timezone(self):
        # this way we also support django's time zone.
        return self.first("timezone", "TIME_ZONE")

    def without_defaults(self):
        """Return the current configuration, but without defaults."""
        # the last stash is the default settings, so just skip that.
        # The prefix and the old names still find a setting stored under them.
        return Settings({}, self.maps[:-1], keys=self._keys, prefix=self.prefix)

    def value_set_for(self, key):
        """Return true if the configuration sets `key`, under any of its names."""
        self.finalize()
        return key in self.without_defaults()

    def find_option(self, name, namespace=""):
        """Search for option by name.

        Example:
            >>> from proj.celery import app
            >>> app.conf.find_option('disable_rate_limits')
            ('worker', 'prefetch_multiplier',
             <Option: type->bool default->False>))

        Arguments:
            name (str): Name of option, cannot be partial.
            namespace (str): Preferred name-space (``None`` by default).
        Returns:
            Tuple: of ``(namespace, key, type)``.
        """
        return find(name, namespace)

    def find_value_for_key(self, name, namespace="celery"):
        """Shortcut to ``get_by_parts(*find_option(name)[:-1])``."""
        return self.get_by_parts(*self.find_option(name, namespace)[:-1])

    def get_by_parts(self, *parts):
        """Return the current value for setting specified as a path.

        Example:
            >>> from proj.celery import app
            >>> app.conf.get_by_parts('worker', 'disable_rate_limits')
            False
        """
        return self["_".join(part for part in parts if part)]

    def finalize(self):
        # See PendingConfiguration in celery/app/base.py
        # first access will read actual configuration.
        try:
            self["__bogus__"]
        except KeyError:
            pass
        return self

    def table(self, with_defaults=False, censored=True):
        filt = filter_hidden_settings if censored else lambda v: v
        dict_members = dir(dict)
        self.finalize()
        settings = self if with_defaults else self.without_defaults()
        return filt({k: v for k, v in settings.items() if not k.startswith("_") and k not in dict_members})

    def humanize(self, with_defaults=False, censored=True):
        """Return a human readable text showing configuration changes."""
        return "\n".join(
            f"{key}: {pretty(value, width=50)}" for key, value in self.table(with_defaults, censored).items()
        )


def _new_key_to_old(key, convert=_TO_OLD_KEY.get):
    return convert(key, key)


def _old_key_to_new(key, convert=_TO_NEW_KEY.get):
    return convert(key, key)


_settings_info_t = namedtuple(  # type: ignore[name-match]
    "settings_info_t",
    (
        "defaults",
        "convert",
        "key_t",
        "mix_error",
    ),
)

_settings_info = _settings_info_t(
    DEFAULTS,
    _TO_NEW_KEY,
    _old_key_to_new,
    E_MIX_OLD_INTO_NEW,
)
_old_settings_info = _settings_info_t(
    _OLD_DEFAULTS,
    _TO_OLD_KEY,
    _new_key_to_old,
    E_MIX_NEW_INTO_OLD,
)


def detect_settings(conf, preconf=None, ignore_keys=None, prefix=None, all_keys=None, old_keys=None):
    preconf = {} if not preconf else preconf
    ignore_keys = set() if not ignore_keys else ignore_keys
    all_keys = SETTING_KEYS if not all_keys else all_keys
    old_keys = _OLD_SETTING_KEYS if not old_keys else old_keys

    source = conf
    if conf is None:
        source, conf = preconf, {}
    have = set(source.keys()) - ignore_keys
    is_in_new = have.intersection(all_keys)
    is_in_old = have.intersection(old_keys)

    info = None
    if is_in_new:
        # have new setting names
        info, left = _settings_info, is_in_old
        if is_in_old and len(is_in_old) > len(is_in_new):
            # Majority of the settings are old.
            info, left = _old_settings_info, is_in_new
    if is_in_old:
        # have old setting names, or a majority of the names are old.
        if not info:
            info, left = _old_settings_info, is_in_new
        if is_in_new and len(is_in_new) > len(is_in_old):
            # Majority of the settings are new
            info, left = _settings_info, is_in_old
    else:
        # no settings, just use new format.
        info, left = _settings_info, is_in_old

    if prefix:
        # always use new format if prefix is used.
        info, left, is_in_old = _settings_info, set(), set()

    # only raise error for keys that the user didn't provide two keys
    # for (e.g., both ``result_expires`` and ``CELERY_TASK_RESULT_EXPIRES``).
    really_left = {key for key in left if info.convert[key] not in have}
    if really_left:
        # user is mixing old/new, or new/old settings, give renaming
        # suggestions.
        raise ImproperlyConfigured(
            info.mix_error.format(
                renames="\n".join(
                    FMT_REPLACE_SETTING.format(replace=key, with_=info.convert[key]) for key in sorted(really_left)
                )
            )
        )

    preconf = {info.convert.get(k, k): v for k, v in preconf.items()}
    defaults = deepcopy(info.defaults)
    return Settings(
        preconf,
        [conf, defaults],
        (_old_key_to_new, _new_key_to_old),
        deprecated_settings=is_in_old,
        prefix=prefix,
    )


def _is_in_use(name, conf):
    """Whether Celery would read the removed setting `name`. ``s3_bucket`` and its like can belong to something else."""
    namespace = name.partition("_")[0]
    if namespace in {"broker", "result", "worker"}:
        return True
    if namespace == "security":
        return conf.task_serializer == "auth"
    return str(conf.result_backend or "").startswith(_REMOVED_BACKENDS.get(namespace, namespace))


def warn_removed_settings(conf):
    """Name the settings of Celery in `conf` that do not exist here, all of them in one warning."""
    given = conf.without_defaults()
    found = {}
    for name, (old_name, instead) in REMOVED_SETTINGS.items():
        spellings = given._to_keys(name) if conf.prefix or _is_in_use(name, conf) else ()
        # With a namespace old names are not read. S3_BUCKET and its like can belong to something else than Celery.
        if not conf.prefix and old_name.startswith(("CELERY", "BROKER")):
            spellings += (old_name,)
        for spelling in spellings:
            if given.get(spelling) is not None:
                found[spelling] = instead
                break
    if found:
        settings = "\n".join(f"    {name}: {instead}" for name, instead in found.items())
        warnings.warn(W_REMOVED_SETTINGS.format(settings=settings), CeleryWarning, stacklevel=2)


def complete_broker_url(url, conf):
    """Return `url` with what only the settings say about the broker, and the transport options for its TLS.

    The URL wins over the settings. In Celery ``broker_transport`` wins over the URL.
    """
    if not url:
        return url, {}
    use_ssl, method = conf.broker_use_ssl, (conf.broker_login_method or "PLAIN").upper()
    login = (conf.broker_user, conf.broker_password, conf.broker_port, conf.broker_vhost)
    is_complete = not (use_ssl or method != "PLAIN" or any(login))
    urls = [part for text in ([url] if isinstance(url, str) else url) for part in _NEXT_URL.split(text)]
    if len(urls) > 1:
        # The others would be used without the login, and without TLS.
        if not is_complete:
            raise ImproperlyConfigured(E_SEVERAL_BROKERS)
        return url, {}

    [url] = urls
    if "://" not in url:
        url = f"{conf.broker_transport or 'amqp'}://{url}"
    scheme, _, rest = url.partition("://")
    if scheme in {"memory", "filesystem"} or is_complete:
        return url, {}

    options = {}
    if use_ssl:
        scheme = TLS_SCHEMES.get(scheme, scheme)
        if scheme not in TLS_SCHEMES.values():
            raise ImproperlyConfigured(E_TLS_NOT_SUPPORTED.format(url=maybe_sanitize_url(url)))
        if isinstance(use_ssl, ssl.SSLContext) and scheme != "amqps":
            raise ImproperlyConfigured(E_TLS_CONTEXT)
        # Any other true value asks for TLS with the defaults, as `True` does.
        if isinstance(use_ssl, Mapping | ssl.SSLContext):
            options = {"ssl": use_ssl} if scheme == "amqps" else dict(use_ssl)
    if scheme not in {*TLS_SCHEMES, *TLS_SCHEMES.values()}:
        # PostgreSQL reads its URL itself, which can name several hosts and ports.
        return url, {}

    user, password, port, vhost = login
    given = url_to_parts(url)
    # As they were written: unquoted, the vhost ``%2Fa`` cannot be told from ``/a``.
    _, _, path, query, _ = urlsplit("http://" + rest)
    path = path.removeprefix("/") or safequote(str(vhost or ""))
    if scheme in {"amqp", "amqps"}:
        if isinstance(use_ssl, Mapping):
            unknown = {key for key, value in use_ssl.items() if value is not None} - AMQP_TLS_OPTIONS
            if "server_hostname" in unknown:
                raise ImproperlyConfigured(E_TLS_SERVER_HOSTNAME)
            if unknown:
                raise ImproperlyConfigured(E_TLS_OPTIONS.format(options=", ".join(sorted(unknown))))
        if method == "EXTERNAL":
            query = f"{query}&auth=EXTERNAL" if query else "auth=EXTERNAL"
        elif method != "PLAIN":
            raise ImproperlyConfigured(E_LOGIN_METHOD.format(method=method, url=maybe_sanitize_url(url)))

    url = as_url(
        scheme,
        given.hostname or "localhost",
        given.port or port,
        given.username or user,
        given.password or password,
        path,
        query,
    )
    return url, options


class AppPickler:
    """Old application pickler/unpickler (< 3.1)."""

    def __call__(self, cls, *args):
        kwargs = self.build_kwargs(*args)
        app = self.construct(cls, **kwargs)
        self.prepare(app, **kwargs)
        return app

    def prepare(self, app, **kwargs):
        app.conf.update(kwargs["changes"])

    def build_kwargs(self, *args):
        return self.build_standard_kwargs(*args)

    def build_standard_kwargs(
        self,
        main,
        changes,
        loader,
        backend,
        amqp,
        events,
        log,
        control,
        accept_magic_kwargs,
        config_source=None,
        # Trailing and optional so a payload written before it existed still
        # loads, and simply leaves the flag off.
        config_source_silent=False,
    ):
        return {
            "main": main,
            "loader": loader,
            "backend": backend,
            "amqp": amqp,
            "changes": changes,
            "events": events,
            "log": log,
            "control": control,
            "set_as_current": False,
            "config_source_silent": config_source_silent,
            "config_source": config_source,
        }

    def construct(self, cls, **kwargs):
        return cls(**kwargs)


def _unpickle_app(cls, pickler, *args):
    """Rebuild app for versions 2.5+."""
    return pickler()(cls, *args)


def _unpickle_app_v2(cls, kwargs):
    """Rebuild app for versions 3.1+."""
    kwargs["set_as_current"] = False
    return cls(**kwargs)


def filter_hidden_settings(conf):
    """Filter sensitive settings."""

    def maybe_censor(key, value, mask="*" * 8):
        if isinstance(value, Mapping):
            return filter_hidden_settings(value)
        if isinstance(key, str):
            if HIDDEN_SETTINGS.search(key):
                return mask
            # Suffix, not substring: "broker_url" is not inside "broker_read_url",
            # so a split broker printed its passwords (upstream 835d5bce8).
            elif (
                key.lower().endswith(("broker_url", "broker_read_url", "broker_write_url")) or "backend" in key.lower()
            ):
                # Not through Connection.as_uri(), which raises on a URL no
                # transport serves and calls this function anyway.
                return maybe_sanitize_url(value, mask=mask)

        return value

    return {k: maybe_censor(k, v) for k, v in conf.items()}


def bugreport(app):
    """Return a string containing information useful in bug-reports."""
    import kombu

    import celery

    try:
        transport = app.connection().info()["transport"]
    except (ValueError, ImproperlyConfigured) as exc:
        # A broker that cannot be used belongs in the report, not behind it:
        # this is what people run when it does not work.
        transport = f"unusable ({exc})"

    return BUGREPORT_INFO.format(
        system=_platform.system(),
        arch=", ".join(x for x in _platform.architecture() if x),
        kernel_version=_platform.release(),
        py_i=pyimplementation(),
        celery_v=celery.VERSION_BANNER,
        kombu_v=kombu.__version__,
        py_v=_platform.python_version(),
        transport=transport,
        results=maybe_sanitize_url(app.conf.result_backend or "disabled"),
        human_settings=app.conf.humanize(),
        loader=qualname(app.loader.__class__),
    )


def find_app(app, symbol_by_name=symbol_by_name, imp=import_from_cwd):
    """Find app by name."""
    from .base import Celery

    try:
        sym = symbol_by_name(app, imp=imp)
    except AttributeError:
        # last part was not an attribute, but a module
        sym = imp(app)
    if isinstance(sym, ModuleType) and ":" not in app:
        try:
            found = sym.app
            if isinstance(found, ModuleType):
                raise AttributeError()
        except AttributeError:
            try:
                found = sym.celery
                if isinstance(found, ModuleType):
                    raise AttributeError("attribute 'celery' is the celery module not the instance of celery")
            except AttributeError:
                if getattr(sym, "__path__", None):
                    try:
                        return find_app(
                            f"{app}.celery",
                            symbol_by_name=symbol_by_name,
                            imp=imp,
                        )
                    except ImportError:
                        pass
                for suspect in vars(sym).values():
                    if isinstance(suspect, Celery):
                        return suspect
                raise
            else:
                return found
        else:
            return found
    return sym
