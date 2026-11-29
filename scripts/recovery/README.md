# Zernio recovery operator review — no production execution authorization

This standalone operator tool is separate from application startup, the security
patch and PR #6. Do not merge this verification branch or deploy it. The only
write-capable tool is explicitly invoked by an operator after separate approval.

Target: existing user 1 connection record at production revision
`b84ce74b94d280fd24a1bd3512fdae414f668873`. User 6 must be absent. Discover exactly
one existing profile named `SMU user 6` and exactly one healthy visible Instagram
and Facebook account with explicit matching profile membership. The administrator
must privately verify the returned IDs identify Emma and Synthoric. Names alone
are not tenant-ownership proof. No automatic adoption across users is allowed.

## Safety review

- No app import, provider POST/PUT/PATCH/DELETE, provider retry, connection flow,
  publication or scheduler call. Provider GETs are fixed to the official HTTPS
  host, redirects disabled and retries zero. Any incomplete/ambiguous inventory,
  missing membership or conflict fails closed.
- Inspect writes only an operator-private plan file; its database transaction is
  read-only. Backup also uses a read-only transaction. Recover requires identical
  original row, current provider mapping and no scheduled/publishing/image work.
- Full original row is encrypted without a plaintext file. OpenSSL AES-256-CBC
  with PBKDF2 is wrapped in encrypt-then-HMAC-SHA256 with an independently derived,
  domain-separated key. MAC is checked before decryption. Passphrases go through
  hidden prompts and anonymous pipes, never argv/environment/logs.
- Directory 0700, files 0600, symlink rejection and bounded reads. Backups are
  exclusive-create, round-trip tested and checksum-verified. Transfer the encrypted
  file off the ephemeral instance before writing the database; keep the passphrase
  separately. Windows helper never receives it.
- Recovery and rollback take a short connection-table write lock (3-second lock
  timeout). Only three mapping fields are updated; all unrelated fields, including
  webhooks, platform preferences, LinkedIn tokens and timestamps, must remain
  identical or the transaction rolls back. Do not change the timestamp to hide
  preservation failures.
- Rollback restores only original mapping values and preserves later unrelated
  changes. It refuses mapping drift, conflicts, active work, changed database
  connection identity or changed application revision. No automatic retry after
  an interrupted or ambiguous commit; inspect first.
- The database quiet checks cannot establish that no synchronous HTTP request or
  remote provider action is running. Arrange a quiet operator window with no
  connection/save/publish/schedule actions. Do not change Render settings here.

## Operator sequence — proposed, not approved to execute in production

Use an existing registered SSH key, verify Render's official regional host key
out of band and use an instance-specific SSH target. Unknown host keys are refused.
Do not add credentials or weaken host verification to make transfer work. Render
supports SFTP-mode SCP on compatible paid services. If the installed Windows SCP
does not support `-s`, stop for a supported client; do not fall back silently.

Keep `Transfer-Recovery.ps1` beside `zernio_recovery.py` on Windows:

```powershell
.\Transfer-Recovery.ps1 Upload
```

The helper prompts for the non-secret Render SSH command, checks runtime 3.14.3,
prepares a private directory, transfers the script and verifies its pinned hash.
It executes no recovery or database operation. Then in the same Render instance:

```bash
python /tmp/smu-zernio-recovery/operator.py inspect
```

Privately confirm IDs, membership and ownership. After explicit approval:

```bash
python /tmp/smu-zernio-recovery/operator.py backup --ownership-confirmed
```

Enter the displayed confirmation and a password-manager-generated 20–200 character
passphrase. Backup does not modify the database. On Windows:

```powershell
.\Transfer-Recovery.ps1 Download
```

It downloads encrypted backup and checksum to
`%USERPROFILE%\Downloads\SMU-Zernio-Recovery`, restricts directory ACLs, refuses
overwrites, verifies the checksum and copies that non-secret checksum to clipboard.
Keep an additional durable encrypted copy. Do not continue if file transfer fails.

Only with production recovery approval:

```bash
python /tmp/smu-zernio-recovery/operator.py recover --ownership-confirmed --execute
```

Use the hidden prompts; paste the Windows-verified checksum, not a new checksum
generated on Render. IDs come from the verified plan/backup, not command editing.
Inspect afterward. Do not click Connect, create a profile or rename the profile.

Approved rollback, if needed, is:

```bash
python /tmp/smu-zernio-recovery/operator.py rollback --ownership-confirmed --execute
```

Rollback cannot retract publications. Any ambiguous commit must be inspected;
never regenerate backup or rerun recovery blindly. Temporary files may disappear
on service restart. If that happens, transfer the saved encrypted backup back to
a verified private directory before a separately reviewed rollback.

## Isolated CI scope

Ubuntu 24.04, Python 3.14.3 and unchanged pinned production requirements.
Disposable PostgreSQL 17 service accessed by Unix socket. All operator/test
processes run in a loopback-only network namespace with synthetic environment
values; no app imports. Mocked Zernio GETs check path, filters, bearer header,
zero retries and disabled redirects. Any actual Requests call is rejected.

The real CLI is driven by pseudo-terminal input through hidden getpass prompts.
Tests cover full encrypted backup/recovery/rollback, unrelated fields for all
users, cross-user collisions, profile membership/ambiguity, incorrect checksum,
wrong password, authenticated tamper detection, write failures, row drift,
database triggers/constraints, lock contention, process exit and real SIGTERM,
lost commit acknowledgment, retry refusal, active jobs and guarded rollback.

These are operator integration checks, not a rerun of the application suite or a
production provider test. PostgreSQL's production major version and actual Render
OpenSSL/client versions remain to be checked read-only before production use.
