"""Keep every test process on this machine, name lookups included.

A test replaces what its product would reach outside. A replacement catches
nothing any more once the product reads the same address another way, and the
test then speaks to a real service without saying so. This stands below every
library: an audit hook sees each connection, datagram and lookup of the
interpreter, whatever asked for it.

An attempt is refused as an unreachable network would refuse it, and recorded,
because the product may handle the refusal and the test pass all the same. The
root conftest fails the test that finds a record. A test whose work is outside
says so by its marker, and the conftest then lets it and its processes through.

The test process installs the hook itself. The Python processes it starts, a
Host, its process broker and a command line, find `sitecustomize` beside this
file on `PYTHONPATH`. Code of an Agent speaks to the network through its Host.
A program that is not Python, or a Python started with `-S`, is not seen.
"""

import errno
import ipaddress
import json
import os
import socket
import sys
import threading
import traceback

# Bound here, because a test may replace it.
from socket import getaddrinfo as _resolve

RECORD_ENV = "PERDURA_TEST_OUTSIDE_RECORD"
ALLOWED_ENV = "PERDURA_TEST_MAY_GO_OUTSIDE"
_IMPORT_PATH_ENV = "PYTHONPATH"
# What a child process needs to be held as well.
GUARD_ENV_NAMES = frozenset({RECORD_ENV, ALLOWED_ENV, _IMPORT_PATH_ENV})
_FRAMES = 12


class OutsideReached(OSError):
    """A test tried to reach something that is not this machine."""


# Set while a thread asks the resolver itself, which raises the event again.
_own_question = threading.local()


def _address(name):
    """The address a host name states itself, None for a name to look up.

    The resolver decides, because it accepts more spellings than the dotted one,
    such as one integer. For a numeric host it asks no network.
    """

    _own_question.asked = True
    try:
        found = _resolve(name.partition("%")[0], None, flags=socket.AI_NUMERICHOST)
    except (socket.gaierror, ValueError):
        return None
    finally:
        _own_question.asked = False
    return ipaddress.ip_address(found[0][4][0])


def _is_own_name(name):
    return name in {"", "localhost", socket.gethostname().lower()} or name.endswith(
        ".localhost"
    )


def _is_own_address(address):
    if address.is_loopback or address.is_unspecified:
        return True
    # Only an address of this machine can be bound.
    family = socket.AF_INET if address.version == 4 else socket.AF_INET6
    with socket.socket(family, socket.SOCK_DGRAM) as probe:
        try:
            probe.bind((str(address), 0))
        except OSError:
            return False
    return True


def _outside(event, args):
    """What an audited event would reach outside this machine, None for nothing."""

    if event in {"socket.connect", "socket.sendto", "socket.sendmsg"}:
        opened, address = args[0], args[1]
        if opened.family not in {socket.AF_INET, socket.AF_INET6} or not address:
            return None
        host, port = address[0], address[1]
    elif event == "socket.getaddrinfo":
        host, port = args[0], args[1]
    elif event in {"socket.gethostbyname", "socket.gethostbyaddr"}:
        host, port = args[0], None
    elif event == "socket.getnameinfo":
        host, port = args[0][0], args[0][1]
    else:
        return None
    if host is None:
        return None
    # A library may state a name as bytes, as the resolver itself accepts it.
    name = (host.decode("ascii") if isinstance(host, bytes) else host).lower()
    if _is_own_name(name):
        return None
    address = _address(name)
    if address is not None:
        # An address needs no lookup.
        if event == "socket.getaddrinfo" or _is_own_address(address):
            return None
        name = str(address)
    return name if port is None else f"{name}:{port}"


_held = False


def refuse_to_go_outside():
    """Refuse and record each attempt of this process from now on.

    A test worker is asked twice: as a child of its controller, and by its own
    conftest. A hook can not be taken back, so the first one stays the only one.
    """

    global _held
    if _held:
        return
    _held = True

    def refuse(event, args):
        if not event.startswith("socket.") or os.environ.get(ALLOWED_ENV) == "1":
            return
        if getattr(_own_question, "asked", False):
            return
        address = _outside(event, args)
        if address is None:
            return
        attempt = {
            "address": address,
            "asked": event,
            "test": os.environ.get("PYTEST_CURRENT_TEST", ""),
            "process": " ".join(sys.argv[:3]),
            "stack": [
                f"{frame.filename}:{frame.lineno} {frame.name}"
                for frame in traceback.extract_stack()[:-1][-_FRAMES:]
            ],
        }
        record = os.environ.get(RECORD_ENV)
        if record:
            with open(record, "a", encoding="utf-8") as file:
                file.write(json.dumps(attempt) + "\n")
        raise OutsideReached(
            errno.ENETUNREACH,
            f"a test may not go outside this machine: {address} ({event})",
        )

    sys.addaudithook(refuse)


def hold_processes_to_this_machine(environment, record):
    """Make every Python process that inherits ``environment`` refuse as well."""

    environment[RECORD_ENV] = str(record)
    beside_this = os.path.dirname(os.path.abspath(__file__))
    paths = environment.get(_IMPORT_PATH_ENV, "").split(os.pathsep)
    environment[_IMPORT_PATH_ENV] = os.pathsep.join(
        [beside_this, *(path for path in paths if path not in {"", beside_this})]
    )


def take_attempts(record):
    """Every attempt recorded since the last call."""

    taken = f"{record}.taken"
    try:
        # Renamed first: another process may write while this one reads.
        os.replace(record, taken)
    except FileNotFoundError:
        return []
    with open(taken, encoding="utf-8") as file:
        return [json.loads(line) for line in file]
