"""Bounded, single-worker limits for the public admin login."""
import time
from collections import deque
from ipaddress import ip_address, ip_network
from math import ceil

from fastapi import HTTPException, Request


class LoginGuard:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.recent = deque()
        self.sources = {}
        self.failures = {}
        self.cooldowns = {}

    def begin(self, source, username):
        now = self.clock()
        while self.recent and self.recent[0] <= now - 60:
            self.recent.popleft()
        self.sources = {key: val for key, val in self.sources.items() if val[-1] > now - 60}
        self.failures = {key: val for key, val in self.failures.items() if val[-1] > now - 300}
        source_hits = self.sources.get(source, ())
        self.cooldowns = {key: end for key, end in self.cooldowns.items() if end > now}
        while source_hits and source_hits[0] <= now - 60:
            source_hits.popleft()
        waits = [0]
        if len(self.recent) >= 60:
            waits.append(self.recent[0] + 60 - now)
        if len(source_hits) >= 20:
            waits.append(source_hits[0] + 60 - now)
        if username in self.cooldowns:
            waits.append(self.cooldowns[username] - now)
        if max(waits) > 0:
            return ceil(max(waits))
        self.recent.append(now)
        hits = self.sources.setdefault(source, deque())
        hits.append(now)
        return 0

    def failed(self, username):
        now = self.clock()
        failures = self.failures.setdefault(username, deque(maxlen=5))
        while failures and failures[0] <= now - 300:
            failures.popleft()
        failures.append(now)
        if len(failures) >= 5:
            self.cooldowns[username] = now + 300

    def succeeded(self, username):
        self.failures.pop(username, None)
        self.cooldowns.pop(username, None)


def client_source(request: Request, trust_fly: bool, cloudflare_networks: tuple):
    def parse(value):
        address = ip_address(value)
        return getattr(address, 'ipv4_mapped', None) or address

    def get_ip_header(name):
        values = request.headers.getlist(name)
        if len(values) != 1:
            raise ValueError('Expected one trusted client address')
        return parse(values[0].strip())

    try:
        if trust_fly:
            address = get_ip_header('fly-client-ip')
            if any(address in network for network in cloudflare_networks):
                address = get_ip_header('cf-connecting-ip')
        else:
            address = parse(request.client.host)
    except (ValueError, AttributeError):
        if trust_fly:
            raise HTTPException(400, '无法确认请求来源') from None
        return 'local'
    if address.version == 6:
        return str(ip_network((address, 64), strict=False))
    return str(address)
