"""Generate the email setup snapshot from a local Thunderbird autoconfig checkout."""

from __future__ import annotations

import argparse
import json
import re
from datetime import date
from pathlib import Path
from xml.etree.ElementTree import Element

from defusedxml.ElementTree import parse

REPO_ROOT = Path(__file__).resolve().parents[4]
OUTPUT_PATH = (
    REPO_ROOT / "packages/perdura/src/perdura/plugins/builtin/email/ispdb_snapshot.json"
)
SOURCE = "https://github.com/thunderbird/autoconfig"
_SECURITY = {"SSL": "tls", "STARTTLS": "starttls"}
_PASSWORD_METHODS = {"password-cleartext", "plain"}
_USERNAME_FORMS = {"%EMAILADDRESS%", "%EMAILLOCALPART%"}
_MICROSOFT_DOMAINS = {"outlook.com", "hotmail.com", "live.com", "msn.com"}
_MICROSOFT_HOST_SUFFIXES = ("office365.com", "outlook.com")


def _first_server(
    provider: Element, tag: str, protocol: str
) -> dict[str, int | str] | None:
    for server in provider.findall(f"{tag}[@type='{protocol}']"):
        security = _SECURITY.get(server.findtext("socketType", "").strip())
        methods = {
            item.text.strip() for item in server.findall("authentication") if item.text
        }
        username = server.findtext("username", "").strip()
        host = server.findtext("hostname", "").strip()
        port_text = server.findtext("port", "").strip()
        if (
            security
            and methods & _PASSWORD_METHODS
            and username in _USERNAME_FORMS
            and host
            and port_text.isascii()
            and port_text.isdecimal()
            and 0 < (port := int(port_text)) <= 65535
        ):
            return {
                "host": host,
                "port": port,
                "security": security,
                "username": username,
            }
    return None


def _domain_server(
    server: dict[str, int | str], domain: str
) -> dict[str, int | str] | None:
    host = str(server["host"]).replace("%EMAILDOMAIN%", domain).lower().rstrip(".")
    if "%" in host or any(
        host == suffix or host.endswith(f".{suffix}")
        for suffix in _MICROSOFT_HOST_SUFFIXES
    ):
        return None
    return {**server, "host": host}


def render(checkout: Path, commit: str, generated_on: date) -> str:
    domains: dict[str, dict[str, dict[str, int | str]]] = {}
    for path in sorted((checkout / "ispdb").glob("*.xml")):
        for provider in parse(path).getroot().findall("emailProvider"):
            imap = _first_server(provider, "incomingServer", "imap")
            smtp = _first_server(provider, "outgoingServer", "smtp")
            if imap is None or smtp is None:
                continue
            for element in provider.findall("domain"):
                domain = (element.text or "").strip().lower()
                if not domain or domain in _MICROSOFT_DOMAINS:
                    continue
                incoming = _domain_server(imap, domain)
                outgoing = _domain_server(smtp, domain)
                if incoming is not None and outgoing is not None:
                    domains.setdefault(domain, {"imap": incoming, "smtp": outgoing})
    if not domains:
        raise ValueError("No eligible domains in the ISPDB checkout")
    header = {
        "source": SOURCE,
        "commit": commit,
        "license": "MPL-2.0",
        "license_url": f"{SOURCE}/blob/{commit}/LICENSE",
        "source_url": f"{SOURCE}/tree/{commit}/ispdb",
        "generated_on": generated_on.isoformat(),
        "attribution": "The Thunderbird ISPDB was created by Ben Bucksch.",
    }
    # Keep one compact entry per line so snapshot updates are reviewable.
    entries = [
        json.dumps(domain)
        + ":"
        + json.dumps(settings, sort_keys=True, separators=(",", ":"))
        for domain, settings in sorted(domains.items())
    ]
    return (
        '{"domains":{\n'
        + ",\n".join(entries)
        + '\n},"header":'
        + json.dumps(header, sort_keys=True, separators=(",", ":"))
        + "}\n"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "checkout", type=Path, help="Local Thunderbird autoconfig checkout"
    )
    parser.add_argument("commit", help="Full Git commit of the input checkout")
    parser.add_argument(
        "generated_on", type=date.fromisoformat, help="Generation date (YYYY-MM-DD)"
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        parser.error("commit must be a full lowercase Git SHA")
    OUTPUT_PATH.write_text(
        render(args.checkout, args.commit, args.generated_on), encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
