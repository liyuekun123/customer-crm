"""Public, pinned-IP HTTPS only for untrusted incoming-email research sites.

No proxies, cookies, scripts, attachment downloads or cross-domain redirects.
Only the exact original host and its www alias are allowed.
DNS is validated AND the selected public IP is pinned to the TLS socket.
"""
import http.client
import ipaddress
import socket
import ssl
import time
from urllib.parse import urlparse, urljoin

MAX_BYTES = 1024 * 1024


def public_addresses(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError('literal IP research denied')
    if not host or '.' not in host or host.endswith(('.local', '.localhost', '.internal', '.test', '.invalid')):
        raise ValueError('non-public research host')
    addresses = sorted({x[4][0] for x in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)})
    if not addresses or any(not ipaddress.ip_address(x).is_global for x in addresses):
        raise ValueError('private/reserved research address denied')
    return addresses


class _PinnedHTTPS(http.client.HTTPSConnection):
    def __init__(self, host, address):
        super().__init__(host, timeout=12, context=ssl.create_default_context())
        self.address = address

    def connect(self):
        raw = socket.create_connection((self.address, 443), timeout=self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            raw.close()
            raise


def fetch_html(url):
    original = urlparse(url)
    original_host = (original.hostname or '').lower().removeprefix('www.')
    deadline = time.monotonic() + 30
    for _ in range(3):
        p = urlparse(url)
        host = (p.hostname or '').lower()
        if p.scheme not in {'http', 'https'} or p.username or p.password or p.port not in {None, 80, 443}:
            raise ValueError('only public HTTPS research allowed')
        if host.removeprefix('www.') != original_host:
            raise ValueError('cross-host research redirect denied')
        addresses = public_addresses(host)
        conn = _PinnedHTTPS(host, addresses[0])
        try:
            conn.request('GET', (p.path or '/') + ('?' + p.query if p.query else ''),
                         headers={'User-Agent': 'LanjingCRM-InquiryResearch/1.0',
                                  'Accept': 'text/html,text/plain', 'Accept-Encoding': 'identity'})
            response = conn.getresponse()
            if response.status in {301, 302, 303, 307, 308}:
                url = urljoin(url, response.getheader('Location') or '')
                if time.monotonic() >= deadline:
                    raise TimeoutError('research deadline exceeded')
                continue
            if response.status != 200:
                raise ValueError('research HTTP status ' + str(response.status))
            if response.headers.get_content_type() not in {'text/html', 'text/plain', 'application/xhtml+xml'}:
                raise ValueError('non-text research content denied')
            if response.getheader('Content-Encoding', 'identity').lower() != 'identity':
                raise ValueError('compressed research content denied')
            chunks, size = [], 0
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('research deadline exceeded')
                conn.sock.settimeout(min(12, remaining)) if conn.sock else None
                chunk = response.read1(min(65536, MAX_BYTES + 1 - size))
                if not chunk:
                    break
                chunks.append(chunk); size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError('research page exceeds 1 MiB')
            return b''.join(chunks).decode(response.headers.get_content_charset() or 'utf-8', errors='replace')
        finally:
            conn.close()
    raise ValueError('research redirect limit exceeded')
