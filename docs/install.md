# Install Clear

Clear runs on a computer you own, in Docker, and you open it from your phone over a private network. This page takes you from nothing to a running Clear.

Verified on a first install on Windows with Docker Desktop, 2026-12-13. Linux with Docker Engine should work the same way but has not been tried.

## What you need

- A computer that stays on and awake while plugged in (Clear is only reachable while it is running).
- [Docker](https://docs.docker.com/get-docker/) with Docker Compose. On Windows, install Docker Desktop and turn on "Start Docker Desktop when you sign in".
- [Tailscale](https://tailscale.com/download) on that computer and on your phone, signed in to the same account.
- A place for backups: a folder, ideally on another disk.

## What it costs

Clear itself is free. Reading what it holds uses AI models through OpenRouter, paid from your own OpenRouter account, and only up to a monthly limit you set. With no key or no limit, Clear makes no outside calls.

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
   docker run --rm --entrypoint age-keygen ghcr.io/hamadsec/clear-engine:0.5.0 > secrets/backup_identity.txt
   ```

   Windows PowerShell (do not use `>` here: PowerShell 5.1 would save the key in a format the backup cannot read):

   ```
   mkdir secrets
   docker run --rm --entrypoint age-keygen ghcr.io/hamadsec/clear-engine:0.5.0 | Set-Content -Encoding ascii secrets\backup_identity.txt
   ```

   Check the key. This must print a line starting `age1`; an error means the key is bad, so make it again:

   ```
   docker run --rm -v "${PWD}/secrets:/k:ro" --entrypoint age-keygen ghcr.io/hamadsec/clear-engine:0.5.0 -y /k/backup_identity.txt
   ```

   (In a macOS or Linux shell use `"$PWD/secrets:/k:ro"`.)

   Save a copy of `secrets/backup_identity.txt` **somewhere off this computer**, such as a password manager. If this computer is lost and the key is only on it, your backups are unreadable.

   **Make the two AI key files.** Clear reads with OpenRouter keys, kept in `secrets/openrouter_key.txt` (the main key) and `secrets/openrouter_key_2.txt` (the second key, for the embeddings model). Only the worker can read them. Both files must exist before the first start. Leave a file empty if you have no key for it yet: an empty file means "no key", and Clear then reads nothing with that slot.

   macOS and Linux: `touch secrets/openrouter_key.txt secrets/openrouter_key_2.txt`

   Windows PowerShell: `New-Item secrets\openrouter_key.txt, secrets\openrouter_key_2.txt -ItemType File`

   To add a key later, paste it alone on one line into the file with a text editor and run `docker compose restart worker`. Never share these files or put them in a backup folder.

   **Make the push key file.** From 0.5.0 the worker also needs `secrets/push_key.pem`, the key that signs the daily phone reminder. Make the file before the first start. If it is missing, Docker does not stop: on Docker Desktop it makes an empty **folder** of that name instead, and reminders cannot be turned on until that folder is replaced by a file (see "If `push_key.pem` became a folder" below). An empty file means reminders are off; you can make the real key later (see "Actions and reminders").

   Windows PowerShell: `New-Item secrets\push_key.pem -ItemType File`

   macOS and Linux: `touch secrets/push_key.pem`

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

## Let Clear read what it holds

From version 0.3.0 Clear can read what it holds: the text of a note, the words in a photo or a PDF, the speech in a voice note. From that it notes dates, amounts, people, places and things you said you would do, each with the words it came from. Nothing is read until you give it a key and a monthly limit.

### What is sent, and where

- **Only the worker sends anything, and only to [OpenRouter](https://openrouter.ai)**, which passes it to the company running the model. The worker has a network of its own for this, shared with no other part of Clear; the api, which holds your sign-in, has no route to the internet.
- **Only the layers you allow** are sent: `own` and `external` by default. **Locked items are never sent.** The worker is not given the locked store at all.
- What is sent is the item itself: its text, or the photo, PDF or voice note. Clear asks for an answer in a fixed form, checks it, and keeps only what passes. What a model says is never taken as an instruction.
- Items you had before upgrading to 0.3.0 are **held**: none is sent until you queue it (below). What you capture or import after the upgrade is read on its own.

### The two key files

Clear uses two OpenRouter keys, in `secrets/openrouter_key.txt` (the main key) and `secrets/openrouter_key_2.txt` (the second key, for the embedding model that search by meaning uses, from 0.4.0). Both files must exist before Clear starts, and an empty file means "no key". If you installed 0.3.0 or later from the start, you made them in step 4 of "Install". If you upgraded from 0.2.0, make them as "Upgrade" below says.

To put a key in, paste it alone on one line into the file with a text editor and run `docker compose restart worker`. Never share these files or put them in a backup folder.

### See and change the settings

The commands are the same in Windows PowerShell and in a macOS or Linux shell, except where a value is written in JSON (shown for both below). Run them in your install folder.

```
docker compose exec api python -m clear settings show
```

prints every setting. `settings set <name> <value>` changes one; it checks the value first and changes nothing if it is wrong.

**The monthly limit, in US dollars.** Until you set one, nothing is sent. When this calendar month's spend reaches it, reading pauses until the next month. Before each call Clear counts what the call could cost, on the high side, and does not send it if that would go over.

```
docker compose exec api python -m clear settings set interpret.cap_usd 10
```

**The model for each point.** Clear calls a model at three points: `derive` (notes facts from text), `read` (reads a photo or a scanned PDF; `scan_model` is the model for scanned PDFs) and `transcribe` (turns a voice note into text). From 0.4.0 two more are used by search: `choose` (picks which passages answer a question in Ask, and writes a summary when you ask for one) and `embed` (turns passages and questions into search entries by meaning). Each point has a `model` (an OpenRouter model name), a `key_slot` (`main` or `second`) and `enabled` (`true` or `false`). For example:

```
docker compose exec api python -m clear settings set interpret.points.derive.model z-ai/glm-5.3-flash
```

**The provider policy.** Every call tells OpenRouter which providers may take it:

- `zdr` `true`: only providers that keep nothing of what is sent (zero data retention). This is on by default.
- `data_collection` `deny`: no provider that may store or train on what is sent. On by default.
- `ignore`: providers never to use, by OpenRouter's name for them. The default names twelve, among them every provider OpenRouter lists as based in China. Change it to suit you.
- Clear also always asks that a provider supports the fixed answer form (OpenRouter's `require_parameters`); this is not a setting.

To change one field, for example: `settings set interpret.policy.zdr true`.

**The layers a model may read.** `own` and `external` by default; `locked` is refused.

Windows PowerShell (the one built into Windows):

```
docker compose exec api python -m clear settings set interpret.layers '[\"own\", \"external\"]'
```

macOS or Linux: `docker compose exec api python -m clear settings set interpret.layers '["own", "external"]'`

**Who Clear shows you if a note suggests self-harm or suicide.** Clear then shows a short, calm screen with the numbers you set here. Set your local emergency number and one 24-hour crisis line you have checked, with the date you checked them. Three months after that date, Clear's status says they are due for review.

Windows PowerShell:

```
docker compose exec api python -m clear settings set help.route '{\"contacts\": [{\"label\": \"Emergency\", \"number\": \"<your local emergency number>\"}, {\"label\": \"Crisis line\", \"number\": \"<a 24-hour crisis line>\"}], \"reviewed_on\": \"<YYYY-MM-DD>\"}'
```

macOS or Linux: the same, with the JSON in single quotes and no backslashes: `'{"contacts": [...], "reviewed_on": "<YYYY-MM-DD>"}'`.

### Look before anything is read

```
docker compose exec worker python -m clear interpret estimate --held
```

counts the held items, says what reading them involves (text, PDF pages, photos, audio, and what cannot be read) and gives a cost range, deliberately high. It sends nothing. Without `--held` it counts the items waiting to be read. Add `--batch <id>` (an id from `import list`) for the held items of one import. Add `--failed` instead for the items that failed or were rejected, the ones `queue --failed` below would read again.

To check a model and the providers before your own items go, run one point on a made-up sample of your own. The sample must be a file inside the worker's container; its `/tmp` is the place:

```
docker compose exec worker python -c "open('/tmp/sample.txt', 'w').write('A made-up note: lunch with Sam on Friday at noon, about 25 dollars.')"
docker compose exec worker python -m clear interpret try --point derive --file /tmp/sample.txt
```

In Git Bash on Windows, put `MSYS_NO_PATHCONV=1` in front of each of these two commands (for example `MSYS_NO_PATHCONV=1 docker compose exec worker ...`). Otherwise Git Bash turns `/tmp/sample.txt` into a Windows path before Docker sees it.

`try` makes one real call, which counts against your monthly limit, and prints what came back. Nothing it returns is kept. `--point read` takes a picture or a PDF, and `--point transcribe` a sound file.

The `check` line says what Clear's own rules make of the reply. If one fact breaks a rule of its own (for example an amount with no number, a confidence that is not between 0 and 1, or a value longer than 300 characters), that fact is left out and the line says how many were. The other facts are kept. If facts were left out and none is left, the reply is rejected, so an item's earlier interpretation stays. A reply that tries anything outside what Clear allows, or quotes words that are not in the content, is refused whole. Quotes must match the content exactly; only runs of white space, Unicode's composed and decomposed letters, and typographic punctuation (curly quotes, dashes, the ellipsis) count as the same. When the quoted words appear only once, that is where the fact comes from, whatever occurrence number the model gave.

Each derive answer may use up to 8,000 output tokens. Reading a scanned PDF may use 1,500 a page, at least 8,000 and at most 63,000. A scan goes as the whole file in one call, so a PDF of more than 42 pages with any scanned page is not sent: its text pages are still read, and it says its scanned pages were not read, "too long to read in one call". A scan cut short at the largest budget fails at once with that reason, not after retries. Each call is estimated at its full budget, and a call is sent only if that estimate fits in what is left of the monthly limit. Near the end of a month, a large scan whose estimate does not fit pauses reading until you raise the limit or the month turns.

Clear asks each reasoning model to reason lightly: "low", or the nearest effort the model lists in OpenRouter's model list. Reasoning is paid as output, so a model left on its own default can spend the whole answer budget thinking.

### Let the held items be read

```
docker compose exec api python -m clear interpret queue --all
```

queues every held item. `--batch <id>` queues only one import's. Items are read newest first, and the monthly limit still applies.

### Read the failed and rejected items again

```
docker compose exec worker python -m clear interpret estimate --failed
docker compose exec api python -m clear interpret queue --failed
```

The first counts and prices the items that have no interpretation from their last pass (it failed, or every reply was rejected) and sends nothing. The second queues them to be read from their kept originals, newest first; it spends nothing itself, and the worker sends each call only if it fits the monthly limit. An earlier interpretation, if there is one, is replaced only when a new one applies. Items of locked content, of layers you have not permitted, or of an import still in progress are never included. A long scan that failed with "too long to read in one call" is left out, because sending it again cannot help; `queue --failed` prints its id so you can still reinterpret it by hand. The route `POST /v1/interpretation/queue` takes `{"failed": true}` for the same, with exactly one of `all`, `batch_id` or `failed`.

### What you see

Open `/v1/interpretation` at your Clear address (for example `https://<your-name>.ts.net/v1/interpretation`) while signed in. It shows a status line, how many items are in each state, this month's spend and the limit.

- **held**: from before the upgrade; not read until you queue it.
- **waiting**: in line to be read, or to be tried again later (after a provider's error, or a day later if its point is off).
- **done**: read; what it found is kept.
- **nothing to read**: "not read", with the reason, such as a file Clear cannot read, or one too large or too complex to read. It is not tried again.
- **failed**: tried and could not be read, with the kind of error.

The status line says **off** when nothing can be read (for example "off: no key"), and **paused** when reading stopped for a reason you can fix: no monthly limit set, the limit reached, a key refused, the account out of credit, or a setting damaged.

After you change a setting, the status line can take up to a minute to catch up. It shows what the worker found on its last round, and the worker goes round once a minute.

### See one item's interpretation, and undo it

```
docker compose exec api python -m clear interpret show <item id>
```

prints what was read and noted for one item, with each proposal's `id`. An item's id is in `/v1/items` at your Clear address.

Clear has no button yet to undo an interpretation. Until it does, in a browser signed in to Clear, open your Clear address, open the browser's developer console and run:

```
await fetch('/v1/proposals/<proposal id>', {method: 'DELETE'})
```

It removes what that proposal added, as a unit, and brings back what it replaced. Your item itself is not changed.

## Find things: search and Ask

From version 0.4.0 Clear can find what it holds. Open your Clear address on your phone and use the links at the top:

- **My items** lists everything, newest first, with a search box and filters by kind (notes, photos, voice notes, documents, imported). The search finds items by their words, in any language. A word typed in part also finds longer words that contain it, which helps with Finnish. Each match shows a short excerpt with the words marked, cut from the item as it is now. Locked items are found by their words too and are shown in their own group. Word search works with no AI key and sends nothing.
- **Ask** takes a question in your own words. Clear finds the passages that best match it, by words and by meaning, and a model picks the ones that answer it. Clear then shows those passages word for word, each with a link to its item. It never writes an answer of its own. If you press **Summarise**, a model writes a short summary of those quotes, marked as written by AI. Clear checks it first: a number, date, link or quoted phrase that is not in the quotes withholds it. If nothing answers the question, Ask says "Clear holds nothing that answers this."

Ask needs an OpenRouter key, a monthly limit, and the `choose` and `embed` points switched on (see "Let Clear read what it holds"). Search by meaning uses the second key file.

### What is sent, and where

- **Your question, and the passages that best match it, go to the `choose` model**, through OpenRouter, with the same provider policy as reading. Only passages from the layers you allow are sent (`own` and `external` by default).
- **Passages of your items go to the `embed` model** (by default `baai/bge-m3`), once each, to make their search entries by meaning. Your question goes there too, each time you ask.
- **Locked items are never sent.** Locked items are left out of meaning search and Ask. The worker, which does the sending, is not given the locked store.
- Neither your question nor your search words are stored or logged. Clear keeps only a count of each question's passages, its cost and how long it took.

### What a question costs

Clear prices one question as `index status` does: one embedding of the question (up to 200 characters), plus one `choose` call with 20 passages of up to 1,200 characters each and the most answer the call allows, at the prices in OpenRouter's model list and deliberately high. At the default models' prices on 2026-12-31, that comes to **between $0.0003 and $0.0009 a question**. Clear looks first at the items of the past year and those holding a date from 30 days ago onward. If they do not answer the question, it looks through all of them, which costs a second `choose` call. A summary costs about one call more. Every call counts against your monthly limit, and once the limit is reached Ask says "Ask is paused: the monthly limit is reached". Word search still works then.

### See and steer the search index

Clear keeps its search index beside your items and builds it from them. These commands are the same in Windows PowerShell and in a macOS or Linux shell. Run them in your install folder.

```
docker compose exec worker python -m clear index status
```

says how far the index is: how many items and passages it holds, how many have a search entry by meaning, how many are waiting, and what a question costs.

```
docker compose exec worker python -m clear index estimate --held
docker compose exec worker python -m clear index queue --held
```

After an upgrade to 0.4.0, the items you already had wait for your yes before their passages are sent to the `embed` model. The first command counts those passages and their characters and gives a cost range, deliberately high. It sends nothing. The second queues them, and the worker makes their search entries in its next rounds, within your monthly limit. Without `--held`, `index estimate` counts every passage that has or will have an entry by meaning. That is what a rebuild would spend.

```
docker compose exec worker python -m clear index rebuild
```

empties the index, and the worker builds it again from your items. Words come back first, then the entries by meaning, which are paid again. If that could cost more than $0.05, it says so and changes nothing. Run it again with `--yes` to go ahead. You need a rebuild only after changing the `embed` model: entries of two models are never mixed, so until you rebuild, Ask finds by words only and says so.

### What the status says

`GET /v1/status` at your Clear address, My items and Ask all say where search stands:

- **words and meaning**: everything is searchable, by words and by meaning.
- **catching up**: Clear has items it has not indexed yet. This happens just after an upgrade, after a rebuild, or while a large import is read. Until it has caught up, Clear never says it holds nothing. It says "Search is still catching up" instead.
- **meaning entries waiting for your yes**: words are searchable, but the items you had before the upgrade have no search entries by meaning yet. Run `index estimate --held`, then `index queue --held`, as above.
- **words only: …**: search by meaning is paused, with the reason. For example, there is no key, the limit is reached, or the entries were made by another model.

## Actions and reminders

From version 0.5.0 Clear notices what your items ask of you: a bill to pay, a reply you are waiting for, a choice to make. It shows these as actions in **Today** and the **Calendar**. If you turn it on, it can also send one short reminder a day to your phone. Actions need reading switched on (see "Let Clear read what it holds"): the `derive` model proposes the next step and its dates, and Clear's own code decides the rest.

### The six kinds

Every action has one of six kinds. Code picks the kind, never a model, by trying these rules in this order. The first rule that fits decides:

1. **It waits for something to happen first.** It is not due yet, and it waits. When you press **Start now**, the rules below give its kind.
2. **Just know**: a date with nothing for you to do.
3. **Waiting on**: someone else owes the next move.
4. **Decide**: a choice to make.
5. **Must do**: a due date and a consequence.
6. **Errand**: a short errand.
7. **Good for me**: your own step with a day to start.
8. **A wish**: your own wish with no day to start. It is not put in Today. It stays visible on its item.
9. **Nothing else fits**: a dated step becomes a Must do, shown with "the item does not say" as its consequence. An undated one becomes an Errand, the kind that keeps asking.

Each action says which rule put it there, under **Why**.

### What enters on its own, and what waits

Only one sort of action enters Today on its own: a **Must do** or **Just know** whose date someone else set, such as a bill's due date or an appointment. Four more conditions must hold:

- Clear read that date as a date in the same item.
- The item shows no sign of trying to give Clear instructions.
- The date was not already past when Clear first saw it.
- The item is neither locked nor flagged with a sign of risk.

Everything else is marked **Proposed by Clear** and waits for you to accept it. Locked items never produce an action. Items with a sign of risk are kept out of Today, the Calendar and every reminder.

### Today, Calendar and Reminders

Open your Clear address on your phone and tap **Today**.

- **Today** shows at most four actions. Each has its kind, one date line ("Due Monday 4 January 2027", "Late since …", "Waiting since …") and "Proposed by Clear" where that applies. When nothing is due in the next three days, Today says so and stops there.
- **Go through them one at a time** shows one action at a time, with the words it came from and a link to its item. An action shows at most four buttons:
  - a proposal: **Accept**, **Change**, **Later** and **Not for me**;
  - an open action: **Done**, **Drop**, **Later** and **Change kind**;
  - an action waiting for something to happen first: **Start now** and **Not for me**.

  **Skip for now** moves on without deciding.
- **Calendar** (linked from Today) shows a month. A day with something on it is tinted, and a late day says "Late". Tap a day to list its actions.
- **Reminders** (linked from Today) has the daily reminder's on/off switch and its time, 08:00 unless you change it. The time zone comes from `clear.toml`.

Clear shows no counts, badges or streaks anywhere.

### Turn on the daily phone reminder

1. **Make the push key**, once. It signs each reminder, so your phone's push service knows the reminder comes from your Clear. The command never shows the key on screen: it writes the key straight into the key file.

   Windows PowerShell (do not use `>` here: PowerShell 5.1 would save the key in a format the worker cannot read):

   ```
   docker compose run --rm --no-deps -T worker push new-key | Set-Content -Encoding ascii secrets\push_key.pem
   ```

   macOS and Linux:

   ```
   docker compose run --rm --no-deps -T worker push new-key > secrets/push_key.pem
   ```

   Then start the worker again, so it reads the new key:

   ```
   docker compose up -d --force-recreate worker
   ```

   An empty `push_key.pem` means reminders are off. To pause them, switch them off on the Reminders page instead. If you ever make a new key, turn reminders on again on each phone.

2. **Add Clear to your phone's home screen.** On an iPhone or iPad you need iOS or iPadOS 16.4 or later. Open your Clear address in **Safari**, tap Share, then **Add to Home Screen**. Apple allows reminders only from the home-screen app, not from a Safari tab.

3. **Turn reminders on from the home-screen app.** Open Clear from its home-screen icon, go to **Today**, then **Reminders**. Tap **Turn on phone reminders on this device** and allow notifications. Tap **Send a test** to check that one arrives. A test does not count as the day's reminder.

4. **Switch the daily reminder on** on the same page, and set its time.

`GET /v1/status` at your Clear address gives the reminder's state in words: `off`, `no push key`, `no phone has turned them on`, `the phone refused the last reminder`, or `on at 08:00`.

#### If `push_key.pem` became a folder

If Clear was started before the file existed, Docker Desktop made an empty folder named `push_key.pem`, and the worker's log says "Reminders are off: the push key file cannot be read (IsADirectoryError)". Replace the folder with a file, then start the worker again:

Windows PowerShell:

```
Remove-Item secrets\push_key.pem
New-Item secrets\push_key.pem -ItemType File
docker compose up -d --force-recreate worker
```

macOS and Linux:

```
rmdir secrets/push_key.pem && touch secrets/push_key.pem
docker compose up -d --force-recreate worker
```

Then make the key as in step 1, if you want reminders.

### What is sent, and where

- **At most one reminder a day**, and only when something falls within the next three days that no reminder has named yet. On other days nothing is sent. If Clear was not running at the time, the reminder is still sent within four hours. Later than that, it is skipped, not sent late.
- **The reminder is one plain line written by Clear's code**, such as "Something in Clear is dated for Monday 4 January 2027." It never holds a word from your items, and it never holds a count.
- **It goes only to your phone's push service**: Apple's for an iPhone, or Google's, Mozilla's or Microsoft's for other browsers. Clear sends to no other address. The line is encrypted with your phone's own keys, so the push service passes it on without being able to read it. The push service sees that a message came, when it came and how big it was. It also sees the contact address in `clear.toml` (`[push] contact`), which is this project's page unless you change it.
- The worker holds the push key. The api never has it and has no route to the internet.

### Proposals for the items you already had

After an upgrade to 0.5.0, Clear proposes actions only for items it reads from now on. To have the items you already had looked at too:

```
docker compose exec worker python -m clear interpret estimate --actions
docker compose exec api python -m clear interpret queue --actions
```

The first command counts the items that hold a promise or a date and gives a cost range, deliberately high. It sends nothing. Each item is read again from its text or its readings: no photo, recording or scan is sent again. The range does not count the new search entries by meaning for the facts that change. Those cost a fraction of a cent at the embedding model's price. The second command queues those items, and the worker reads them in its next rounds, within your monthly limit.

### See and steer the actions

These commands are the same in Windows PowerShell and in a macOS or Linux shell. Run them in your install folder.

```
docker compose exec worker python -m clear actions status
```

says whether the actions are **up to date** or **catching up** (Clear has items it has not yet checked for actions), and when the worker last checked.

```
docker compose exec worker python -m clear actions recheck
```

checks every action again now, against what its items say today. The worker does this by itself once a day, so you need it only if something looks out of date.

## Upgrade

1. Make a backup first:

   ```
   docker compose exec backup python -m clear backup-now
   ```

2. Change `CLEAR_VERSION` in `.env` to the new version.
3. Download the new version's `compose.yaml` from its [release page](https://github.com/hamadsec/clear/releases) over your old one. Keep your `.env` and `clear.toml`.
4. **From 0.2.0 to 0.3.0 or later:** make the two AI key files before you start, or Clear will not start. In Windows PowerShell: `New-Item secrets\openrouter_key.txt, secrets\openrouter_key_2.txt -ItemType File`. In macOS or Linux: `touch secrets/openrouter_key.txt secrets/openrouter_key_2.txt`. Leave them empty for now if you like; see "Let Clear read what it holds". From 0.3.0 the worker also has a network of its own with a route to the internet, for OpenRouter; nothing else changes on your side.
   **From 0.3.x to 0.4.0:** the new `compose.yaml` adds a private network, `askline`, that joins only the api and the worker. The api uses it to pass your questions to the worker. It also gives the api the search index's volume, which the api only reads. Both come with the file, so there is nothing to do on your side. After the upgrade Clear says search is "catching up" while it indexes what you have. Words become searchable first. Meaning search waits for your yes (see "Find things: search and Ask").
   **From 0.4.x to 0.5.0:** make the push key file before you start. If it is missing, Docker Desktop makes an empty folder of that name in its place and starts Clear with reminders off (see "If `push_key.pem` became a folder"). An empty file is fine: it means reminders are off until you turn them on (see "Actions and reminders"). In Windows PowerShell: `New-Item secrets\push_key.pem -ItemType File`. In macOS or Linux: `touch secrets/push_key.pem`. If the file is already there, leave it as it is. After the upgrade, Clear proposes actions only for the items it reads from then on; see "Proposals for the items you already had".
5. Then:

   ```
   docker compose pull
   docker compose up -d
   ```

Your data lives in Docker volumes and is kept. If the new version changes how Clear stores items, it first keeps a copy of each database as it was, beside it, named `….db.pre-migration`. After an upgrade from 0.2.0 every item you had is **held** and nothing is read.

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
