# LAN Shelf

[中文说明](README.zh-CN.md) · [MIT](LICENSE) · Python 3.12 · Browser UI in Simplified Chinese

Move a link, a screenshot or a file between your phone and laptop. Open the same page on both devices, post on one, and the other gets the update over WebSocket. Search history by text or filename, even for a single Chinese character.

![Two sample notes and a downloadable itinerary in LAN Shelf](docs/preview.png)

**Use a trusted network only.** Anyone who can reach this HTTP service can read, upload and permanently delete shared content. There is no login or built-in TLS. The default listener is loopback. Do not port-forward it to the internet.

## Try it on one computer

Use macOS or Linux with Python 3.12 and SQLite with FTS5 trigram support. Run from a checkout.

```sh
git clone https://github.com/negret1986/lan-shelf.git
cd lan-shelf
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export DATA_DIR="$HOME/.lan-shelf/data"
python -m app.volume init
python -m app.server
```

Open [localhost:8080](http://127.0.0.1:8080) in two tabs. Type a note and press **发布文字**. Drop a file on **选择文件** and use **下载** in the other tab. A local draft may remain in the browser until sent. The screenshot uses fictional content.

Initialize an empty directory **once**. On later starts, activate the environment, set the same `DATA_DIR` and run `python -m app.server`. Stop with Ctrl+C. To share on a trusted LAN, set `LAN_SHARE_BIND_HOST` to your computer’s LAN IPv4 address before starting and open that address on the other device. Restrict access with your firewall.

## Storage and operations

| Setting | Default | Purpose |
| --- | --- | --- |
| `LAN_SHARE_BIND_HOST` | `127.0.0.1` | Address to listen on |
| `PORT` | `8080` | HTTP and WebSocket port |
| `DATA_DIR` | `/data` | Local filesystem with locking and atomic renames |
| `LAN_SHARE_VOLUME_ID` | `lan-share-local` | Marker checked at startup. Keep stable across restarts |
| `MAX_UPLOAD_BYTES` | `10737418240` | Single file limit (10 GiB) |
| `MAX_TOTAL_BYTES` | `107374182400` | Shared storage budget (100 GiB) |

Run one process per data directory. Stop the process before copying the **whole** directory, including hidden files, SQLite databases and attachment folders. Restore into a separate folder and run `DATA_DIR=/path/to/restore python -m app.volume check` before serving it. If a volume fails validation, verify the mount and marker before taking further action.

## Development

```sh
python -B tools/check_web.py
```

The runner uses Node.js 24 and Python in a temporary data directory. It covers uploads and interrupted writes, history paging, storage limits, WebSockets, text conflicts and browser logic. The server uses [aiohttp](https://github.com/aio-libs/aiohttp). The UI has no build step. Older device records are preserved by the storage layer. The legacy device API is disabled.

For bug reports include the Python, Node and SQLite versions and a minimal example with synthetic files. Keep databases, logs containing personal information and shared content private.
