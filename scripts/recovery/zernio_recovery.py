"""PROPOSED operator tool. Not executed against production. No SMU imports.

inspect: GET-only provider checks + read-only database checks.
backup: read-only database snapshot encrypted to an operator-private file.
recover/rollback: require separate approval, explicit --execute and confirmation.
Requires Linux, requests, psycopg2 and openssl. No provider mutations in any mode.
"""
import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from datetime import datetime, timezone
from urllib.parse import urlsplit

FIELDS = ("zernio_profile_id", "zernio_instagram_account_id", "zernio_facebook_account_id")
BASE = "https://zernio.com/api/v1"
PRODUCTION_SHA = "b84ce74b94d280fd24a1bd3512fdae414f668873"
DIRECTORY = Path('/tmp/smu-zernio-recovery')


class ReviewError(RuntimeError):
    """Only static operator-safe messages are allowed here."""


def private_directory(path):
    if not path.exists():
        path.mkdir(mode=0o700)
    info = path.lstat()
    require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) == 0o700, 'Unsafe operator directory; stop.')


def private_read(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o600 and info.st_size <= 1024*1024,
                'Unsafe or oversized operator file; stop.')
        return stream.read(1024*1024 + 1)


def require(ok, message):
    if not ok:
        raise ReviewError(message)


def row(cur):
    cur.execute("SELECT to_jsonb(c) FROM connected_account c WHERE user_id=1")
    rows = cur.fetchall()
    require(len(rows) == 1, "Expected exactly one existing user-1 connection row.")
    return rows[0][0]


def guards(cur, mapping):
    cur.execute('SELECT id FROM "user" WHERE id IN (1,6) ORDER BY id')
    require(cur.fetchall() == [(1,)], "Expected user 1 present and user 6 absent.")
    ids = list(mapping.values())
    cur.execute("""SELECT COUNT(*) FROM connected_account WHERE user_id<>1
        AND (zernio_profile_id = ANY(%s)
        OR zernio_instagram_account_id = ANY(%s)
        OR zernio_facebook_account_id = ANY(%s))""", (ids, ids, ids))
    require(cur.fetchone()[0] == 0, "Cross-user mapping conflict; stop.")


def quiet(cur):
    cur.execute("""SELECT COUNT(*) FROM post
        WHERE status IN ('scheduled','publishing')
        OR (file_type='image' AND status IN ('queued','generating'))""")
    require(cur.fetchone()[0] == 0, "Scheduled/publishing/image work exists; stop.")


def provider(expected=None):
    import requests
    from requests.adapters import HTTPAdapter
    require(os.getenv("ZERNIO_BASE_URL", BASE).strip().rstrip('/') == BASE,
            "Unexpected provider base URL; stop.")
    key = os.getenv("ZERNIO_API_KEY", "").strip()
    require(bool(key), "Provider key missing.")
    with requests.Session() as session:
        session.mount("https://", HTTPAdapter(max_retries=0))
        session.headers.update({"Authorization": "Bearer " + key})

        def get(path, params):
            r = session.get(BASE + path, params=params, timeout=15, allow_redirects=False)
            require(r.status_code == 200, "Provider GET rejected (HTTP %s)." % r.status_code)
            require(r.headers.get("X-Result-Truncated", "").lower() != "true", "Truncated provider inventory.")
            body = r.json()
            require(isinstance(body, dict), "Unexpected provider response shape.")
            require(not body.get("warning") and not (body.get("pagination") or {}).get("nextCursor"),
                    "Incomplete inventory; stop and review pagination.")
            return body

        profiles = get("/profiles", {"name": "SMU user 6", "includeOverLimit": "true"}).get("profiles")
        require(isinstance(profiles, list) and len(profiles) == 1, "Expected one legacy profile; stop.")
        profile = profiles[0]
        require(profile.get("name") == "SMU user 6", "Profile name mismatch.")
        pid = profile.get("_id")
        require(isinstance(pid, str) and bool(re.fullmatch(r"[0-9a-fA-F]{24}", pid)), "Unexpected profile ID.")
        require(not profile.get("isOverLimit"), "Legacy profile is over limit; provider review required.")
        accounts = get("/accounts", {"profileId": pid, "status": "connected", "excludeHidden": "true"}).get("accounts")
        require(isinstance(accounts, list) and len(accounts) == 2, "Expected exactly two healthy visible accounts.")
        found = {}
        for account in accounts:
            platform = account.get("platform")
            require(platform in {"instagram", "facebook"} and platform not in found, "Ambiguous platform selection.")
            parent = account.get("profileId")
            if isinstance(parent, dict):
                parent = parent.get("_id")
            require(parent == pid, "Account profile membership missing or mismatched; stop.")
            aid = account.get("_id")
            require(isinstance(aid, str) and bool(re.fullmatch(r"[0-9a-fA-F]{24}", aid)), "Unexpected account ID.")
            require(account.get("isActive") is not False and account.get("enabled") is not False,
                    "Account disabled/inactive.")
            found[platform] = aid
        require(len(set(found.values())) == 2, "Account IDs collide.")
        result = dict(zip(FIELDS, (pid, found["instagram"], found["facebook"])))
        if expected is not None:
            require(result == expected, "Provider IDs differ from operator-approved IDs.")
        return result


