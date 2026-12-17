# PodLite

A small, text-only podcast player for Android and Windows: no artwork, comments or social feed.

**Features:** follow shows, search, Up Next and custom playlists, auto-play, resume where you left off, Top charts by genre (refreshed daily), Discover suggestions based on the genres you follow, and a one-tap bug report.

## Android
Every push to `main` builds a signed APK on GitHub Actions and attaches it to a new **Release**. Install it on the phone; later builds install over it.

How it keeps playing all night:
- Playback runs in a foreground media service with a notification, a wake lock and a Wi-Fi lock.
- The next episode is pre-queued, so the switch happens without the app waking up.
- Network drops are retried for up to about 20 minutes instead of giving up.
- The first time you play something, it asks to be exempt from battery optimization. On Samsung or Xiaomi phones, also set the app's battery mode to **Unrestricted**.

**Bug report:** tap ⋯ → *Save bug report…*. It bundles the last 5 session logs (heartbeat every minute, every pause, focus loss, error and retry), plus Android's own record of why the app last exited, and opens the share sheet.

Usage: tap an episode to play it. Long-press for *Play next*, *Add to Up Next*, *Add to playlist*, *Mark played* and reordering.

## Windows
Download `PodLite-windows-*.zip` from Releases, or run it from source with Python 3.10+: `cd pc && python run.py`.
Audio playback needs **mpv**: either `winget install mpv`, or put `mpv.exe` next to `PodLite.exe`. The app keeps the PC from sleeping while audio plays.
Use *File → Save bug report…* for the same kind of log bundle.

Keys: Space play/pause · ←/→ skip · Ctrl+N next · q add to Up Next · Shift+Q play next · p add to playlist · m mark played · Ctrl+↑/↓ reorder · [ ] speed · F5 refresh.

## Layout
- `android/` – Kotlin app (Media3/ExoPlayer, SQLite, no other libraries)
- `pc/` – Python/Tkinter app (standard library only, plus mpv)
