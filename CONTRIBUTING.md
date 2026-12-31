# Working on DJ Not Found

Bug reports, fixes and ideas are welcome. For anything bigger than a small fix, please open an issue first, so we can talk about it before you put in the work.

## Where things are

| Folder | Image | Container | What it is |
| --- | --- | --- | --- |
| `app`, `web` | `djnotfound` | `dj-not-found` | the DJ and its page |
| `requests` | `djnotfound-guests` | `party-requests`, `party-screen` | the guests' page and the TV screen |
| `importer` | `djnotfound-youtube` | `yt-importer` | YouTube links |
| `stems` | `djnotfound-stems` | `vocal-splitter` | stem mixes and genre listening, on an NVIDIA card |

In `app`, `analysis.py` studies the songs, `planner.py` chooses songs and mixes, `mixer.py` renders them, `dj.py` runs the set and `party.py` looks after the guests.

## Run your own changes

1. Clone the repository into a folder named `djnotfound`.
2. Make a second folder next to it for your settings, and put your `.env` there. That way nothing private ends up between the code.
3. Add this line to that `.env`, with `:` instead of `;` on Mac and Linux:

   ```
   COMPOSE_FILE=../djnotfound/install/compose.yaml;../djnotfound/compose.build.yaml
   ```

Docker then builds from your code instead of downloading. In your settings folder, build the part you changed and start it. Only that part restarts:

```
docker compose build party-requests
docker compose up -d
```

## Test

These need no music of your own. The first runs all of the Python tests in about 10 minutes. It needs ffmpeg, the packages from `requirements.txt`, `httpx` and `opencv-python-headless`. You can also run one of them alone, such as `python -m tests.login_test`. The last one needs Docker, builds nothing, and uses the images you have.

```
tests/all.sh
tests/smoke.sh
```

`smoke.sh` starts the whole app with six made-up songs on other ports and checks that it mixes them. Stop your own copy first, because the containers have the same names.

## A few house rules

- `requests/web/tv.js` has to run in old TV browsers: no arrow functions, `fetch` or other newer JavaScript.
- Song titles are always shown in full. Wrap them or make them smaller, never cut them off.
- Nothing on a page may delay the sound. The live mix comes first.
- Jokes are about the song or the missing DJ, never about how a guest looks. Real errors stay plain.

By contributing you agree that your work is shared under the project's [licence](LICENSE).

## Release a version

First add the new version at the top of [CHANGELOG.md](CHANGELOG.md): the settings on the DJ page show the newest number in it.

On GitHub, open **Actions → Publish → Run workflow** and type the new version number, such as `1.0.1`. Without a number it only tests.

GitHub builds the parts whose files changed, plays a mix with made-up songs, and releases only if that works. Now and then, tick **Build every part again** to get the newest versions of Python, FFmpeg and the rest.
