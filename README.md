# Media Downloader (`youtube-downloader`)

A local web UI and Python CLI for downloading video and audio from YouTube and other supported platforms, built by **Abhimanyu Yadav**.

## Features

- **Local Web UI (`run.py`)**: Paste a single URL to inspect formats and file sizes, or paste multiple URLs (one per line) for concurrent batch downloads.
- **Format & Size Picker**: Categorized **Audio**, **Video**, and **Other** tabs displaying estimated/exact file sizes and codec compatibility hints (`H.264` vs `AV1`/`VP9`).
- **Audio & Subtitle Languages**: Select dubbed audio language tracks (e.g. `hi`, `en`) and optional manual or auto-generated subtitles.
- **Automatic Unique Filenames**: Automatically renames duplicate downloads (`name-1`, `name-2`, ...) instead of overwriting or skipping existing files.
- **Multi-Platform Ready**: Platform switcher with auto-detection for YouTube, Facebook, Instagram, X/Twitter, and general web URLs.
- **Default Output Folder**: Saves downloads to `~/Downloads/youtube-dl` (created automatically if missing).

## Setup

1. Create/activate the Python virtual environment and install in editable mode:
   ```bash
   python3 -m venv venv
   source venv/bin/activate
   pip install -e .
   ```

2. *(Recommended on macOS)* Install `ffmpeg` so HD video+audio streams (`1080p`, `4K`) and MP3 conversions merge properly:
   ```bash
   brew install ffmpeg
   ```

## Usage

### Web UI
```bash
python run.py
```
Opens `http://127.0.0.1:8765/` in your browser. Optional flags:
- `--port <PORT>` — bind a custom port
- `--host <HOST>` — bind a custom host
- `--no-browser` — start without opening a browser tab automatically

### CLI
```bash
youtube-dl "<URL>"
youtube-dl -F "<URL>"
```

## License

Released into the public domain under [The Unlicense](LICENSE).
