from http.client import HTTPSConnection
from ipaddress import IPv6Address, ip_address
import json
import socket
from time import monotonic
from urllib.request import HTTPSHandler


def is_public_address(address):
    ip = ip_address(address)
    if isinstance(ip, IPv6Address):
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.is_site_local or ip.sixtofour or ip.teredo:
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_reserved


class PublicHTTPSConnection(HTTPSConnection):
    def connect(self):
        deadline = monotonic() + self.timeout
        candidates = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        error = OSError("The provider must resolve to a public address.")
        for family, socktype, proto, _, address in candidates:
            if not is_public_address(address[0]):
                continue
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("The provider connection timed out.")
            sock = socket.socket(family, socktype, proto)
            try:
                # Use the checked address directly and verify TLS against the URL host.
                sock.settimeout(remaining)
                sock.connect(address)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("The provider connection timed out.")
                sock.settimeout(remaining)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                self.sock.settimeout(self.timeout)
                return
            except OSError as exc:
                sock.close()
                error = exc
        raise error


class PublicHTTPSHandler(HTTPSHandler):
    def https_open(self, request):
        return self.do_open(PublicHTTPSConnection, request, context=self._context)


MAX_STREAM_BYTES = 4 * 1024 * 1024


def completion_events(response):
    """Read complete SSE events and require the provider's end marker."""
    remaining = MAX_STREAM_BYTES
    data = []
    while line := response.readline(remaining + 1):
        remaining -= len(line)
        if remaining < 0:
            raise ValueError("Provider stream exceeded the limit.")
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            data.append(line[5:].removeprefix(b" "))
        elif not line and data:
            event = b"\n".join(data)
            data.clear()
            if event == b"[DONE]":
                return
            yield json.loads(event)
    raise ValueError("Provider stream ended without a completion marker.")
