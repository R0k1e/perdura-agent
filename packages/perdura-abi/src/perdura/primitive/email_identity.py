"""Canonical single-mailbox identity shared by permissions and transport routes."""

from email.errors import HeaderParseError, NonASCIILocalPartDefect
from email.headerregistry import Address, AddressHeader, HeaderRegistry


def canonical_email_mailbox(value: str) -> str:
    """Parse one mailbox, preserving SMTPUTF8 local parts under lowercase.

    Display names are presentation. Domain spelling uses IDNA consistently;
    Unicode local parts use lower, never the broader casefold equivalence.
    The transport decides whether its server supports SMTPUTF8.
    """
    if not value.strip() or "\r" in value or "\n" in value:
        raise ValueError("Email identity requires exactly one valid mailbox")
    try:
        header = HeaderRegistry()("To", value)
        if not isinstance(header, AddressHeader) or len(header.addresses) != 1:
            raise ValueError("Email identity requires exactly one valid mailbox")
        if any(
            not isinstance(defect, NonASCIILocalPartDefect) for defect in header.defects
        ):
            raise ValueError("Email identity contains invalid mailbox syntax")
        address = header.addresses[0]
        if not address.username or not address.domain:
            raise ValueError("Email identity requires a local part and a domain")
        domain = address.domain.rstrip(".").encode("idna").decode("ascii").lower()
        return Address(username=address.username.lower(), domain=domain).addr_spec
    except (ValueError, UnicodeError, HeaderParseError, IndexError) as error:
        raise ValueError("Email identity requires exactly one valid mailbox") from error
