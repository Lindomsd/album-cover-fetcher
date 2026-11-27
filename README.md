# Album Cover Fetcher

A small desktop and CLI app for **Ubuntu Linux**, **Windows**, and **macOS** that fills a music library with album-cover JPGs.

Choose the top-level folder holding your albums (or a single album folder), select **Find and save album covers**, and the app will:

1. find each folder that contains audio files;
2. read the album artist and album title from its audio metadata (falling back to folder names such as `Artist - Album` or parent folders for `CD1`/`Disc 1` subfolders);
3. look for verified artwork first via **MusicBrainz + Cover Art Archive** (with automatic rate limiting and edition-tag fallbacks);
4. use **Apple Music/iTunes** as a scored fallback;
5. optionally use **Google Images** via Google's official Programmable Search API as a final fallback; and
6. validate and save the artwork in the matching album folder as **`Album Title.jpg`** (converting PNG/WebP downloads to JPEG automatically when Pillow is installed).

It never changes or deletes audio files. Existing cover files are skipped unless **Refresh covers already in album folders** is selected. Use **Dry run** to preview matches without writing or moving any files, and **Stop** at any time to cancel cleanly.

## Quick start

### Ubuntu / Linux

On Ubuntu, Python's `tkinter` GUI library and `venv` module are packaged separately from `python3`.

1. Install system prerequisites (one time):

```bash
sudo apt update
sudo apt install -y python3-tk python3-venv python3-pip
```

2. Run the launcher from the project folder:

```bash
chmod +x run_ubuntu.sh
./run_ubuntu.sh
```

`run_ubuntu.sh` creates a `.venv` (avoiding Ubuntu's system-Python PEP 668 error), installs `requirements.txt`, and launches the app.

> **Alternative (apt packages only, no pip needed):**
> ```bash
> sudo apt install -y python3-tk python3-mutagen python3-send2trash python3-pil
> python3 app.py
> ```

### Windows

1. Install [Python 3.10 or later](https://www.python.org/downloads/) (keep **tcl/tk and IDLE** checked, and check **Add python.exe to PATH**).
2. Double-click **`run_windows.bat`** (or run it from Command Prompt / PowerShell).

`run_windows.bat` automatically sets up `.venv`, installs `requirements.txt`, and opens the GUI cleanly without leaving an extra terminal window behind.

Or run manually:

```bat
py -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
py app.py
```

## Command-line (CLI) mode

You can also run Album Cover Fetcher headless from a terminal on Ubuntu or Windows (no `tkinter` required):

```bash
python3 app.py /path/to/music --dry-run
python3 app.py /path/to/music
python3 app.py /path/to/music --overwrite --trash-images
```

Run `python3 app.py --help` to see all options (`--cli`, `--overwrite`, `--trash-images`, `--dry-run`, `--google-key`, `--google-cx`).

## Optional: clear older artwork safely

You can select **After saving a cover, move other images in that album folder to Recycle Bin / Trash** (or pass `--trash-images` in CLI mode).

- The sourced cover is saved first as `Album Title.jpg`.
- Only other image files directly inside that same album folder are moved to your operating system's **Recycle Bin / Trash** — not permanently deleted.
- It handles JPG/JPEG, PNG, WebP, GIF, BMP and TIFF files; it does not scan subfolders and never touches your music files.
- If Windows, macOS or Linux denies permission for an image (for example, on certain network shares), that file is kept and the activity log names it. The rest of the library continues.
- You can restore any moved image from Recycle Bin / Trash. To update an existing album-title cover as well, tick **Refresh covers already in album folders**.

The app uses the folder permissions already granted to your account. If your music folder is protected, allow the app (or Python, when running from source) access in your operating system's security settings, then run it again. On Windows, this can be **Windows Security → Ransomware protection → Controlled folder access → Allow an app through Controlled folder access**.

## Reliable sources

- [Cover Art Archive](https://coverartarchive.org/) / [MusicBrainz](https://musicbrainz.org/): community-curated, release-specific music metadata and cover art.
- [Apple Music / iTunes Search API](https://developer.apple.com/library/archive/documentation/AudioVideo/Conceptual/iTuneSearchAPI/index.html): catalogue artwork fallback.
- [Google Programmable Search JSON API](https://developers.google.com/custom-search/v1/overview): optional image-search fallback, used only when the sources above have no cover.

Artwork remains subject to the applicable rights of its owner. This tool is intended for personal music-library organisation.

## Enable Google Images fallback (optional)

The app does **not** scrape Google Images. Instead, it uses Google's supported **Programmable Search JSON API**.

1. Create an image-enabled [Programmable Search Engine](https://programmablesearchengine.google.com/), configured to search the entire web.
2. In Google Cloud, enable **Custom Search JSON API** and create an API key.
3. In the app, paste the API key and the Search Engine ID into the two optional fields (or pass `--google-key` / `--google-cx`, or set `GOOGLE_API_KEY` / `GOOGLE_CSE_ID` in CLI mode).
4. Run the cover search. Google is tried only if MusicBrainz/Cover Art Archive and Apple Music/iTunes do not find an image.

The key and Search Engine ID are kept only for the current session; they are not written into the project or your music folders.

## How folder matching works

A folder counts as an album when it contains supported audio files: MP3, FLAC, M4A/MP4, OGG/OPUS, AAC, WMA, WAV or AIFF/AIF. The app scans the selected folder and all subfolders (while skipping system folders such as `$RECYCLE.BIN`, `System Volume Information`, `.Trash-*`, and macOS `._*` sidecar files).

For best results, ensure a track in each album folder has `Album` and `Album Artist` (or `Artist`) metadata. When tags are missing, the app uses the folder name (recognising `Artist - Album` and `CD1`/`Disc 1` subfolders). Filenames are automatically sanitised for both Windows and Linux (including Windows reserved names like `CON`, `AUX`, and `NUL`).

## Optional: build a standalone executable

On **Windows**:

```bat
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --name AlbumCoverFetcher app.py
```

On **Ubuntu Linux**:

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --name AlbumCoverFetcher app.py
```

The executable will be created in the `dist` folder.

## Limits and privacy

The app sends only artist and album search terms to the public music catalogues. It does not upload your music files. Public services can occasionally have no matching artwork or rate-limit requests; these cases appear in the activity log and do not stop the rest of the library being processed.

## Licence

MIT — see [LICENSE](LICENSE).
