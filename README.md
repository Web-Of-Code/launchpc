# LaunchPC

A portable, offline library for your own DRM-free PC games.

**Download:** [latest release](https://github.com/Web-Of-Code/launchpc/releases/latest) · **Platform:** Windows · **Licence:** MIT · **More apps:** [Web of Code](https://github.com/Web-Of-Code)

> The Windows build is not code-signed yet. If SmartScreen warns, choose **More info**, then **Run anyway**.

## Getting started

1. Make an empty folder for your games, on any drive (for example `D:\Games`).
2. Unzip `LaunchPC.exe` into it. That folder is now your library: LaunchPC keeps the games,
   their saves, artwork and play history inside it.
3. Start `LaunchPC.exe`. Drop a game folder on the window, or choose **＋ Add game**.

Move the whole folder to another drive or PC and keep playing: every path inside it is relative.

```
<your library folder>\
  LaunchPC.exe         the app
  library.json         games, playtime, last played
  art\                 covers, heroes, logos
  games\<Game>\        game files
  games\<Game>\Saves\  that game's saves (the old save folders point here)
```

## What it does

- **Adds DRM-free games:** GOG offline installs, itch.io, Humble, your own backups. GOG folders
  keep their launch options, DLC and artwork; anything else is added with the exe you confirm.
  The copy is checked file by file and the original folder is not changed. Installers,
  redistributables, debug symbols and logs can be left out.
- **Keeps saves with the games:** save folders are moved into the library and linked from their
  old place, so a game finds them as before. Backups go to a folder you choose, daily if you like.
- **Plays well on a TV:** Couch mode (F10, `--couch` or the controller's View button) and
  an Xbox controller everywhere. The Xbox button (or View + Menu held 1.5 s, or F9) opens a
  quick menu over a running game: resume, the game's own menu, freeze, volume, close game.
- **Fits each game to the PC:** borderless fullscreen by default, the high-performance GPU,
  a check of this PC against each game's system requirements, and recommended graphics
  levels (written for Unreal Engine games).
- **Looks after the library:** file checks, missing runtimes, unlinked saves, drive space and
  backups in one Library health page; "Free up space" moves files a game does not need aside.

Keys: arrows move, Enter opens a game, P plays it, Esc goes back, Ctrl+K opens the command
palette. On a controller: A, B, Start to play, Y for commands.

## Notes

- No games come with the app. LaunchPC never patches games or removes DRM: a game that needs
  Steam or another client to start will not run from the library.
- Games run offline. When the PC is online, LaunchPC looks up game info, artwork and system
  requirements on the Steam and GOG stores, and save locations on PCGamingWiki.
- After a game is added, LaunchPC asks once for administrator rights to add Windows Firewall
  rules, so games never show the "allow network access" prompt.
- It creates a Start Menu entry for the exe (and "LaunchPC Couch" for Couch mode), so it can be
  pinned. Settings that belong to this PC (backup folder, window size) are kept in
  `%LOCALAPPDATA%\launchpc`.
- Needs the Microsoft Edge WebView2 Runtime, which Windows 10 and 11 already include.
- Third-party projects and their licences: `THIRD-PARTY-NOTICES.md`.

## Built with

Python 3.10, pywebview (Edge WebView2), PyInstaller.

## Build from source

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -t .   # tests (temp folders only)
python -m launchpc app                      # open the window from source
python -m launchpc --library D:\Games build # write LaunchPC.exe into that library
python -m launchpc --help                   # every command-line task
```

From source the library is `--library DIR`, `LAUNCHPC_LIBRARY`, or `%USERPROFILE%\LaunchPC Library`.

```
launchpc/            app package
  __main__.py        command line: python -m launchpc [--library DIR] <command>
  app.py             the window and the API the page calls
  launcher.py        entry point of the packaged LaunchPC.exe
  build.py           packages LaunchPC.exe with PyInstaller
  core/              library logic: library.json, folder and GOG import, saves, playtime,
                     backups, runtimes, artwork, Start Menu shortcut
  engine/            reading GOG and Steam installs, verified copies, save junctions,
                     launching, runtime checks
  ui/index.html      the page shown in the window
assets/brand/        the LaunchPC logo
tests/               automated tests
```

## Licence

MIT. Free, as-is, no warranty.
