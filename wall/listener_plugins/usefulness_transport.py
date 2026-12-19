"""Bounded loopback transport for dedicated machine-hook credentials."""
import ipaddress
import json
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, ProxyHandler, HTTPRedirectHandler

from .common import read_secret


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("machine hooks do not redirect")


class LocalJSON:
    def __init__(self, origin, token_file, timeout=2, opener=None):
        parsed = urlsplit(origin)
        if (parsed.scheme != "http" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or not ipaddress.ip_address(parsed.hostname).is_loopback):
            raise ValueError("literal loopback origin required")
        if not 0 < timeout <= 10:
            raise ValueError("invalid timeout")
        self.origin, self.token_file, self.timeout = origin.rstrip("/"), token_file, timeout
        self.opener = opener or build_opener(ProxyHandler({}), _NoRedirect())

    def post_status(self, path, body):
        return self.call('POST', path, body, status_only=True)

    def call(self, method, path, body=None, *, status_only=False):
        if not path.startswith("/") or path.startswith("//") or "#" in path:
            raise ValueError("invalid hook path")
        encoded = None if body is None else json.dumps(body).encode()
        if encoded is not None and len(encoded) > 131072:
            raise ValueError("request too large")
        token = read_secret(self.token_file)
        if not token:
            raise RuntimeError("hook credential unavailable")
        req = Request(self.origin + path, data=encoded, method=method,
                      headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        with self.opener.open(req, timeout=self.timeout) as response:
            if status_only:
                return response.status
            data = response.read(131073)
        if len(data) > 131072:
            raise ValueError("response too large")
        result = json.loads(data)
        if not isinstance(result, dict):
            raise ValueError("object response required")
        return result
