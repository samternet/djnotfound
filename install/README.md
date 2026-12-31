# Install DJ Not Found

How to set it up, step by step. What it is and what it looks like: see the [front page](../README.md).

## What you need

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) on Windows or Mac, or Docker on Linux.
- A folder with music: mp3, m4a, flac, alac, opus, ogg, wav and more.
- About 8 GB of memory, or 16 GB with stem mixes.
- For stem mixes only: an NVIDIA card with at least 4 GB, on Windows or Linux.

## Start it

1. Make a new folder, for example `djnotfound`, and put the files [`compose.yaml`](compose.yaml), [`.env.example`](.env.example) and [`vpn.env.example`](vpn.env.example) in it. To save a file from GitHub, open it and press the download button.
2. Make a copy of `.env.example` and name the copy `.env`.
3. Open `.env` in a text editor and set `MUSIC_FOLDER` and `TZ`. On Windows, write the folder with forward slashes: `D:/Music`.
4. Open a terminal in the folder and run:

   ```
   docker compose up -d
   ```

5. Open <http://localhost:9150>, choose a password for the DJ page and press **Start DJ**.

The first start downloads the app, about 350 MB. Then the DJ studies your songs, about 1 to 2 hours for 3,000 songs. You can press Start DJ after the first few; the mixes get more varied as more songs are ready.

> **Two things to know**
>
> - **Choose the password right after the first start.** Whoever opens the DJ page first chooses it, and whoever has it can delete songs. Each browser asks for it once. Even with a password, never put port 9150 on the internet.
> - A song you delete on the page moves to a folder named `.dj-trash` inside your music folder. Nothing is erased until you empty it yourself.

## Listen on your phone

Find your computer's address (Windows: run `ipconfig` and look for "IPv4 Address", such as `192.168.1.50`). On the same Wi-Fi, open `http://192.168.1.50:9150`. If it doesn't open, allow Docker through your computer's firewall for private networks.

## Play on a speaker

A smart speaker, or Home Assistant, can't type the password. Set `STREAM_KEY` in `.env` to a long random key of letters and numbers, and run `docker compose up -d`. Then give the speaker `http://192.168.1.50:9150/stream.mp3?key=your-key`. Whoever has the key can listen, but can't control the DJ.

## Guests and the TV

Start a party on the DJ page. Guests scan the QR code, or type the code shown on the DJ page, and then give their name. For the TV, open `http://192.168.1.50:9160/tv` and allow the screen on the DJ page.

Open the DJ page by your computer's address, not `localhost`, so the QR code works on phones. Or set `PARTY_URL` in `.env`. Guests have to be on your Wi-Fi, unless you switch on the extra "public".

## Extras, all in `.env`

The extras are off until you switch them on. After any change in `.env`, run `docker compose up -d` again.

**Stem mixes.** The DJ splits songs into drums, bass, vocals and the rest, for smoother and more creative mixes. It also listens to each song to sort it into a genre. Set `COMPOSE_PROFILES=stems`. The first start downloads about 5 GB, and then about 1 GB of AI models. Splitting takes roughly 7 hours per 1,000 songs, depending on your card, and pauses while someone listens. It needs up to about 16 GB of disk per 1,000 songs.

This extra is meant for home: one of its AI models is for non-commercial use only, and the terms of another are unclear. In a business, leave it off.

If you have an **RTX 50** card, also set `RTX50=yes`.

**YouTube links.** Paste a link on the DJ page and the song joins the queue. It is deleted after it has played. Set `COMPOSE_PROFILES=youtube`, or `stems,youtube` for both. Downloading is against YouTube's terms, so that is your decision.

