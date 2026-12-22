"""MW userset parameters shared by Classic and the isolated pair adapter."""
import re

from classic.lobby.usersets import MW_PC_VERSION, MW_PC_PREFIX

MW_XBOX_VERSION = 192641
# Restrict rewriting to the Xbox layouts seen in the captures. The optional
# empty P and values 1 and 8 are Xbox presence values.
_XBOX_PREFIX = re.compile(
    rf'^V%3d{MW_XBOX_VERSION}%0aP%3d(?:1|8)?%0a', re.IGNORECASE | re.ASCII
)


def pc_room_params(params: str, presence_p: object) -> str:
    """Match the PC formatter's V and self.P, keeping the event tail verbatim."""
    match = _XBOX_PREFIX.match(params)
    if not match:
        return params
    return f'V%3d{MW_PC_VERSION}%0aP%3d{presence_p}%0a' + params[match.end():]


def xbox_room_params(params: str) -> str:
    """Use Xbox LAN presence for the relay, preserving the PC event data."""
    match = MW_PC_PREFIX.match(params)
    if not match:
        return params
    return f'V%3d{MW_XBOX_VERSION}%0aP%3d1%0a' + params[match.end():]