def openssl_crypt(data, password, decrypt=False):
    # Password travels through an anonymous pipe, never argv or an environment variable.
    read_fd, write_fd = os.pipe()
    try:
        os.write(write_fd, password.encode("utf-8") + b"\n")
        os.close(write_fd)
        write_fd = None
        args = [shutil.which("openssl"), "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000", "-md", "sha256"]
        args += ["-d"] if decrypt else ["-salt"]
        args += ["-pass", "fd:%d" % read_fd]
        result = subprocess.run(args, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                pass_fds=(read_fd,), timeout=20, check=False)
        require(result.returncode == 0, "Backup encryption/decryption failed; details suppressed.")
        return result.stdout
    finally:
        os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)


def crypt(data, password, decrypt=False):
    # Encrypt-then-MAC: validate authentication BEFORE invoking CBC decryption.
    if decrypt:
        envelope = json.loads(data)
        require(set(envelope) == {'format','salt','ciphertext','mac'} and envelope['format'] == 2,
                'Unsupported backup envelope.')
        salt = base64.b64decode(envelope['salt'], validate=True)
        cipher = base64.b64decode(envelope['ciphertext'], validate=True)
        require(len(salt) == 32, 'Invalid backup salt.')
    else:
        salt = os.urandom(32)
        cipher = openssl_crypt(data, password)
    key = hashlib.pbkdf2_hmac('sha256', password.encode(), b'SMU-backup-MAC-v2\0' + salt, 400000, 32)
    mac = hmac.new(key, b'SMU-backup-v2\0' + salt + cipher, hashlib.sha256).hexdigest()
    if decrypt:
        require(isinstance(envelope['mac'], str) and hmac.compare_digest(mac,envelope['mac']),
                'Backup authentication failed; wrong passphrase or modified file.')
        return openssl_crypt(cipher,password,decrypt=True)
    return json.dumps({'format':2,'salt':base64.b64encode(salt).decode(),
        'ciphertext':base64.b64encode(cipher).decode(),'mac':mac},sort_keys=True).encode()


