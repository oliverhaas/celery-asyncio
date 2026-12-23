# Originally from Celery by Ask Solem & contributors (BSD-3-Clause)
# https://github.com/celery/celery
"""File-system result store backend."""

import locale
import os
from contextlib import suppress
from datetime import UTC, datetime

from kombu.utils.encoding import ensure_bytes

from celery import uuid
from celery.backends.base import KeyValueStoreBackend
from celery.exceptions import ImproperlyConfigured

default_encoding = locale.getpreferredencoding(False)

E_NO_PATH_SET = "You need to configure a path for the file-system backend"
E_PATH_NON_CONFORMING_SCHEME = "A path for the file-system backend should conform to the file URI scheme"
E_PATH_INVALID = """\
The configured path for the file-system backend does not
work correctly, please make sure that it exists and has
the correct permissions.\
"""


class FilesystemBackend(KeyValueStoreBackend):
    """File-system result backend.

    Arguments:
        url (str):  URL to the directory we should use
        open (Callable): open function to use when opening files
        unlink (Callable): unlink function to use when deleting files
        sep (str): directory separator (to join the directory with the key)
        encoding (str): encoding used on the file-system
    """

    #: The payload is written and read as raw bytes.
    supports_result_compression = True
    implements_add = True

    def __init__(self, url=None, open=open, unlink=os.unlink, sep=os.sep, encoding=default_encoding, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.url = url
        path = self._find_path(url)

        # Remove forwarding "/" for Windows os
        if os.name == "nt" and path.startswith("/"):
            path = path[1:]

        # We need the path and separator as bytes objects
        self.path = path.encode(encoding)
        self.sep = sep.encode(encoding)

        self.open = open
        self.unlink = unlink

        # Let's verify that we've everything setup right
        self._do_directory_test(b".fs-backend-" + uuid().encode(encoding))

    def __reduce__(self, args=(), kwargs=None):
        kwargs = {} if not kwargs else kwargs
        return super().__reduce__(args, {**kwargs, "expires": self.expires, "url": self.url})

    def _find_path(self, url):
        if not url:
            raise ImproperlyConfigured(E_NO_PATH_SET)
        if url.startswith("file://localhost/"):
            return url[16:]
        if url.startswith("file://"):
            return url[7:]
        raise ImproperlyConfigured(E_PATH_NON_CONFORMING_SCHEME)

    def _do_directory_test(self, key):
        try:
            self.set(key, b"test value")
            assert self.get(key) == b"test value"
            self.delete(key)
        except OSError as exc:
            raise ImproperlyConfigured(E_PATH_INVALID) from exc

    def _filename(self, key):
        return self.sep.join((self.path, key))

    def get(self, key):
        try:
            with self.open(self._filename(key), "rb") as infile:
                return infile.read()
        except FileNotFoundError:
            pass

    def set(self, key, value):
        # Moved into place from a staging file, so a reader never sees the file
        # half written and a failed write leaves the old value.
        filename = self._filename(key)
        staging = filename + b".setting-" + uuid().encode()
        try:
            with self.open(staging, "wb") as outfile:
                outfile.write(ensure_bytes(value))
            os.replace(staging, filename)
        except BaseException:
            with suppress(FileNotFoundError):
                self.unlink(staging)
            raise

    def add(self, key, value):
        # Linked into place from a staging file, so a reader never sees the file half written.
        filename = self._filename(key)
        staging = filename + b".adding-" + uuid().encode()
        with self.open(staging, "wb") as outfile:
            outfile.write(ensure_bytes(value))
        try:
            os.link(staging, filename)
        except FileExistsError:
            return False
        except OSError:
            # No hard links here: an exclusive create decides, and a reader can see the file empty.
            try:
                self.open(filename, "xb").close()
            except FileExistsError:
                return False
            os.replace(staging, filename)
        finally:
            with suppress(FileNotFoundError):
                self.unlink(staging)
        return True

    def mget(self, keys):
        for key in keys:
            yield self.get(key)

    def delete(self, key):
        with suppress(FileNotFoundError):
            self.unlink(self._filename(key))

    def cleanup(self):
        """Delete expired meta-data."""
        if not self.expires:
            return
        # A naive epoch shifts the cutoff by the app timezone's UTC offset.
        epoch = datetime(1970, 1, 1, tzinfo=UTC)
        now_ts = (self.app.now() - epoch).total_seconds()
        cutoff_ts = now_ts - self.expires
        for filename in os.listdir(self.path):
            for prefix in (self.task_keyprefix, self.group_keyprefix, self.chord_keyprefix):
                if filename.startswith(prefix):
                    path = os.path.join(self.path, filename)
                    # Another cleanup, or a forget, can delete the file meanwhile.
                    with suppress(FileNotFoundError):
                        if os.stat(path).st_mtime < cutoff_ts:
                            self.unlink(path)
                    break
