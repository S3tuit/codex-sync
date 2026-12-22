# codex-sync

Back up Codex CLI conversations on one Linux laptop or pick up the same conversation on a second one. The tool encrypts transcripts, v1 memories and database backups locally using age, then sends them to Google Drive through rclone. GitHub hosts the tool only.

[Install](#install-the-tools) · [Set up the first laptop](#set-up-the-first-laptop) · [Add a second laptop](#add-laptop-b-later) · [Recover after device loss](#recover-after-losing-a-laptop) · [Diagnostics](#transfer-details-and-diagnostics)

**Work on one laptop at a time.** Exit Codex and wait for sync to finish before closing the lid. Push your **project** changes as usual. On the other laptop, pull the project and run `codex resume` in the same project directory. No daily Git operation is needed in this repository.

| Data | Saved on Google Drive | Automatically imported |
| --- | --- | --- |
| Conversations | One encrypted copy of each active and archived transcript, including older work | Active conversations with a completed or aborted turn in the last 30 days, plus any required source transcripts |
| Memories | One encrypted v1 Markdown tree and a separate encrypted setup file | The shared Markdown files, with conflict detection |
| SQLite | Latest and previous daily snapshots per laptop | Never |
| Project files, login credentials, full Codex configuration and local UI preferences | Outside the sync workflow | Never |

The 30 days control **which conversations appear automatically on a new laptop**. Older conversations stay on the original laptop and in the archive. A new turn brings an old active conversation back into scope. The working set uses the archive's encrypted objects directly, so a recent conversation occupies one copy. There is no transcript revision history.

This is an independent project. It uses internal Codex file formats. Check the first restore before enabling unattended transfers. Keep private data, recovery codes and credentials out of this checkout and public issues.

## Install the tools

Use the same Codex account, workspace, provider, CLI version and preferably project paths. The importer targets Linux Codex CLI 0.179.0. Its file layout and locks are internal details. Test handoff again after upgrades. The examples use Fedora, Python 3.11+ with SQLite serialization, Bash, systemd and the default XDG paths.

Run these commands once per laptop. Keep the checkout in place because the executable and automation use symlinks.

```bash
sudo dnf install git python3 age zstd openssh-clients rclone
mkdir -p "$HOME/devspace"
git clone https://github.com/S3tuit/codex-sync.git "$HOME/devspace/codex-sync"
cd "$HOME/devspace/codex-sync"
mkdir -p "$HOME/.local/bin"
ln -s "$PWD/codex_sync.py" "$HOME/.local/bin/codex-sync"
```

**For disaster recovery**, [configure rclone](#use-one-personal-google-account-for-both-laptops) and go directly to [Recover after losing a laptop](#recover-after-losing-a-laptop). You can decrypt with the saved code before creating any new keys or opening Codex.

**For ordinary setup**, initialize the local keys and ensure the sessions directory exists. On a new second laptop, follow the memory setup steps below before first launching Codex.

```bash
mkdir -p "$HOME/.codex/sessions"
"$HOME/.local/bin/codex-sync" init
```

`init` generates a native age identity and an independent Ed25519 signing key under `~/.config/codex-sync/`. The unattended keys are owner-only files without passphrases. Protect the laptop's disk and user account. Your login SSH key is unrelated. [age supports multiple recipients](https://github.com/FiloSottile/age#multiple-recipients), so normal operation never requires retrieving the recovery code.

### Use one personal Google account for both laptops

Choose **Personal** as the OAuth audience in Google Auth Platform. [Google's Personal mode](https://support.google.com/cloud/answer/15544987) lets only the Google account that created the app authorize it. It avoids the seven-day refresh-token expiry that applies to an External app in Testing with Drive access. Access tokens still refresh automatically, and [revoking access or prolonged inactivity](https://developers.google.com/identity/protocols/oauth2#expiration) can require signing in again.

1. **Once for both laptops**, use [Google's Personal mode setup](https://console.cloud.google.com/auth/overview/personal) to create one **Desktop app** OAuth client and enable the Google Drive API. Save the generated client ID and secret securely. If your existing project uses External or Internal, create a separate Personal project. Google fixes this choice at setup.
2. **On each laptop**, run `rclone config`. Create a remote named `gdrive-personal` of type `drive`. Enter the same `client_id` and `client_secret` on both laptops and select `drive.file`. [This scope](https://rclone.org/drive/#drive-file) limits rclone to files created through that OAuth client. Let rclone create the sync folder.
3. Authorize each device separately in the browser using the **same email address** that created the app. Keep each laptop's tokens and rclone configuration local. Check that `rclone lsd gdrive-personal:` succeeds without prompting. An empty listing is normal before the first sync.

## Set up the first laptop

Start with [installation and Drive authorization](#install-the-tools). You can do this with one laptop. If you already have both, see [Add laptop B later](#add-laptop-b-later) for the two-device setup option.

**Close Codex first.** Use a private, unrecorded terminal. Keep access to your password manager and Google account independent of the laptops.

### 1. Save a recovery code

```bash
cd "$HOME/devspace/codex-sync"
rclone lsd gdrive-personal:
"$HOME/.local/bin/codex-sync" setup
```

- `setup` creates a group for this laptop using `gdrive-personal:CodexSessions` and 30 days by default. It makes no upload. Run it once per group. If interrupted after confirmation, check for `~/.config/codex-sync/settings.json` before restarting.
- Save the entire **`CS1.` line** as one private entry in your password manager. It can wrap across several screen lines. Paste the saved value back at the hidden prompt. Setup verifies that the code decrypts a test message. Label the entry with the printed group ID. Close the terminal and clear the clipboard and any clipboard history afterwards.
- The code contains an independent age **private recovery key**, the public keys needed to verify signatures and the remote location. Anyone who obtains the code and the stored files can read the group. Keep it out of chats, Git, screenshots, shell arguments and the Drive folder. The installed profile stores only public information. Each laptop keeps its own private encryption and signing keys locally.
- **Verify you can retrieve the saved code on another device**, such as your phone.
- Keep the original Google OAuth client ID and secret available too. Check that you can sign in to Google after losing the laptops, including [two-step verification recovery](https://support.google.com/accounts/answer/1187538). A recovery code cannot restore access to Drive.

### 2. Upload and check a real restore

```bash
"$HOME/.local/bin/codex-sync" sync
```

Wait for a successful exit. The first run reads **all projects**, including subagent rollouts and archived conversations, shares the supported memory files, and backs up the supported SQLite databases it finds. It compresses, signs and encrypts locally, then downloads uploaded bytes for verification. A first run can take several minutes. Stop and investigate any warnings before relying on it.

Check recovery using the code from your password manager, with Codex still closed. Skip the database commands if no SQLite backup was created. Each destination must be new. Allow space for the decrypted data.

```bash
check_dir="$(mktemp -d "$HOME/codex-check.XXXXXXXX")"
"$HOME/.local/bin/codex-sync" restore "$check_dir/profile" --recovery
"$HOME/.local/bin/codex-sync" restore-db "$check_dir/databases" --recovery
find "$check_dir/profile" -name 'rollout-*.jsonl' | wc -l
cat "$check_dir/profile/memory-settings.toml"
find "$check_dir/databases" -name '*.sqlite'
```

Check the conversation count against the archive count from `sync`. Compare a recent conversation and an older one with their originals using `cmp`. Each restore verifies signatures and checksums, and database recovery runs SQLite's `quick_check`. These directories contain **private plaintext**. Remove the test directories once satisfied.

### 3. Enable automatic transfers

Run from the checkout on each laptop **after verification**.

```bash
cd "$HOME/devspace/codex-sync"
mkdir -p "$HOME/.config/systemd/user"
ln -s "$PWD/systemd/codex-sync.service" "$HOME/.config/systemd/user/"
ln -s "$PWD/systemd/codex-sync.timer" "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now codex-sync.timer
systemctl --user list-timers codex-sync.timer
```

For Bash, add this line once to `~/.bashrc`. Open a new shell and verify `type codex` shows a function.

```bash
source "$HOME/devspace/codex-sync/codex-sync.bash"
```

The user timer syncs at user-manager startup (normally login), every hour on the hour and after missed calendar runs. Transfer failures retry after five minutes. The shell function runs `pull` before launching Codex and `sync` on exit. Direct binary invocations and other clients bypass the Bash function. If you set a custom `CODEX_HOME` or `RCLONE_CONFIG`, give the service the same environment.

**Recovery is limited to successful uploads.** A crash, sudden power loss or offline work can leave newer messages only on the failed laptop. The wrapper allows 60 seconds for the initial pull and still launches Codex on failure. If it warns that the local copy may be stale, stay on the source laptop until its sync succeeds and the other laptop has pulled successfully.

### How unchanged launches work

After a successful check with stable local files, the tool saves a small private record under `~/.local/state/codex-sync/<group>/checked-v1.json`. It remembers fingerprints of local file metadata and of the encrypted object names it actually processed. The next launch checks paths, sizes, file identities and nanosecond modification and change times. It can skip rereading the contents of unchanged transcripts and memories.

- **One laptop enrolled.** Only this laptop can publish signed updates. An unchanged `pull` stays local. A successful local check says nothing about the health of the Drive backup.
- **Two laptops enrolled.** Every launch checks Drive, even if the previous launch was seconds ago. One rclone listing covers the archive, conversation index, memories and memory settings. Each new encrypted object gets a new name. Matching listings let the tool skip downloads. A change triggers the usual verification and import.
- **Exit and hourly runs.** `sync` checks Drive even with one laptop. It checks whether SQLite is due on every run. The first `sync` each UTC day does the regular comparison. A `pull` alone never marks local edits as uploaded.

The first run after upgrading, changed files, a missing record, a conflict or a deferred import can require the regular checks. An offline paired laptop still gets a warning. To bypass the shortcut, use `codex-sync pull --full` or `codex-sync sync --full`. These compare the indexes and local files. For an end-to-end check of the actual archived bytes, use the [recovery test](#2-upload-and-check-a-real-restore).

## Add laptop B later

Adding a recipient changes who can decrypt the data. A new group gets a fresh recovery code and a complete re-encryption. Keep the **old code and old group ID** until you have verified the new group. The old group on Drive stays intact. During migration, allow space for both groups.

1. Close Codex on both machines. Pause the timer on A with `systemctl --user disable --now codex-sync.timer`. Wait for any running transfer to finish. On B, [install the tools](#install-the-tools), run `init` and authorize the same rclone client.
2. Transfer B's **public** `~/.config/codex-sync/device.pub` to A as `~/peer.pub` over a trusted channel. Keep the files named `identity` and `signing` on their original laptop.
3. On A, run each command below in order. **Stop on any error or conflict.** The temporary restore carries forward even conversations that exist only in the old archive. It contains plaintext. The temporary profile has no live databases.

```bash
tool="$HOME/.local/bin/codex-sync"
"$tool" sync
migration="$(mktemp -d "$HOME/codex-migration.XXXXXXXX")"
"$tool" restore "$migration/profile"
"$tool" setup --peer "$HOME/peer.pub" --replace
# Save and confirm the NEW recovery code before continuing.
CODEX_HOME="$migration/profile" "$tool" sync
"$tool" sync
"$tool" restore "$migration/check" --recovery
"$tool" restore-db "$migration/db-check" --recovery
```

4. Verify the archive counts and recovered files. Transfer only A's new **public** `~/.config/codex-sync/settings.json` to B as `~/codex-sync-public.json`. On B, run the following and compare the printed group ID with A's. Stop if they differ.

```bash
tool="$HOME/.local/bin/codex-sync"
"$tool" join "$HOME/codex-sync-public.json"
"$tool" restore-memories "$HOME/codex-memory-check"
cat "$HOME/codex-memory-check/memory-settings.toml"
```

5. [Configure v1 memories](#memory-setup-and-conflicts) on B. Run `"$tool" pull` on B and check it finishes successfully. Pull the project, open Codex and log in normally. Resume a recent conversation, add a recognizable turn and exit. Run `"$tool" sync` on B and `"$tool" pull` on A. Verify B's turn on A. Try `codex resume --all` or `codex resume SESSION_ID` if the picker is empty.
6. Re-enable A's timer with `systemctl --user enable --now codex-sync.timer`. [Enable automation](#3-enable-automatic-transfers) on B. Remove the private migration and memory check directories after verification. The tool leaves old groups alone. Only retire an old group manually once you have verified the new recovery code and no longer need its per-device database backups.

If both laptops are available from the beginning, install the tools and run `init` on both laptops, exchange B’s public file as in step 2, then run `setup --peer "$HOME/peer.pub"` on A in the first setup step and go straight to step 4 after the first upload and recovery check. If replacing an already enrolled device, create a fresh group on the survivor using the same migration procedure. A replacement laptop gets new local keys.

## Recover after losing a laptop

If a healthy enrolled laptop remains, run `restore` there without `--recovery` or follow the replacement procedure above. **If both are gone**, use the tools, the original Google account and OAuth client, and the saved recovery code. Each command prompts privately. No original laptop, private device key, local cache or existing Codex login is needed.

1. [Install the tools](#install-the-tools) and authorize `gdrive-personal`. Keep Codex closed. Check that `~/.codex` does not already exist. If it does, use a different new destination, inspect the restored files and preserve the existing profile.
2. Restore the entire archive to the fresh profile. Only this explicit recovery operation imports all older and archived transcripts.

```bash
"$HOME/.local/bin/codex-sync" restore "$HOME/.codex" --recovery
cat "$HOME/.codex/memory-settings.toml"
```

3. Check for reported issues, including `unindexed/` from interrupted uploads or a missing index, and `memory-conflicts/` from concurrent writes. A partial recovery returns status 2. Only files that passed verification should be used. Keep the original Drive group until you have accounted for any missing files. Inspect those copies before continuing. [Apply the memory settings](#memory-setup-and-conflicts), restore your project checkouts, sign in to Codex and verify several conversations. If your rclone name changed, pass `--remote NEW_NAME:CodexSessions` to the restore command.
4. Database recovery is **optional** and always separate. The commands below export each available laptop's snapshot under `DEVICE_ID/YYYY-MM-DD/` in a new directory. Use the second command only if a previous snapshot exists.

```bash
"$HOME/.local/bin/codex-sync" restore-db "$HOME/codex-databases" --recovery
"$HOME/.local/bin/codex-sync" restore-db "$HOME/codex-previous" --previous --recovery
```

5. Resume normal backups after checking the restored profile. With Codex closed, run `init`, then follow [the one-laptop setup](#1-save-a-recovery-code) to create and verify a new group. The recovery key can decrypt the old group. Only the original laptops held its trusted signing keys.

### Why keep the transcripts and databases separately?

A rollout is the JSONL file Codex uses to replay the conversation. On the tested CLI, `state_5.sqlite` contains thread metadata and paths. `thread_history_1.sqlite` contains actual messages and other items for some threads, with incomplete coverage. Use the transcripts first for disaster recovery. Preserve database exports for inspection or version-specific repair. Replacing a running installation's SQLite files can mix incompatible paths, schema versions or in-progress state.

The first successful full sync per UTC day backs up the available `state_5.sqlite`, `thread_history_1.sqlite`, `turn_metadata_1.sqlite`, `goals_1.sqlite` and `memories_1.sqlite` from the default location or absolute `sqlite_home`. Each database is copied in full using SQLite's [online backup API](https://www.sqlite.org/backup.html), including committed changes in the [write-ahead log](https://www.sqlite.org/wal.html). Each copy is internally consistent. The five backups can represent slightly different moments. Each laptop keeps its latest two successful daily snapshots on Drive. No live SQLite database is ever installed by a pull or sync.

Logs, work queues, credentials, the global history and index files and the full `config.toml` stay local. A populated `remote_control_enrollments` table blocks that day's database bundle to avoid including enrollment secrets. Session and memory sync can still complete. Conversations and memories can themselves contain sensitive data.

## Memory setup and conflicts

This tool supports the v1 Markdown tree under `$CODEX_HOME/memories/`. [Codex can select v2 in a fresh profile](https://learn.chatgpt.com/docs/customization/memories). To avoid ambiguity, use the encrypted `memory-format` file stored on Drive. Full recovery and `restore-memories` both export it as `memory-settings.toml`. Merge the settings into the matching sections of `~/.codex/config.toml` once, with Codex closed. Create the file if absent. Keep existing settings and avoid duplicate TOML sections.

```toml
[features]
memories = true

[memories]
version = "v1"
use_memories = true
```

The shared snapshot covers `MEMORY.md`, `memory_summary.md`, `raw_memories.md` and visible Markdown under `rollout_summaries/`, `extensions/` and `skills/`. Hidden metadata, local Git history, non-Markdown assets and the v2 store stay local. There is no automatic v2 conversion. Explicit v2 configuration blocks memory sync. The tool never rewrites live configuration.

Each laptop remembers the last shared snapshot digest. When only one side changes, its complete set of files wins, including individual file removals. A missing or empty local tree cannot erase the shared collection. If both sides changed independently, the tool keeps the live local tree and the remote version, saves private copies under `~/.local/state/codex-sync/<group>/memory-conflicts/` and reports a conflict. The adjacent `memory-conflict.json` identifies the copies by hash.

Close Codex, pause work on the other laptop and compare the copies. **Choose one** on the laptop reporting the conflict.

- `~/.local/bin/codex-sync resolve-memories local` publishes that laptop's reviewed tree.
- `~/.local/bin/codex-sync resolve-memories remote` installs the reviewed Drive tree.

If either side changed after the report, sync and review again. To combine both, merge the preserved text into the local tree, run sync again and review the new conflict before choosing `local`. Run a pull on the other laptop afterwards.

## Transfer details and diagnostics

| Command | Effect |
| --- | --- |
| `codex-sync pull` | Check for incoming recent conversations and memories. |
| `codex-sync sync` | Import and publish changes, maintain the archive and back up SQLite when due. |
| `codex-sync restore DIR` | Recover all conversations and memories in a new directory. |
| `codex-sync restore-memories DIR` | Recover just the memory tree and setup instructions. |
| `codex-sync restore-db DIR` | Export per-device databases. Add `--previous` for the preceding snapshots. |

Add `--recovery` to a restore command to use the saved code. Run `codex-sync --help` for all commands. If `~/.local/bin` is outside your PATH, use `"$HOME/.local/bin/codex-sync"` instead.

- A full sync archives complete newline-terminated records, including any saved part of an unfinished turn. Ordinary handoff stops at the last `task_complete` or `turn_aborted` event. A fork may need additional bytes from an older or archived source. The tool leaves local sessions in place, so a recently deleted file can return on a pull.
- Changed files are compressed with zstd, signed with a pinned device key and encrypted with age. Drive sees object types, group and device identifiers, counts, timing and sizes. Conversation paths and contents are encrypted. Deletion or rollback of the whole Drive folder is outside this protection.
- Changed conversations transfer in full. An encrypted index selects recent conversations and points to one current object per thread. Superseded objects are retired after verification. Interrupted transfers can leave extra ciphertext until a retry. [Drive may keep retired files in trash](https://rclone.org/drive/#deleting-files). The tool never empties account trash.
- The importer rechecks bytes under Codex's thread writer lock and accepts a continuation only when the old content is its prefix. A bare resume can append device-specific settings. Displaced settings are saved locally. Independent continuations remain separate. The incoming transcript goes to `~/.local/state/codex-sync/<group>/conflicts/`. Compare it with the local original before resuming.
- Exit codes are 0 for success, 1 for transfer or validation failure, 2 for conflicts or a recovery requiring review, and 3 for busy files. A failure in one category can leave another successfully backed up. Check the output. To pause, disable the timer, remove the Bash source line and open a fresh shell. Let any running transfer finish.

```bash
journalctl --user -u codex-sync.service -n 40
systemctl --user status codex-sync.timer
python3 -m unittest -v
```

The tests use disposable profiles, temporary keys, real age, ssh-keygen, SQLite and zstd, and a local rclone alias. They require no Drive login. On systems allowing user namespaces, run `unshare -Urn python3 -m unittest -v` for additional network isolation.