def safe_file(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def update(cur, previous, mapping):
    cur.execute("""UPDATE connected_account SET zernio_profile_id=%s,
        zernio_instagram_account_id=%s, zernio_facebook_account_id=%s
        WHERE id=%s AND user_id=1""", tuple(mapping[f] for f in FIELDS) + (previous["id"],))
    require(cur.rowcount == 1, "Unexpected update count.")
    after = row(cur)
    require(all(after[f] == mapping[f] for f in FIELDS), "Mapping verification failed.")
    require({k:v for k,v in after.items() if k not in FIELDS} ==
            {k:v for k,v in previous.items() if k not in FIELDS},
            "An unrelated field changed (possibly a database trigger); rolling back.")
    return after


def main():
    import psycopg2
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("inspect", "backup", "recover", "rollback"))
    parser.add_argument("--profile-id")
    parser.add_argument("--instagram-id")
    parser.add_argument("--facebook-id")
    parser.add_argument("--backup", default=str(DIRECTORY / 'user1.enc'))
    parser.add_argument("--expected-backup-sha256")
    parser.add_argument("--ownership-confirmed", action="store_true")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    writing = args.mode in ("recover", "rollback")
    require(sys.platform.startswith("linux"), "Use the reviewed Linux Render Shell procedure.")
    url = os.getenv("DATABASE_URL", "").strip()
    require(urlsplit(url).scheme in {"postgres", "postgresql"}, "Expected configured PostgreSQL database.")
    password = None
    document = None
    private_directory(DIRECTORY)
    plan_path = DIRECTORY / 'plan.json'
    if args.mode != "inspect":
        require(os.getenv("RENDER_GIT_COMMIT") == PRODUCTION_SHA,
                "Live application revision changed; review before writing.")
        require(sys.stdin.isatty(), "Use an interactive Shell so hidden passphrase entry is available.")
        require(args.ownership_confirmed and (args.execute or not writing),
                "Explicit execution and ownership acknowledgements required.")
        require(bool(shutil.which("openssl")) and bool(args.backup), "OpenSSL and backup path required.")
        require(getpass.getpass("Type APPROVED USER 1 RECOVERY (hidden): ") == "APPROVED USER 1 RECOVERY",
                "Confirmation did not match.")
        password = getpass.getpass("Backup passphrase (20-200 characters, keep securely): ")
        require(20 <= len(password) <= 200 and '\n' not in password and '\r' not in password,
                "Invalid backup passphrase length or line break.")
        if args.mode == "backup":
            require(password == getpass.getpass("Confirm backup passphrase: "), "Passphrases differ.")
        else:
            raw = private_read(Path(args.backup))
            if not args.expected_backup_sha256:
                args.expected_backup_sha256 = getpass.getpass('Paste the backup SHA256 verified on Windows (hidden): ').strip().lower()
            require(args.expected_backup_sha256 and hashlib.sha256(raw).hexdigest() == args.expected_backup_sha256,
                    "Backup digest differs from separately saved original digest.")
            document = json.loads(crypt(raw, password, decrypt=True))
            require(document.get("target_user_id") == 1 and document.get("version") == 1, "Wrong backup target.")
            require(document.get("database_url_sha256") == hashlib.sha256(url.encode()).hexdigest(),
                    "Database connection identity changed; review before rollback.")
            require(document.get('application_sha') == PRODUCTION_SHA and document['original_row']['user_id'] == 1,
                    'Unexpected backup application or row identity.')
            require(set(document['applied_mapping']) == set(FIELDS)
                    and all(isinstance(v,str) and re.fullmatch(r'[0-9a-fA-F]{24}',v) for v in document['applied_mapping'].values())
                    and all(document['original_row'][f] in (None,'') for f in FIELDS),
                    'Invalid recovery mapping or original values.')
    if args.mode == "rollback":
        mapping = document["applied_mapping"]
    elif args.mode in ("backup", "recover"):
        if not any((args.profile_id,args.instagram_id,args.facebook_id)):
            if args.mode == 'recover':
                planned = document['applied_mapping']
            else:
                plan = json.loads(private_read(plan_path))
                require(plan['database_url_sha256'] == hashlib.sha256(url.encode()).hexdigest(), 'Plan database differs.')
                planned = plan['mapping']
            args.profile_id,args.instagram_id,args.facebook_id = (planned[f] for f in FIELDS)
        mapping = dict(zip(FIELDS, (args.profile_id, args.instagram_id, args.facebook_id)))
        require(all(isinstance(v,str) and re.fullmatch(r"[0-9a-fA-F]{24}", v) for v in mapping.values()),
                "All three explicitly reviewed IDs are required.")
        if args.mode == "recover":
            require(mapping == document["applied_mapping"], "IDs differ from the saved backup plan.")
        provider(mapping)
    else:
        mapping = provider()

    conn = psycopg2.connect(url, connect_timeout=10,
        options="-c statement_timeout=10000 -c lock_timeout=3000 -c idle_in_transaction_session_timeout=60000")
    committed = False
    try:
        conn.set_session(readonly=not writing, isolation_level="READ COMMITTED" if writing else "REPEATABLE READ")
        with conn.cursor() as cur:
            if writing:
                # Serializes connection edits, including otherwise unconstrained cross-user mappings.
                cur.execute("LOCK TABLE connected_account IN SHARE ROW EXCLUSIVE MODE")
            before = row(cur)
            guards(cur, mapping)
            if args.mode == "inspect":
                if not plan_path.exists():
                    require(all(before[f] in (None,'') for f in FIELDS), 'Cannot prepare a plan for nonempty mappings.')
                    safe_file(plan_path,json.dumps({'mapping':mapping,
                        'database_url_sha256':hashlib.sha256(url.encode()).hexdigest()},sort_keys=True).encode())
                else:
                    plan=json.loads(private_read(plan_path))
                    require(plan['mapping'] == mapping and plan['database_url_sha256'] == hashlib.sha256(url.encode()).hexdigest(),
                            'Existing plan differs; stop rather than replace it.')
                print(json.dumps({"provider_mapping": mapping, "target_user_id": 1,
                    "target_row_id": before["id"], "existing_mapping_empty": all(not before[f] for f in FIELDS),
                    "cross_user_conflicts": 0, "user_6_exists": False,
                    "profile_membership_verified": True}))
                return
            quiet(cur)
            if args.mode == "backup":
                require(all(before[f] in (None, "") for f in FIELDS), "Target mapping changed; stop.")
                path = Path(args.backup)
                parent = path.parent
                require(parent.is_dir() and not parent.is_symlink(), "Prepare a private backup directory first.")
                info = parent.stat()
                require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700,
                        "Backup directory must be owned by this user with mode 0700.")
                payload = {"version": 1, "target_user_id": 1, "original_row": before,
                    "applied_mapping": mapping, "utc": datetime.now(timezone.utc).isoformat(),
                    "database_url_sha256": hashlib.sha256(url.encode()).hexdigest(),
                    "application_sha": os.getenv("RENDER_GIT_COMMIT", "unavailable")}
                plain = json.dumps(payload, sort_keys=True).encode()
                encrypted = crypt(plain, password)
                require(crypt(encrypted, password, decrypt=True) == plain, "Backup round-trip failed.")
                safe_file(path, encrypted)
                digest = hashlib.sha256(encrypted).hexdigest()
                safe_file(str(path) + ".sha256", (digest + "\n").encode())
                print("Encrypted backup verified; SHA256=" + digest, flush=True)
                print("NO DATABASE WRITES. Securely copy backup and digest off this instance before recovery.")
                return
            elif args.mode == "recover":
                require(before == document["original_row"], "Record changed since backup; stop and review.")
                require(all(before[f] in (None, "") for f in FIELDS), "Target mapping is no longer empty.")
                update(cur, before, mapping)
            else:
                require(before["id"] == document["original_row"]["id"], "Target row was replaced.")
                require(all(before[f] == mapping[f] for f in FIELDS), "Mapping changed since recovery; stop.")
                original = {f: document["original_row"][f] for f in FIELDS}
                update(cur, before, original)
            quiet(cur)
        conn.commit()
        committed = True
        print("COMMITTED: only the three Zernio mapping fields for user 1 were changed.")
    except Exception:
        # A lost commit response can be ambiguous; never automatically rerun.
        print("STOP: operation failed or commit outcome uncertain. Inspect mappings before any retry.", file=sys.stderr)
        raise
    finally:
        if not committed:
            conn.rollback()
        conn.close()


if __name__ == "__main__":
    try:
        main()
    except ReviewError as error:
        print('STOP: ' + str(error), file=sys.stderr)
        sys.exit(1)
    except BaseException:
        # Never print exception messages, SQL parameters, response bodies or connection strings.
        print("STOP: no further action. Diagnostic details suppressed for secret safety.", file=sys.stderr)
        sys.exit(1)
