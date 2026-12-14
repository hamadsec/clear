<div align="center">

# Clear

**Your second brain, on your own computer. Private by design.**

[![CI](https://github.com/hamadsec/clear/actions/workflows/ci.yml/badge.svg)](https://github.com/hamadsec/clear/actions/workflows/ci.yml)
[![Self-hosted with Docker](https://img.shields.io/badge/self--hosted-Docker-2496ED?logo=docker&logoColor=white)](#how-it-works)
[![Early development](https://img.shields.io/badge/status-early_development-F29900)](#status)
[![AGPL-3.0 License](https://img.shields.io/badge/license-AGPL--3.0-9AA0A6)](LICENSE)

<img src="docs/hero.svg" alt="A text, photo or voice note captured on a phone is kept on your own computer, in an everyday store or a separate locked store" width="100%">

</div>

Clear is a single-user, self-hosted, open-source "second brain". You capture notes, photos and voice notes from your phone, and Clear keeps them on a computer you own, with a record of every change.

## Status

> **Early development.** **v0.2.0** can be installed: see [docs/install.md](docs/install.md). You can capture text, photos and voice notes from your phone, and import a folder you already keep (notes, documents, photos), checked file by file and undoable as a unit. Clear stores them, keeps a record of every change and backs them up, encrypted. Nothing reads them yet: search, filing and answers come in later phases. No dates are promised.

## Install

See [docs/install.md](docs/install.md) for the steps. You need Docker, Tailscale and a computer that stays on.

## How it works

<img src="docs/how-it-works.svg" alt="A phone reaches Clear over a private network; Clear's web and api services on your own computer write to separate everyday and locked stores, which are backed up nightly, encrypted" width="100%">

You open Clear from your phone over a private network ([Tailscale](https://tailscale.com)). It runs on your own computer, in Docker. Locked items go to a separate store, and every night everything is backed up, encrypted.

## Why you can trust it

| | |
|---|---|
| 🏠 **Runs on your computer** | Reachable only over your private network. No telemetry, no account, no cloud service required. |
| 🔒 **Locked means locked** | Locked items are stored apart and are never shown to the parts of Clear that read your material. |
| 📜 **Everything is recorded** | Every capture, retraction and read through the app goes into an append-only log. |
| 💾 **Backups you can open** | Encrypted with the standard [`age`](https://github.com/FiloSottile/age) tool, so you can read them without Clear. |
| 📄 **Open source** | AGPL-3.0. Read the code. |

## Roadmap

| Phase | What it adds |
|---|---|
| 0 | Proving ground: risky assumptions tested (done) |
| **1** | **Foundation: capture, stores, audit log, backup (in progress)** |
| 2 | Import: notes, PDF and Word files, photos |
| 3 | Interpretation: filing your material |
| 4 | Search and Ask: answers with quotes |
| 5 | Actions and daily reminders |
| 6 | Screens: an installable web app |
| 7 | Gmail: a read-only connector |
| 8 | Agents: a scoped interface for other tools |
| 9 | Export and a 30-day trial |

## License

[AGPL-3.0](LICENSE)
