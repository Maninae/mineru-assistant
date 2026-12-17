"""Collector: DNS servers, proxies, /etc/hosts, /etc/resolver, and added certificate trust.

Python 3.9 compatible (see config.py).

A changed DNS server, a proxy turned on, an edited hosts file, or a newly trusted
root certificate is how traffic gets redirected through an attacker; each is `high`
when new or changed. `security dump-trust-settings` (user and admin domains) lists
trust overrides without a password prompt.
"""

import re
from pathlib import Path
from typing import Dict, List

from security_scan.bounded_io import describe_failure, run_command, sha256_of_file
from security_scan.machine_context import MachineContext
from security_scan.removable_volumes import safe_is_dir, safe_is_file
from security_scan.model import CollectorResult, make_item

HOSTS_FILE = Path("/etc/hosts")
RESOLVER_DIRECTORY = Path("/etc/resolver")
NAMESERVER_LINE = re.compile(r"^\s*nameserver\[\d+\]\s*:\s*(\S+)")
PROXY_ENABLE_LINE = re.compile(r"^\s*(\w+Enable)\s*:\s*(\d+)")
PROXY_SETTING_LINE = re.compile(r"^\s*(HTTPProxy|HTTPSProxy|SOCKSProxy|ProxyAutoConfigURLString)\s*:\s*(\S+)")
TRUST_CERT_LINE = re.compile(r"^Cert\s+\d+:\s*(.+)$")
NO_TRUST_SETTINGS_MARKER = "No Trust Settings were found"


def parse_nameservers(text: str) -> List[str]:
    """Distinct nameservers from `scutil --dns`, sorted."""
    return sorted({match.group(1) for match in map(NAMESERVER_LINE.match, text.splitlines()) if match})


def parse_proxies(text: str) -> Dict[str, str]:
    """Enabled flags and proxy hosts from `scutil --proxy` (exceptions lists ignored)."""
    values = {}  # type: Dict[str, str]
    for line in text.splitlines():
        for pattern in (PROXY_ENABLE_LINE, PROXY_SETTING_LINE):
            match = pattern.match(line)
            if match:
                values[match.group(1)] = match.group(2)
    return values


def parse_trusted_certificates(text: str) -> List[str]:
    """Certificate names from `security dump-trust-settings` output."""
    if NO_TRUST_SETTINGS_MARKER in text:
        return []
    return sorted({match.group(1).strip() for match in map(TRUST_CERT_LINE.match, text.splitlines()) if match})


def collect(context: MachineContext) -> CollectorResult:
    """DNS, proxies, hosts, resolver files, trust overrides; each source fails independently."""
    result = CollectorResult()
    dns = run_command(["/usr/sbin/scutil", "--dns"])
    if dns.succeeded:
        result.items.append(make_item("dns-servers", "dns", facts={"servers": parse_nameservers(dns.stdout)}, alert_high=True))
    else:
        result.errors.append("scutil --dns: %s" % describe_failure(dns))
        result.failed_sources.append("dns")
    proxy = run_command(["/usr/sbin/scutil", "--proxy"])
    if proxy.succeeded:
        result.items.append(make_item("proxies", "proxy", facts=parse_proxies(proxy.stdout), alert_high=True))
    else:
        result.errors.append("scutil --proxy: %s" % describe_failure(proxy))
        result.failed_sources.append("proxy")
    if safe_is_file(HOSTS_FILE):
        result.items.append(make_item("etc-hosts", "hosts", facts={"sha256": sha256_of_file(HOSTS_FILE)}, alert_high=True))
    for resolver_file in sorted(RESOLVER_DIRECTORY.iterdir()) if safe_is_dir(RESOLVER_DIRECTORY) else []:
        result.items.append(make_item("resolver|%s" % resolver_file.name, "resolver",
                                      facts={"sha256": sha256_of_file(resolver_file)}, alert_high=True))
    for domain_name, arguments in (("user", []), ("admin", ["-d"])):
        outcome = run_command(["/usr/bin/security", "dump-trust-settings"] + arguments)
        if outcome.status != "ok":
            result.errors.append("trust settings (%s): %s" % (domain_name, describe_failure(outcome)))
            result.failed_sources.append("trust-%s" % domain_name)
            continue
        for certificate in parse_trusted_certificates(outcome.stdout + outcome.stderr):
            result.items.append(make_item("trusted-cert|%s|%s" % (domain_name, certificate), "trust-%s" % domain_name,
                                          facts={}, alert_high=True))
    return result
