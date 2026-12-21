# Install Clear

Clear runs on a computer you own, in Docker, and you open it from your phone over a private network. This page takes you from nothing to a running Clear.

Verified on a first install on Windows with Docker Desktop, 2026-12-13. Linux with Docker Engine should work the same way but has not been tried.

## What you need

- A computer that stays on and awake while plugged in (Clear is only reachable while it is running).
- [Docker](https://docs.docker.com/get-docker/) with Docker Compose. On Windows, install Docker Desktop and turn on "Start Docker Desktop when you sign in".
- [Tailscale](https://tailscale.com/download) on that computer and on your phone, signed in to the same account.
- A place for backups: a folder, ideally on another disk.

## What it costs

Nothing today. Clear makes no outside calls. AI costs arrive with a later version and are yours to cap.

## Install

Commands are for a terminal (PowerShell, Terminal or a Linux shell). Use any folder you like; `~/clear` stands for it below.

1. **Download the install files** from the [latest release](https://github.com/hamadsec/clear/releases/latest) into an empty folder: `compose.yaml`, `default.env.example` and `clear.example.toml`. (GitHub renames `.env.example` to `default.env.example` on the release page.)

2. **Copy the two examples** to your own settings files:

   ```
   cp default.env.example .env
   cp clear.example.toml clear.toml
   ```

   (On Windows PowerShell: `Copy-Item default.env.example .env` and `Copy-Item clear.example.toml clear.toml`.)

3. **Make the backup folder** and mark it as yours. Backups are written only to a folder that holds an empty file named `.clear-backup-target`:

   ```
   mkdir <your-backup-folder>
   touch <your-backup-folder>/.clear-backup-target
   ```

   (Windows PowerShell has no `touch`: use `New-Item -ItemType Directory <your-backup-folder>` and then `New-Item <your-backup-folder>\.clear-backup-target -ItemType File`.)

   Open `.env` and set `CLEAR_BACKUP_DIR` to that folder's full path. On Windows, `C:\Backups\clear` and `C:/Backups/clear` both work. Two other keys are there: `CLEAR_PORT` (default `8780`) and `CLEAR_VERSION`, the version to run. A commented-out one, `CLEAR_IMPORT_REPORTS`, says where the report of each import is written: by default the `import-reports` folder in this install folder, which the first import creates. On Linux, Docker creates that folder owned by root and Clear cannot write into it, so make it yourself before the first import: `mkdir import-reports && sudo chown 10001:10001 import-reports`. Settings such as the time zone and backup time are in `clear.toml`; every line shows its default and is commented out.

4. **Make the backup key.** Backups are encrypted, and without this key none can be read. The key command also prints a `Public key: age1...` line on screen; that is expected, and it is not written into the file.

   macOS and Linux:

   ```
   mkdir secrets
   docker run --rm --entrypoint age-keygen ghcr.io/hamadsec/clear-engine:0.2.0 > secrets/backup_identity.txt
   ```

   Windows PowerShell (do not use `>` here: PowerShell 5.1 would save the key in a format the backup cannot read):

   ```
   mkdir secrets
   docker run --rm --entrypoint age-keygen ghcr.io/hamadsec/clear-engine:0.2.0 | Set-Content -Encoding ascii secrets\backup_identity.txt
   ```

   Check the key. This must print a line starting `age1`; an error means the key is bad, so make it again:

   ```
   docker run --rm -v "${PWD}/secrets:/k:ro" --entrypoint age-keygen ghcr.io/hamadsec/clear-engine:0.2.0 -y /k/backup_identity.txt
   ```

   (In a macOS or Linux shell use `"$PWD/secrets:/k:ro"`.)

   Save a copy of `secrets/backup_identity.txt` **somewhere off this computer**, such as a password manager. If this computer is lost and the key is only on it, your backups are unreadable.

   **Make the two AI key files.** Clear reads with OpenRouter keys, kept in `secrets/openrouter_key.txt` (the main key) and `secrets/openrouter_key_2.txt` (the second key, for the embeddings model). Only the worker can read them. Both files must exist before the first start. Leave a file empty if you have no key for it yet: an empty file means "no key", and Clear then reads nothing with that slot.

   macOS and Linux: `touch secrets/openrouter_key.txt secrets/openrouter_key_2.txt`

   Windows PowerShell: `New-Item secrets\openrouter_key.txt, secrets\openrouter_key_2.txt -ItemType File`

   To add a key later, paste it alone on one line into the file with a text editor and run `docker compose restart worker`. Never share these files or put them in a backup folder.

5. **Start Clear:**

   ```
   docker compose up -d
   ```

   The first start downloads the images. When `docker compose ps` shows the services running, continue.

6. **Set your passphrase.** Run this in your own terminal window (PowerShell or Terminal), since it needs your keyboard. You will be asked twice and nothing is shown as you type:

   ```
   docker compose exec api python -m clear set-passphrase
   ```

7. **Publish it to your phone**, on the same computer:

   ```
   tailscale serve --bg 8780
   ```

   Use the number from `CLEAR_PORT` if you changed it. The command prints your address (it ends in `.ts.net`).

8. **Open that address on your phone**, sign in with the passphrase, and add it to the home screen.

## Check the backup

```
docker compose exec backup python -m clear backup-now
docker compose exec backup python -m clear restore-drill
```

Both should finish with a line saying the backup is complete and the drill passed. Clear also does this by itself every night and every week.

## Bring in what you already have

Clear can import a folder you already keep: Markdown notes, PDF and Word files, photos and anything else. The folder is only read, never changed, and it is shared with Clear only for the one command you run.

### One folder, two batches

Each import is one batch, and a batch is wholly `own` (you wrote it) or wholly `external` (someone else did). You say which with `--layer`; Clear never guesses. `--only` picks which files of the folder go in this batch, by group:

| Group | Files |
|---|---|
| `notes` | Markdown: `.md`, `.markdown` |
| `documents` | `.pdf`, `.docx`, `.doc` |
| `photos` | `.jpg`, `.png`, `.heic` and other pictures |
| `audio` | `.m4a`, `.mp3`, `.wav`, `.ogg`, `.opus` |
| `other` | everything else, such as `.txt`, `.csv` or `.html` |

So a mixed folder goes in as two batches: everything that is not a note as `external`, then the notes as `own`. Only Markdown notes are known to be your own writing. Clear cannot tell who wrote any other file, and anything of unknown origin goes in as `external`. Import the other files **first**: notes link to their pictures and PDFs, and a link is recorded only to a file Clear already holds.

### Look before you import

Share the folder read-only and ask for an estimate. It writes nothing. In Windows PowerShell, from your install folder (keep the quotes; they matter when the path has spaces):

```
docker compose run --rm -v "C:\path\to\folder:/source:ro" import estimate
```

In a macOS or Linux shell: `docker compose run --rm -v "/path/to/folder:/source:ro" import estimate`.

The estimate lists the folder by group, then for the groups chosen (all five unless you add `--only`): how many notes, documents, pictures and other files, how many are already in Clear, where each note's date comes from, how much space it needs against what is free, and about how long it takes. Files not taken by any batch are listed with the reason.

### Import

Other files first, as `external`:

```
docker compose run --rm -v "C:\path\to\folder:/source:ro" import run --name "my files" --layer external --only documents,photos,audio,other
```

Then the notes, as `own`:

```
docker compose run --rm -v "C:\path\to\folder:/source:ro" import run --name "my notes" --layer own --only notes
```

Each shows the estimate and asks you to type `yes`. Nothing shows in Clear until the whole batch is copied and checked. At the end it says how many files were imported, skipped or failed, gives the import's id, and says where its report is: a Markdown file in the `import-reports` folder of your install folder.

If an import stops part way (you press Ctrl-C, or the computer restarts), none of it shows in Clear, and the next `import run` undoes what it left before it starts. Straight after such a stop, `import run` can still say another import is running: if nothing is, wait a minute and run it again.

### See, read and undo imports

```
docker compose run --rm import list
docker compose run --rm import report <id>
docker compose run --rm import revert <id>
```

`list` shows every import, newest first, with its id. `report` prints an import's report. `revert` undoes a whole import after you type `yes`; what you captured since is not touched. Undo the notes before the other files: the notes link into them, and Clear refuses to undo files that a kept note points at.

## Upgrade

1. Make a backup first:

   ```
   docker compose exec backup python -m clear backup-now
   ```

2. Change `CLEAR_VERSION` in `.env` to the new version.
3. Download the new version's `compose.yaml` from its [release page](https://github.com/hamadsec/clear/releases) over your old one. Keep your `.env` and `clear.toml`.
4. Then:

   ```
   docker compose pull
   docker compose up -d
   ```

Your data lives in Docker volumes and is kept. If the new version changes how Clear stores items, it first keeps a copy of each database as it was, beside it, named `….db.pre-migration`.

## Restore on a new machine

1. Do steps 1 to 3 above on the new machine, pointing `CLEAR_BACKUP_DIR` at your backup folder (copy it over, or connect the disk).
2. Put your saved backup key at `secrets/backup_identity.txt`. It must be the same key the backups were made with.
3. Restore into the empty install (it refuses to overwrite existing data):

   ```
   docker compose run --rm restore
   ```

   To pick an older backup, add `--set <name>` (the folder names under your backup folder).
4. Start Clear with `docker compose up -d` and continue from step 7. Your passphrase is restored with your data.

### If the restore stops

The restore says what it could not read back.

- If it says **no database was restored**, nothing usable was written. Run the restore again, adding `--set <name>` to try an older backup.
- If it says **the databases were restored**, Clear holds your data except for the problems named. You can start Clear and keep it. Or start again from an empty install: open a terminal **in the folder of this new installation** (the one with its `compose.yaml` and `.env`) and run:

  ```
  docker compose down -v
  ```

  then run the restore again, with `--set <name>` for an older backup. **Warning:** `down -v` deletes all of Clear's data in the installation of the folder you run it in. Run it only in the new installation, and only to throw away a restore. Your backup folder and key are not touched.

You can also read a backup without Clear: the files are standard [`age`](https://github.com/FiloSottile/age) files.

## Notes for maintainers

Images are published by `.github/workflows/release.yml` when a tag `vX.Y.Z` is pushed, and only if the tag matches the version in `engine/pyproject.toml` and every CI check passes. If a newly published package is private, the account holder makes it public once, per package (`clear-engine`, `clear-web`): on GitHub, open the package, then Package settings, then Danger Zone, then Change visibility, then Public. Without that, `docker compose pull` fails for everyone else.
