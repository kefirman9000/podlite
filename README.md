# PodLite

A small, text-only podcast and internet-radio player for Android and Windows: no artwork, comments or social feed.

![New episodes](docs/screenshots/01-new-episodes.png)

| | |
|---|---|
| ![Show](docs/screenshots/02-show.png) | ![Up Next](docs/screenshots/03-up-next.png) |
| ![Discover](docs/screenshots/04-discover.png) | ![Radio](docs/screenshots/05-radio.png) |

**Night Owl mode** (⋯ → Night Owl mode, or Ctrl+L on Windows; ☽ in the Android tab bar):

![Night Owl mode](docs/screenshots/06-night-owl.png)

*Windows app, default neon-green accent, with the visualizer on. The shows in the screenshots are made-up demo data.*

**Features:** follow shows (tap **+**), search, Up Next and custom playlists, auto-play, resume where you left off, Top charts by genre (refreshed daily), Discover suggestions based on the genres you follow, **internet radio** with favorites, video podcasts with **picture-in-picture**, an optional **visualizer**, a custom **accent color** (neon green by default), **Night Owl mode** (pure black and dim red; on Android it also dims the screen) that can switch on and off **on a schedule**, **save for offline** (the playing episode plus the next few in Up Next are downloaded, so a dropped connection doesn't stop playback), a **home-screen widget**, **in-app updates**, and a one-tap bug report.

## Android
Every push to `main` builds a signed APK on GitHub Actions and attaches it to a new **Release**. Install it on the phone; later builds install over it. Only builds of `main` become releases.

**Signing:** `android/app/podlite.keystore` is the original key, and it is public. When the repository secrets `PODLITE_KEYSTORE_B64` (the private keystore, base64) and `PODLITE_KEYSTORE_PASSWORD` are set, CI rotates the APK to that private key with APK Signature Scheme v3 key rotation: phones on Android 9+ update normally and from then on only accept updates signed with the private key. Keep a backup of the private keystore; without it, the app can't be updated and has to be reinstalled.

How it keeps playing all night:
- Playback runs in a foreground media service with a notification, a wake lock and a Wi-Fi lock.
- The next episode is pre-queued, so the switch happens without the app waking up.
- Network drops are retried for 30 minutes (2 hours when there's nothing to skip to), and the phone is kept awake while a retry waits, so a sleeping phone doesn't miss it.
- When Up Next runs out, auto-play carries on with the next unplayed episode of the same show.
- If headphones or a Bluetooth speaker drop out, or another app or an alarm takes the audio, it resumes by itself when they come back or the other audio stops, within 10 minutes (⋯ → *Auto-resume…* turns this off).
- Until it's exempt from battery optimization, it asks again every few days. On Samsung or Xiaomi phones, also set the app's battery mode to **Unrestricted**.

**Bug report:** tap ⋯ → *Bug report…*. It reads the recent session logs (heartbeat every minute, every pause, focus loss, error and retry, plus Android's own record of why the app last exited) and shows a short plain-text summary: every time playback stopped unexpectedly, the log went silent mid-play, or a retry never ran, with the lines leading up to it. Tap **Copy** and paste it into a chat with Claude. Typing what happened is optional. **Share zip** sends the full logs too.

**Backup / move between phone and PC:** ⋯ → *Export backup* saves `podlite-backup.json`, and *Import backup* on the other device merges it in. Both apps use the same file. It carries your followed shows, played and in-progress episodes with resume points, playlists and Up Next, radio favorites, and your main settings. Nothing already on the device is deleted.

**Widget:** long-press the home screen → Widgets → PodLite. It has ↺ 15s back, ▶/❚❚, and ⏭ next. Play resumes your last episode where you left off, or starts Up Next. Tap the title to open the app.

**Sleep timer:** ⋯ → *Sleep timer* (Android) or ⋯ → *Sleep timer* (Windows): 15 minutes to 2 hours, the end of this episode, or a clock time like 1:00. The last 30 seconds fade out.

**Night Owl schedule:** ⋯ → *Night Owl schedule* (Android) or *Settings* (Windows). Default hours are 22:00–07:00. Switching Night Owl by hand in between still works; the schedule takes over again at the next start or end time.

**Save for offline:** on by default for the playing episode plus the next 2 in Up Next (Wi-Fi only on Android). Saved episodes show *saved* in the list, and files are deleted once they're no longer coming up. Change it in ⋯ → *Save for offline* (Android) or *Settings* (Windows).

**Next:** always plays something: the playlist you're in, then Up Next, then the next unplayed episode of the same show. On radio it moves to your next favorite station.

Usage: tap an episode to play it. Long-press for *Play next*, *Add to Up Next*, *Add to playlist*, *Mark played* and reordering.

## Windows
Download `PodLite-windows-*.zip` from Releases (it unzips to a `PodLite` folder), or run it from source with Python 3.10+: `cd pc && python run.py`.
The release zip includes **mpv**, the audio engine, so it works out of the box. When running from source, it finds mpv installed by winget, scoop, choco or an installer, or you can point it to `mpv.exe`. The app keeps the PC from sleeping while audio plays.
Use *File → Bug report…* for the same summary (Copy) and log bundle (Save zip).

Keys: Space play/pause · ←/→ skip · Ctrl+N next · q add to Up Next · Shift+Q play next · p add to playlist · m mark played · Ctrl+↑/↓ reorder · [ ] speed · F5 refresh.

## Layout
- `android/` – Kotlin app (Media3/ExoPlayer, SQLite, no other libraries)
- `pc/` – Python/Tkinter app (standard library only, plus mpv)
