# Media Downloader

A small Flask app that wraps [yt-dlp](https://github.com/yt-dlp/yt-dlp) to download video (MP4) or audio (MP3) from a URL. Intended for personal use on your own machine.

The server binds to `127.0.0.1:5000` only, so it is reachable from this computer and not from the rest of your network.

## Requirements

- Python 3
- [Homebrew](https://brew.sh) (macOS)
- **ffmpeg** — required. yt-dlp uses it to convert audio to MP3 and to merge separate video and audio streams into one MP4. Without it, MP3 and the higher-quality MP4 options will fail.

```bash
brew install ffmpeg
```

## Setup

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

## Run

```bash
./run.sh
```

Then open <http://127.0.0.1:5000> and paste a video link anywhere on the page. It looks the link up, shows what each size weighs, and starts when you click one. The title fills in as the file downloads.

`run.sh` activates the virtual environment and starts `app.py`. Stop it with Ctrl+C.

> **Use `127.0.0.1`, not `localhost`.** On recent macOS the AirPlay Receiver also listens on port 5000, and `localhost` can resolve to it (you will see a blank 403 page). Either open the `127.0.0.1` address above, or turn off System Settings > General > AirDrop & Handoff > AirPlay Receiver.

## Formats

| Value       | Result                          |
|-------------|---------------------------------|
| `best_mp4`  | Best available MP4              |
| `1080p`     | MP4, up to 1080p                |
| `720p`      | MP4, up to 720p                 |
| `mp3`       | Audio only, MP3 320 kbps        |

Any other value is rejected with HTTP 400. When two choices would fetch the very same file, the page shows only the first.

## Stopping and recovering

- **Stop** keeps what has downloaded. **Carry on** picks up from there, for up to an hour.
- If the connection drops, the part you have is kept and the page carries on when you are back online.
- If the app itself is closed, the page waits and looks the link up again once `./run.sh` is running.
- **Save it again** sends the same file to your browser again, for 10 minutes after the first time.

## Notes

- Files are written to `downloads/` and deleted 10 minutes after they reach your browser, when you move on to another link, or when the app stops. Downloads nobody collects are deleted after an hour.
- Full errors are logged in the terminal running the app; the browser is told which kind of problem it was.
- Only http(s) URLs are accepted, requests must be addressed to `127.0.0.1` or `localhost`, and at most 2 downloads run at once.
- `requirements.txt` installs `yt-dlp[default]`, which includes `certifi`. This matters for the python.org build of Python, which ships without a CA bundle and otherwise fails every HTTPS request with `CERTIFICATE_VERIFY_FAILED`.
- yt-dlp may warn that no JavaScript runtime was found. YouTube works without one, but some formats can be missing. `brew install deno` removes the warning.
- yt-dlp breaks when sites change. If downloads start failing, upgrade it: `source venv/bin/activate && pip install -U yt-dlp`, then update the pin in `requirements.txt`.
- The typeface, [Schibsted Grotesk](https://github.com/schibsted/schibsted-grotesk), is bundled in `static/fonts` (SIL Open Font License), so the page loads nothing from the internet.
- Only download content you have the right to download.

## Tests

```bash
python -m unittest discover tests
```

They use a stand-in for yt-dlp, so they need no network.
