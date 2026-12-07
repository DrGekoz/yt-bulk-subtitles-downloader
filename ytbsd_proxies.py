"""Refresh YTBSD's public HTTP CONNECT candidate list without browser selectors."""
from html.parser import HTMLParser
from ipaddress import ip_address
import re

SOURCE = 'https://free-proxy-list.net/en/'


class _ProxyTable(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.row = None
        self.cell = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        if tag == 'tr':
            self.row = []
        elif tag == 'td' and self.row is not None:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)

    def handle_endtag(self, tag):
        if tag == 'td' and self.cell is not None and self.row is not None:
            self.row.append(''.join(self.cell).strip())
            self.cell = None
        elif tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = self.cell = None


def parse_public_proxies(html):
    parser = _ProxyTable()
    parser.feed(html)
    result = {}
    for row in parser.rows:
        if len(row) < 7:
            continue
        # Current table: endpoint, protocol, code, country, anonymity, HTTPS, checked.
        # Legacy table: address, port, code, country, anonymity, Google, HTTPS, checked.
        if row[1].upper() == 'HTTP' and row[5].casefold() == 'yes':
            endpoint = row[0]
        elif len(row) >= 8 and row[1].isdigit() and row[6].casefold() == 'yes':
            endpoint = f'{row[0]}:{row[1]}'
        else:
            continue
        m = re.fullmatch(r'([0-9.]+):([0-9]{1,5})', endpoint)
        if not m:
            continue
        try:
            ip = ip_address(m[1])
        except ValueError:
            continue
        port = int(m[2])
        if ip.version == 4 and ip.is_global and not ip.is_multicast and 0 < port < 65536:
            result[f'{ip}:{port}'] = None
    return list(result)


def fetch_public_proxies():
    import requests
    with requests.Session() as session:
        session.trust_env = False
        response = session.get(SOURCE, headers={'Cache-Control': 'no-cache'}, timeout=(5, 10))
        response.raise_for_status()
    entries = parse_public_proxies(response.text)
    if not entries:
        raise ValueError('Fresh proxy feed returned no public HTTPS-capable HTTP entries')
    return entries
