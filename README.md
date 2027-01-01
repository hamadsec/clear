<div align="center">

# Clear

**Your second brain, on your own computer, private by design.**

[![CI](https://github.com/hamadsec/clear/actions/workflows/ci.yml/badge.svg)](https://github.com/hamadsec/clear/actions/workflows/ci.yml)
[![Self-hosted with Docker](https://img.shields.io/badge/self--hosted-Docker-2496ED?logo=docker&logoColor=white)](#why-you-can-trust-it)
[![Early development](https://img.shields.io/badge/status-early_development-F29900)](#status)
[![AGPL-3.0 License](https://img.shields.io/badge/license-AGPL--3.0-9AA0A6)](LICENSE)

<img src="docs/hero.svg" alt="A note, photo or voice note captured on a phone is kept on your own computer, in an everyday store or a separate locked store" width="100%">

</div>

Clear is a single-user, self-hosted, open-source "second brain". You capture notes, photos and voice notes from your phone, and Clear keeps them on a computer you own, with a record of every change.

## Status

> **Early development.** **v0.5.0** can be installed: see [docs/install.md](docs/install.md). You can capture text, photos and voice notes from your phone, and import a folder you already keep (notes, documents, photos), checked file by file and undoable as a unit. Clear stores them, keeps a record of every change and backs them up, encrypted. With an OpenRouter key and a monthly limit you set, Clear can read what it holds and note dates, amounts, people, places and commitments, each with its source words; every interpretation can be undone. Nothing locked is ever sent. A simple page lists what you hold, finds items by their words, in any language, and lists the people and places Clear found in them, each with its items in date order. With a key, Ask answers a question by quoting your own items word for word, each linked to its source. Today and a calendar show what your items ask of you, such as a bill's due date or a reply you are waiting for, each in one of six kinds picked by fixed rules; only a date someone else set enters by itself, and everything else waits for your yes. If you turn it on, your phone gets at most one plain reminder a day, with no words from your items. The install has been tried on Windows with Docker Desktop only. No dates are promised.

## How it works

<img src="docs/how-it-works.svg" alt="A phone reaches Clear's web and api services on your own computer over a private network; they write to separate everyday and locked stores, and a worker reads only the everyday store and sends it to OpenRouter" width="100%">

The private network is [Tailscale](https://tailscale.com), so Clear never has to be opened to the public internet. Locked items get a store of their own so that the parts of Clear that read your material can be kept away from it. The worker is the only part that talks to OpenRouter, and it never gets the locked store. Backups are plain [`age`](https://github.com/FiloSottile/age) files, so getting your data back does not depend on Clear.

## Why you can trust it

| | |
|---|---|
| 🏠 **Runs on your computer** | One port is published, to this computer only, and Tailscale carries it to your phone. No Clear account and no Clear cloud. Only the web front and the worker have a route to the internet; the worker uses its own to send items to OpenRouter, only with your key and only from the layers you allow, and, if you turn reminders on, one encrypted line a day to your phone's push service. See [`compose.yaml`](compose.yaml) and the test that checks it, [`test_mounts.py`](tests/stack/test_mounts.py). |
| 🔒 **Locked means locked** | In [`compose.yaml`](compose.yaml) only the api, the backup and the restore are given the locked store. The worker and the Gmail connector never are. The audit log does note a locked item's id and fingerprint, never its content. |
| 📜 **Everything is recorded** | Every sign-in, capture, retraction and read through the app adds a line to a log that the database refuses to change or delete: [`0001_audit.sql`](engine/src/clear/migrations/audit/0001_audit.sql). The lines are chained together and hold no content: [`audit.py`](engine/src/clear/audit.py). |
| 💾 **Backups you can open** | Encrypted with the standard [`age`](https://github.com/FiloSottile/age) tool by [`backup/run.py`](engine/src/clear/backup/run.py), so you can read them without Clear. |
| 📄 **Open source** | [AGPL-3.0](LICENSE). Every container runs without root, on a read-only file system, and can touch only its own Docker volumes and the files you name in `.env`. Read [`compose.yaml`](compose.yaml) before you start it. |

## Install

You need: a computer that stays on, with Docker; Tailscale on it and on your phone; and a folder for backups, ideally on another disk.

The steps are in [docs/install.md](docs/install.md): download three files from the release, make a backup key, start Clear, set a passphrase and publish it to your phone.

Done. Open the address Tailscale printed (it ends in `.ts.net`) on your phone, sign in and save a note. Then run the two commands under "Check the backup" in [docs/install.md](docs/install.md) to see a backup made and read back.

**To remove it:** run `tailscale serve reset` (it clears everything Tailscale serves from this computer), then `docker compose down -v --rmi all` in the install folder. That deletes Clear's containers, images and all its data. Then delete the install folder, and your backup folder and key if you want nothing left.

## Commands

Run these in the install folder:

| Command | What it does |
|---|---|
| `docker compose exec api python -m clear set-passphrase` | Sets or changes the sign-in passphrase, and signs out every device. |
| `docker compose exec backup python -m clear backup-now` | Makes one backup now. |
| `docker compose exec backup python -m clear restore-drill` | Checks that the newest backup reads back whole. |
| `docker compose run --rm -v "<folder>:/source:ro" import estimate` | Counts and sizes a folder you want to import. Writes nothing. |
| `docker compose run --rm import list` | Lists your imports, newest first. `report <id>` prints one, and `revert <id>` undoes it as a unit. |
| `docker compose exec api python -m clear settings show` | Shows the reading settings: models, provider policy, monthly limit, layers, help contacts. `settings set <name> <value>` changes one. |
| `docker compose exec api python -m clear interpret queue --all` | Lets the held items be read (`--batch <id>` for one import). Run `docker compose exec worker python -m clear interpret estimate --held` first to count and price them; it sends nothing. |
| `docker compose run --rm restore` | Restores a backup into an install that has no data yet. Add `--set <name>` for an older one. |

## Settings

Install-time values are in `.env`; the rest are in `clear.toml`, under the section shown in brackets.

| Setting | Default | What it does |
|---|---|---|
| `CLEAR_BACKUP_DIR` | none, required | The folder your encrypted backups are written to. |
| `CLEAR_PORT` | `8780` | The port Clear answers on, on this computer only. |
| `[install] timezone` | `UTC` | Time zone for the backup time and for dates shown to you. |
| `[backup] time` | `03:00` | When the nightly backup runs. |
| `[backup] keep_nights` | `30` | How many nightly backups to keep. |
| `[backup] drill_weekday` | `sunday` | The day of the weekly check that the newest backup reads back. |
| `[session] days` | `30` | How long a sign-in lasts. |
| `[capture] max_upload_mb` | `50` | The largest single upload accepted, in megabytes. |

Every other setting is in [`.env.example`](.env.example) and [`clear.example.toml`](clear.example.toml), with its default.

## Good to know

- **Clear answers only while your computer is on.** A capture made meanwhile waits on your phone and is sent when Clear is back. Keep the computer plugged in and awake.
- **Without the backup key, no backup can be read.** Keep a copy of `secrets/backup_identity.txt` off this computer, such as in a password manager.
- **A backup on the same disk is lost with that disk.** Point `CLEAR_BACKUP_DIR` at another disk when you can.
- **Only the backups are encrypted.** Your data in the Docker volumes is stored as it is. Turn on your computer's own disk encryption if that matters to you.
- **Five wrong passphrases lock sign-in for 15 minutes.** Wait it out. If you forgot the passphrase, set a new one with `set-passphrase`: that works only from the computer, never from a web page.

## Roadmap

| Phase | What it adds |
|---|---|
| 0 | Proving ground: risky assumptions tested (done) |
| 1 | Foundation: capture, stores, audit log, backup (released in v0.1.0) |
| 2 | Import: notes, PDF and Word files, photos (released in v0.2.0) |
| **3** | **Interpretation: reading your material (released in v0.3.0)** |
| 4 | Search and Ask: answers with quotes |
| 5 | Actions and daily reminders |
| 6 | Screens: an installable web app |
| 7 | Gmail: a read-only connector |
| 8 | Agents: a scoped interface for other tools |
| 9 | Export and a 30-day trial |

## Found a problem?

[Open an issue](../../issues) and say what you saw and what you expected.

## License

[AGPL-3.0](LICENSE)
