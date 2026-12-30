# DJ Not Found

*A DJ for your own music. Nobody is behind the decks.*

Point it at your music folder and press play. DJ Not Found studies every song, picks what comes next and mixes the songs into each other, live, in your browser. Guests ask for songs from their phones, and a TV shows the party.

It runs on your own computer, in Docker. Your music stays with you.

<p align="center">
  <img src="docs/images/dj.png" width="100%" alt="The DJ page during a mix: both songs with their sections, the mix, the queue and the party code">
</p>

## What it does

**Mixes like a DJ.** It finds the tempo, beats, key, sections and loudness of every song. It then lines up the beats, swaps the bass, and picks a moment and a style that suit both songs: a long blend, a drop on a drop, an echo out, a spinback and more. It looks a few songs ahead when it plans, and checks each mix before you hear it.

**Lets guests pick.** Start a party and guests scan a QR code, with nothing to install. They search your library, line up songs, vote to skip, and give a fire to each other's songs. The guest with the most fires is the DJ of the night.

**Makes a show of it on the TV.** Any TV or laptop browser shows what plays, what comes next and what the DJ is doing during a mix. Before a drop it may name a guest the DJ, or pretend to crash. At the end there are awards.

**Doesn't take itself seriously.** Guests get a job interview, a party job, a roast for their song, and things to throw at the TV. The jokes on the TV can be switched off.

**Your colour.** Pick one in App settings, and every page, the TV screen and the 3D sphere change with it.

<p align="center">
  <img src="docs/images/guests.png" width="100%" alt="Four phone screens for guests: joining, the song that plays, adding a song, and the fun page">
</p>
<p align="center"><sub>What guests see on their phones</sub></p>

<p align="center">
  <img src="docs/images/tv.png" width="49%" alt="The TV screen with the song that plays, the next songs and a QR code">
  <img src="docs/images/tv-mix.png" width="49%" alt="The TV screen during a mix, with both songs, the crossfader and the equaliser">
</p>
<p align="center"><sub>The TV between mixes, and during one</sub></p>

<sub>The songs, artists and guests in these pictures are made up.</sub>

## Quick start

You need [Docker](https://www.docker.com/products/docker-desktop/) and a folder with music (mp3, m4a, flac, alac, opus, ogg, wav and more).

1. Make a new folder and put these two files from [install](install) in it: [`compose.yaml`](install/compose.yaml) and [`.env.example`](install/.env.example).
2. Make a copy of `.env.example`, name the copy `.env`, and set `MUSIC_FOLDER` and `TZ` in it.
3. Open a terminal in that folder and run:

   ```
   docker compose up -d
   ```

4. Open <http://localhost:9150>, choose a password and start the set.

You can play after the first few songs are studied. A library of 3,000 songs takes about 1 to 2 hours, and the mixes get more varied as it goes.

> **Open the page yourself first.** It asks you to choose a password, because whoever has it can delete songs. Never put port 9150 on the internet. Guests use a page of their own, without this password.

The **[installation guide](install/README.md)** covers the rest: phones, the TV, passwords, guests from outside your home, updates and what to do when something goes wrong.

## Extras

All of these are off until you switch them on in `.env`.

| Extra | What it adds | What it needs |
| --- | --- | --- |
| `stems` | Splits songs into drums, bass, vocals and the rest, for smoother and more creative mixes. Sorts songs into genres by listening. | An NVIDIA card with at least 4 GB, on Windows or Linux. Meant for home use, see [the licence](#licence). |
| `youtube` | Plays a pasted YouTube link and deletes the file afterwards | Downloading is against YouTube's terms, so that is your call |
| `vpn` | Sends the YouTube downloads, and nothing else, through a VPN | An account with a VPN provider |
| `public` | Lets guests join from anywhere | A free Cloudflare account and a web address of your own |

## How it works

```text
your music folder
      |
dj-not-found ------- studies the songs, plans and mixes the set, streams it on port 9150
      |        \
      |         vocal-splitter, yt-importer     (extras)
      |
party-requests ----- the guests' page and the TV screen. It can only reach the DJ's guest functions
      |
party-screen ------- opens that page on port 9160
```

The analysis, your ratings and your settings live in a Docker volume on your computer. DJ Not Found sends none of it anywhere. Your music folder is only changed when you delete a song on the DJ page, and then the song moves to a folder named `.dj-trash`.

## Known limits

- The stem mixes haven't been tried on RTX 50 cards, and DJ Not Found hasn't been tried on a Mac. Reports are welcome.
- It mixes best with a clear, steady beat. Songs without one get simple fades.
- YouTube changes often, which can break the downloads until yt-dlp catches up.

## Helping out

Bug reports and ideas are welcome in the [issues](https://github.com/samternet/djnotfound/issues). To change the code, start with [CONTRIBUTING.md](CONTRIBUTING.md). What changed in each version is in [CHANGELOG.md](CHANGELOG.md).

## Licence

DJ Not Found is open source under the [GNU Affero General Public License 3.0](LICENSE). You can use, change and share it. If you pass on a changed version, or let others use one over a network, share its source code under the same licence.

The software and AI models from others keep their own licences, listed in [NOTICES.md](NOTICES.md). Two of the AI models that the extra `stems` downloads matter here: the drum model is for **non-commercial use only**, and the authors of the main model say its terms are unclear. In a bar, a shop or any other business, leave `stems` off.

You are responsible for the music you play and download, and for any licence you need to play it in public.
