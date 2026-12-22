"""Retail Carbon defaults shared by PlayNow, Theater and race sessions."""

DEFAULT_LOCATION = "WH-EU"
PC_GAME_VERSION = "298_prod_server+22012b18"
XBOX360_GAME_VERSION = "295_prod_server+22012b18"
DEFAULT_GAME_VERSION = PC_GAME_VERSION

# Only these observed builds share ordinary matchmaking. Keep the host
# version in GDAT and each client's own FESL partition.
CROSSPLAY_VERSIONS = frozenset({PC_GAME_VERSION, XBOX360_GAME_VERSION})

# Theater advertises the same PL in GDAT and EGEG for both clients.
# Use the participant identity for platform-specific car conversion.
THEATER_PLATFORM = "PC"
DEFAULT_DEDICATED_NAME = "NFSC_WH_63"
