"""Refuses outside connections for a test module: `setUpModule = no_internet.block`. This computer stays reachable."""

import socket
import unittest
from unittest import mock

from curl_cffi.curl import Curl, CurlError

_LOCAL = {None, "", "localhost", "127.0.0.1", "::1", "0.0.0.0", b"localhost", b"127.0.0.1"}
_resolve = socket.getaddrinfo


def _only_local(host, *args, **kwargs):
    if host in _LOCAL:
        return _resolve(host, *args, **kwargs)
    raise socket.gaierror(f"blocked in tests: {host}")


def _no_curl(*_args, **_kwargs):  # yfinance: libcurl looks up names itself, without Python's socket module
    raise CurlError("blocked in tests", 6)


def block():
    for patcher in (mock.patch.object(socket, "getaddrinfo", _only_local), mock.patch.object(Curl, "perform", _no_curl)):
        patcher.start()
        unittest.addModuleCleanup(patcher.stop)
