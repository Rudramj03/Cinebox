# Cinebox

A small Flask app for uploading, streaming, and downloading your own videos —
two panels, one for Movies and one for Anime. Each panel's storage folder is
configurable from the UI ("Add / Change Folder").

## Stack

- Python 3 + Flask (in `venv/`)
- pm2 as the process manager
- No database — folder config lives in `config.json`, video library is just
  whatever video files sit in each panel's folder
- Torrent downloads use `libtorrent` (the `python3-libtorrent` **system**
  package, installed via apt — not in `requirements.txt`/pip, since prebuilt
  wheels aren't reliably available). `venv/pyvenv.cfg` has
  `include-system-site-packages = true` so the venv can still `import
  libtorrent`. Don't recreate the venv without preserving that setting.

## Running

```bash
pm2 start ecosystem.config.js   # first time
pm2 restart cinebox             # after editing app.py
pm2 stop cinebox
pm2 logs cinebox
```

pm2 launches on server reboot via a systemd unit (`pm2-ubuntu.service`,
installed with `pm2 startup systemd`) that resurrects the process list saved
by `pm2 save`. If you add or remove pm2 processes, run `pm2 save` again so
the saved list stays current.

The Flask app itself listens on **http://0.0.0.0:5000**, but it should not
be accessed directly — nginx sits in front of it as a reverse proxy and
terminates HTTPS. Access the app at:

**https://13-61-25-153.sslip.io/**

(`13-61-25-153.sslip.io` is a free public DNS hostname that resolves to this
server's IP, `13.61.25.153` — used so Let's Encrypt could issue a real
browser-trusted certificate without needing a purchased domain.)

nginx config: `/etc/nginx/sites-available/cinebox.conf`. Plain HTTP requests
on port 80 are redirected to HTTPS. TLS cert is managed by certbot
(Let's Encrypt), renews automatically, expires 2026-10-08 absent renewal.

AWS security group `launch-wizard-1` must allow inbound TCP 80 and 443 for
the site to be reachable from outside the VPC.

## Folders

- Default folders: `library/movies/` and `library/anime/`
- Click **Add / Change Folder** on either panel to point it at a different
  directory (browse existing folders, create a new one, or type an absolute
  path). The app must have write access to whatever folder you pick.
- Supported video extensions: mp4, mkv, avi, mov, webm, m4v, flv, wmv, ts,
  mpg, mpeg.

## Torrents

The **Torrents** tab lets you paste a `magnet:` link and it starts
downloading immediately into `library/torrents/` (configurable via "Add /
Change Folder", same as the video panels). Cards show live progress, speed,
peers, and ETA (polled every 2s while the tab is open).

- Pause/resume a torrent, or remove it (✕ keeps the downloaded files, 🗑
  deletes them too).
- Once a download finishes it keeps **seeding** (uploading to other peers)
  until you remove it — pause or remove it if you don't want that.
- In-progress/seeding torrents are recorded in `torrents_state.json` and
  re-added (with a piece recheck against disk) on process restart, so a
  `pm2 restart` doesn't lose them.
- No inbound BitTorrent port (6881) is opened in the AWS security group, so
  the app only makes outbound peer connections (via DHT/trackers) — this
  works fine as a leech but may mean fewer/slower peers than a fully
  port-forwarded client. Downloaded videos show up automatically in the
  Movies/Anime panels if you point a torrent's folder at one of those.

## Playback notes

Videos are streamed directly (HTTP range requests, so seeking works) rather
than transcoded. mp4/webm play natively in every modern browser. mkv and
some other containers/codecs may not play in-browser depending on the
browser — Download still works for those regardless.

Playback position is remembered per video (saved every few seconds while
playing, stored in `watch_progress.json` — no database). Partially watched
videos get a progress bar on their card and appear in a **Continue
Watching** row at the top of the Movies/Anime panels; reopening one resumes
a few seconds before where you left off. Finishing a video (or watching past
95%) clears it from the row. Videos added in the last 48 hours show a
**NEW** badge.

## Security

There is **no login** on this app — anyone who can reach the port can
upload, watch, download, and delete files. It's intended for a private
network or behind your own access control (VPN, reverse proxy with auth,
firewall rules). Don't expose port 5000 directly to the public internet
as-is.
