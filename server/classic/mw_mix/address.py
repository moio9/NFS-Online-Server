"""Xbox LAN address format used by the local client for the loopback relay."""
from ipaddress import IPv4Address
from secrets import token_bytes
from classic.protocols.frame import ClassicOpaqueValue


XB = ('127.0.0.11', 3658)
XB_RELAY = ('127.0.0.16', 3658)
# Slot zero retains the original two-player WebSocket discriminator.
CHANNELS = (b'R', b'1', b'2')
MAX_PLAYERS = 1 + len(CHANNELS)


def relay_addresses(first=XB_RELAY):
    ip, port = first
    return tuple((str(IPv4Address(ip) + slot), port) for slot in range(len(CHANNELS)))


def _xnaddr(address):
    if not address.is_loopback:
        raise ValueError('The Xbox peer must be a local relay')
    ip = address.packed
    return ip + bytes(6) + bytes.fromhex('001dd8') + ip[1:] + bytes(20)


def _binary7(raw):
    bits = int.from_bytes(raw, 'little')
    return bytes(0x80 | ((bits >> offset) & 127) for offset in range(0, len(raw)*8, 7))


def local_address(host):
    address = IPv4Address(host)
    prefix = b'$00090000' + address.packed.hex().encode('ascii') + b'^'
    return ClassicOpaqueValue(prefix + _binary7(_xnaddr(address)))


def lan_session():
    """Generate the LAN emulator's GSET fields for a PC-hosted game.

    Captures encode the 36-byte address, 16-byte session key and 8-byte
    session ID separately, with fresh Binary7 padding at each boundary.
    The nonce travels separately as PLATPARAMS. No Xbox Live credentials.
    """
    address = IPv4Address(XB_RELAY[0])
    session_id = bytes([0x80]) + address.packed + token_bytes(3)
    components = (_xnaddr(address), token_bytes(16), session_id)
    session = b'$' + b''.join(_binary7(part) for part in components)
    return session.decode('latin1'), _binary7(token_bytes(8)).decode('latin1')