**A VPN for the YouTube downloads.** See [Set up a VPN](#set-up-a-vpn).

**Guests from anywhere.** Without this, guests have to be on your Wi-Fi. With a free Cloudflare account and a web address of your own:

1. In Cloudflare, create a tunnel and copy its token.
2. In the tunnel, add your address, for example `party.example.com`, and send it to `http://party-requests:9160`. Never send anything to `dj-not-found`.
3. In `.env`, set `TUNNEL_TOKEN` to the token and `PARTY_URL` to `https://party.example.com`, and add `public` to `COMPOSE_PROFILES`.

Only the guests' page is on the internet then, and it shows nothing without your party code.

## Set up a VPN

You can skip this. Without a VPN, YouTube downloads use your normal connection. With one, only those downloads go through it: not your music, not the stream, not your guests. You need the extra `youtube` for it to do anything.

### If you have no VPN running yet

The app comes with a VPN program called gluetun. You bring the account.

1. Get an account with a VPN provider [from this list](https://github.com/qdm12/gluetun-wiki/tree/v3.41/setup/providers). Click your provider there: the page shows which details it needs.
2. In the folder with `compose.yaml`, make a copy of `vpn.env.example` and name the copy `vpn.env`.
3. Sign in on your provider's website and find those details. For most providers this is a WireGuard key, on a page named "WireGuard" or "Manual setup". Some use a username and password for OpenVPN, which are often not the ones you sign in with.
4. Open `vpn.env` in a text editor and fill them in. For Mullvad it looks like this:

   ```
   VPN_SERVICE_PROVIDER=mullvad
   VPN_TYPE=wireguard
   WIREGUARD_PRIVATE_KEY=your-key
   WIREGUARD_ADDRESSES=10.64.0.2/32
   ```

5. In `.env`, add `vpn` to the extras, for example `COMPOSE_PROFILES=youtube,vpn`.
6. Run `docker compose up -d` and wait a minute.
7. On the DJ page, tap the gear, then **App settings**, and press **Test VPN**. It names the country YouTube sees.

Keep `vpn.env` to yourself: your key is in it.

### If you already run a VPN in Docker

It needs a web (HTTP) proxy. In gluetun, set `HTTPPROXY=on` and publish its port with `8888:8888/tcp`.

1. In `.env`, set `VPN_PROXY` to its address. On the same computer that is `host.docker.internal:8888`, on another one for example `192.168.1.20:8888`. Leave `vpn` out of the extras.
2. Run `docker compose up -d`, then press **Test VPN** as above.

### If the VPN stops working

If YouTube refuses a download, the built-in VPN changes its server and tries again. If it still doesn't work, nothing is downloaded. In **App settings** you can choose your normal connection for that case, or switch the VPN off.

## Everyday commands

| To do this | Run this in the folder |
| --- | --- |
| Stop | `docker compose down` |
| Start again | `docker compose up -d` |
| See what it is doing | `docker compose logs -f dj-not-found` |
| Update | `docker compose pull`, then `docker compose up -d` |
| Choose a new password | `docker compose exec dj-not-found rm /data/login.json`, then open the DJ page |
| Switch an extra off | `docker compose down`, change `.env`, then `docker compose up -d` |

With a new version, also replace `compose.yaml` with the new one, and add `--remove-orphans` to `docker compose up -d`. Your `.env` stays as it is.

Your settings, ratings and song analysis are kept when you stop or update. `docker compose down -v` erases them, but never your music.

## If something goes wrong

- **"Set MUSIC_FOLDER"**: there is no `.env` file yet, or it has no `MUSIC_FOLDER` line. Windows may have named the file `.env.txt`.
- **"bind source path does not exist"**: the folder in `MUSIC_FOLDER` isn't there. Check the spelling and the forward slashes.
- **"port is already allocated"**: another program uses the port. Change `DJ_PORT` or `GUEST_PORT` in `.env`.
- **No songs appear**: check `docker compose logs dj-not-found`. On Linux, the music folder must be readable for user 1000, and writable if you want to delete songs from the page.
- **You forgot the password**: see "Choose a new password" above. If `DJ_PASSWORD` is set in `.env`, that one counts.
- **Test VPN says it isn't running**: look at `docker compose logs vpn`. Usually a detail in `vpn.env` is missing or wrong.
- **"could not select device driver nvidia"**: stem mixes are on, but Docker can't see an NVIDIA card. Update the NVIDIA driver, or take `stems` out of `COMPOSE_PROFILES`. On Linux, install the NVIDIA Container Toolkit.
- **Linux and `STEMS_FOLDER`**: create the folder first and give it to user 1000 (`sudo chown 1000:1000 the-folder`).

## Licence

Open source under the [AGPL 3.0](../LICENSE). The software and AI models it uses are listed in [NOTICES.md](../NOTICES.md).
