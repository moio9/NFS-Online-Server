# NFS Online Server

Unofficial community server and Windows x86 client plugins for:

- Need for Speed: Underground 2
- Need for Speed: Most Wanted (2005)
- Need for Speed: Carbon

The server is written in Python and uses one TOML configuration. The three ASI clients are built from Zig source.

## Requirements

Server:

- Linux
- Python 3.10 or newer with `sqlite3`
- For MW Xbox support, install `requirements-xbox.txt` in the same Python environment as the launcher.

Client build:

- Linux x86-64 or Termux
- Zig 0.16.0
- Python 3 and `file`

No original game files are included.

## Quick start

```bash
git clone <repository-url>
cd NFS-Online-Server
python -m pip install -r requirements-xbox.txt
python nfs_online.py check
python nfs_online.py configure --public-host server.example.com
python nfs_online.py create-account
./start.sh
```

Useful commands:

```bash
python nfs_online.py status
python nfs_online.py stop
python nfs_online.py start --games u2,mw --daemon
python nfs_online.py start --games carbon
python nfs_online.py kick ACCOUNT_NAME
python nfs_online.py dlc show ACCOUNT_NAME
python nfs_online.py stats --help
```

Run `python nfs_online.py --help` for the complete command list.

## Connect to a public server

Players who want to join my server can use this address:

```text
brake.go.ro
```

## Configuration

Server settings are stored in:

```text
config/server.toml
```

Client settings remain game-specific:

```text
clients/underground2/net_u2.ini
clients/most-wanted/net_mw.ini
clients/carbon/net_carbon.ini
```

Change `PUBLIC_HOST` before an Internet deployment. Keep the Messenger IPC and standalone DLC listener bound to loopback unless they are placed behind a secured reverse proxy.

### Most Wanted platforms

Choose `MODE` under `[most_wanted]` in `config/server.toml`, then restart Classic. Run `./start.sh mw` for MW alone or `python nfs_online.py start --games u2,mw` for both Classic games. The launcher starts one Classic process. U2-only launches skip all MW listeners.

| MODE | PC lobby | Xbox lobby | Room visibility |
|---|---|---|---|
| `pc` | Yes | No | PC only |
| `xbox` | No | Yes | Xbox only |
| `both` | Yes | Yes | Separate rooms per platform |
| `crossplay` | Yes | Yes | Xbox hosts accept Xbox or PC guests. PC hosts accept PC guests and can opt into Xbox guests with `CROSSPLAY_PC_HOST`. |

The supplied configuration selects `crossplay`. Xbox players can host mixed races by default. To allow PC hosts to accept Xbox guests, set the experimental `CROSSPLAY_PC_HOST` option to `true`. Older files without `MODE` select `pc`. Xbox modes require password authentication and the shared account database. Crossplay rooms with Xbox players support up to four players with the updated [Xbox adapter](server/classic/games/most_wanted/xbox360/README.md). An older single-peer adapter limits the room to two. Races with an Xbox player stay out of ranked results. The Xbox game and client bridge run separately on the player's device.

Classic hosts the Xbox WebSocket adapter on loopback at `127.0.0.1:38082` (`XBOX_WS_PORT`). A reverse proxy provides TLS for remote clients. Stop any previous standalone adapter on that port before switching. See the [Xbox connection guide](server/classic/games/most_wanted/xbox360/README.md) for routes and limitations.

## Default ports

| Service | Protocol | Port |
|---|---|---:|
| Shared Messenger | TCP | 13505 |
| Messenger IPC | TCP, loopback | 13506 |
| U2 bootstrap | TCP | 20921 |
| U2 lobby | TCP | 20922 |
| U2/MW web and PREL | TCP | 20923 |
| MW Xbox WebSocket adapter | TCP, loopback | 38082 |
| MW Xbox directory and lobby | TCP, loopback | 30960, 10901 |
| MW mixed race relay | UDP, loopback | 10901 |
| Most Wanted PC lobby | TCP | 30920 |
| Most Wanted bootstrap | TCP | 30921 |
| U2/MW race relay | UDP | 20000 |
| Carbon FESL | TCP | 18210 |
| Carbon Theater | TCP | 18215 |
| Carbon race transport | UDP | 19119 |
| Carbon Massive Ads | TCP | 9000 |
| Standalone DLC page | TCP, loopback | 8081 |

Open only the ports required by the games you run.

## Client plugins

Build all three clients:

```bash
cd source/client-zig
./build_linux.sh
```

Outputs are written to `source/client-zig/zig-out/bin/`:

```text
net_u2.asi
net_mw.asi
net_carbon.asi
```

Copy each ASI beside its matching INI in the game's ASI/plugin directory. Do not load it together with an older plugin that patches the same game code.

## Roadmap

Planned bug fixes, protocol work, ranking support, configuration options,
documentation, and general polish are tracked in [TODO.md](TODO.md).

## Tests

```bash
python -m unittest discover -s tests -q

cd server/common
PYTHONPATH=.. python -m unittest discover -s tests -q

cd ../classic
PYTHONPATH=.. python -m unittest discover -s tests -q

cd ../carbon
PYTHONPATH=.. python -m unittest discover -s tests -q
```

Before publishing, also run:

```bash
python tools/check_public_tree.py
python nfs_online.py check
```

## License

Original project code is licensed under `AGPL-3.0-or-later`. See [LICENSE](LICENSE) and [LICENSE-NOTICE.md](LICENSE-NOTICE.md).

Need for Speed and related names are trademarks of Electronic Arts. This project is unofficial and is not affiliated with or endorsed by Electronic Arts.

## Support

**Please help to keep this project alive:**

**Monero:** 46Mk8t9uLY7jnBXnyHMyVARvwk1Y7jcGEQwKLN8GtGGBioncjKLgkEa33jEN2ibgkQjoFZWVwXXwsM3vzAFz4RzV7psLow6

**Bitcoin:** bc1qgxp74eza7jaf4fdw5cl3sanqvnh0cjmz0w9scz

**Ethereum:** 0xa024a505Ec24c7eA163985eC89D56e614B9AdAae

**Paypall:** https://paypal.me/moioyoyo
