"""Read-only checks before the first pilot handoff. See docs/pilot-preflight.md.

--check-bundle verifies a local, clean build without opening a host database.
--inspect-host retains the historical advisor inventory only. --inspect-guard
also requires a separately approved target and current Facebook inbox mapping.
Never import candidate code, contact a provider or grant permission to send.
"""
import ast
from contextlib import closing
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time


ROOT = Path("/opt/china2go-ai")
BACKEND = ROOT / "backend"
DATABASE = BACKEND / "data/app.db"
WORKER_REV = "d680c17fe52f7079042d43c395bcb07cba2aed68"
PRIOR_REV = "fd6285ae48c79bc7c2b6142c6e93eaa1328fbbf9"
RECEIPT = ROOT / ("backups/advisor26-" + WORKER_REV[:8])
# December 26 release receipt and LF-normalized worker source inventory.
HOST = "0d2790b7a588c5d5031b20e577b6c493de7c6ae5c1f742ebd00270de1750a0d9"
ACCOUNT = "fcae243e2e21a062925c3575f9ce4f244c08b6331523e5e55b2829aecd693da5"
SOURCE = "4052d298c974ef79762c8bc66f6fa7cdd15c7f551bde6148bcccfbc8535c510f"
# Independent pins for the second (successful) guard rollout in d2b93b6.
# The failed d3af281f attempt must never be selected as a fallback.
GUARD_REV = "57cb22984fd7d7e936fbaf4f13ea8a6834dfe149"
GUARD_SOURCE = "10db9c5957e2e7b0982c9e2e0287523d5d78b402aa7d29eb12f3574c6a42b0f8"
GUARD_RECEIPT = ROOT / ("backups/guard26-" + GUARD_REV[:8])
GUARD_MOUNTS = "5aa3dfe753067058e9d9cf06f68d90788f229b89d2663a6b441b5bc638269243"
GUARD_RETAINED = "372aa183a1ccc2bbcb5e901b33af2e8b25a6d4e571b44a7080833e99afab1605"
HOOKS = {"live_reply.py", "live_reply_worker.py", "reception_v3/live.py", "reception_v3/worker.py"}
PILOT = {"pilot.py", "pilot_control.py", "pilot_worker.py", "pilot_market.py"}
CATALOGS = {"market-previews.json": {"au", "au_guest", "my", "sg"},
            "market-candidates-20261226.json": {"au_zh", "au_intl", "au_page", "cn_extended"}}
ASSETS = {*CATALOGS, "communication-styles.json", "peach-quotes-en.json"}
DATA = "data/knowledge/china2go/"
APP = "backend/app/"
CANDIDATE = APP + "reception_pilot/"
UNITS = ("china2go-worker", "china2go-api", "china2go-playground", "china2go-cloudflared", "nginx")
INGRESS = {"ai.luoxuecong.asia": 8080, "api.luoxuecong.asia": 8000}


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _unique(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def _local(path):
    """Only regular, local inputs. Do not follow links out of a staged tree."""
    path = Path(path).absolute()
    if path.as_posix().startswith(("//", "/proc/", "/sys/", "/dev/")) or path.resolve() != path:
        raise ValueError
    return path


def _document(path, limit, digest=None):
    path = _local(path)
    if not path.is_file() or path.suffix != ".json" or path.name.startswith(".") or path.stat().st_size > limit:
        raise ValueError
    data = path.read_bytes()
    if digest is not None and sha256(data).hexdigest() != digest:
        raise ValueError
    return json.loads(data, object_pairs_hook=_unique)


def _identity(path):
    """Read the builder's literal assignments without executing the package."""
    values = []
    for node in ast.parse(path.read_bytes()).body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            raise ValueError
        values.append((node.targets[0].id, ast.literal_eval(node.value)))
    return _unique(values)


def check_bundle(directory, expected):
    """Verify a separately pinned guard build and its retained 111 files."""
    root = _local(directory)
    receipt = _document(root / "worker-manifest.json", 1024 * 1024)
    if (receipt["incumbent_revision"] != GUARD_REV or receipt["incumbent_sha"] != GUARD_SOURCE
            or receipt["incumbent_files"] != 115 or sorted(receipt["hooks"]) != sorted(HOOKS)
            or receipt["output_sha"] != expected or fingerprint(receipt["files"]) != expected):
        raise ValueError
    # Enumerate disk first. Never open a filename supplied by the manifest.
    files, retained = {}, {}
    for path in root.rglob("*"):
        name = path.relative_to(root).as_posix()
        if path.is_symlink() or path.resolve() != path or path.name.startswith("."):
            raise ValueError
        if path.is_dir() or name == "worker-manifest.json":
            continue
        if (not path.is_file() or not (name.startswith(APP) and path.suffix in {".py", ".md"}
                                     or name.startswith(DATA) and name[len(DATA):] in ASSETS)):
            raise ValueError
        data = path.read_bytes()
        files[name] = sha256(data).hexdigest()
        if name.startswith(APP) and not name.startswith(CANDIDATE):
            relative = name[len(APP):]
            if relative not in HOOKS | PILOT:
                retained[relative] = sha256(data.replace(b"\r\n", b"\n")).hexdigest()
    required = {APP + name for name in HOOKS | PILOT} | {DATA + name for name in ASSETS}
    required.update(CANDIDATE + name for name in ("__init__.py", "live.py", "worker.py", "market_release.py",
                                                   "markets.py", "build_identity.py"))
    if (files != receipt["files"] or not required <= files.keys() or len(retained) != 111
            or fingerprint(retained) != GUARD_RETAINED):
        raise ValueError
    shared = {k: v for k, v in files.items() if not k.startswith(CANDIDATE)}
    mapping = {}
    for name, markets in CATALOGS.items():
        catalog = _document(root / DATA / name, 8 * 1024 * 1024)
        if not catalog["revision"] or set(catalog["markets"]) != markets:
            raise ValueError
        for key, spec in catalog["markets"].items():
            if (not spec["products"] or not set(spec["products"]) <= catalog["products"].keys()
                    or bool(spec.get("rehearsal_only")) != (key == "cn_extended")):
                raise ValueError
            mapping[key] = name
    if _identity(root / CANDIDATE / "build_identity.py") != {
            "SHARED_DIGEST": fingerprint(shared), "MARKET_FILES": mapping,
            "MARKET_ASSETS": {name: files[DATA + name] for name in ASSETS}}:
        raise ValueError
    return {"output_sha": expected, "files": len(files), "retained": len(retained),
            "assets": len(ASSETS), "markets": len(mapping)}


def observed_status(action, receipt, payload):
    """Surface intervening restarts even if a fresh heartbeat looks healthy.

    Preserve the batch readout and never block a safety stop or drain on an
    unrelated service. The deployment verifier still checks its original pins.
    """
    if action != "status" or not payload.get("ok"):
        return payload
    try:
        current = units()
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        return {**payload, "ok": False, "reason": "process_inventory_unavailable"}
    previous = receipt.get("processes") or {}
    if set(previous) != set(UNITS) or set(current) != set(UNITS):
        return {**payload, "ok": False, "reason": "incomplete_process_inventory"}
    # The deployment deliberately replaces the live worker. Its release and
    # lock are verified separately. Compare the retained services to staging.
    changed = [name for name in UNITS if name != "china2go-worker" and previous[name] != current[name]]
    if changed:
        return {**payload, "ok": False, "reason": "other_process_changed", "changed_units": changed}
    return payload


def units():
    result = {}
    fields = "MainPID,ExecMainStartTimestampMonotonic,ActiveState,NeedDaemonReload,KillSignal,SendSIGKILL,KillMode"
    for name in UNITS:
        raw = subprocess.check_output(
            ["/usr/bin/systemctl", "show", name + ".service", "--property=" + fields],
            stderr=subprocess.DEVNULL, timeout=5, text=True,
        )
        data = dict(line.split("=", 1) for line in raw.splitlines())
        pid, started = int(data["MainPID"]), int(data["ExecMainStartTimestampMonotonic"])
        if pid <= 1 or started <= 0 or data["ActiveState"] != "active" or data["NeedDaemonReload"] != "no":
            raise ValueError
        if name == "china2go-worker" and (data["KillSignal"], data["SendSIGKILL"], data["KillMode"]) != ("2", "no", "mixed"):
            raise ValueError
        result[name] = {"pid": pid, "start_us": started}
    return result


def lock_owner(lines, lock, pid):
    owners = []
    key = (os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino)
    for line in lines:
        fields = line.split()
        if fields[1:4] == ["FLOCK", "ADVISORY", "WRITE"]:
            major, minor, inode = fields[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == key:
                owners.append(int(fields[4]))
    return owners == [pid]


def owns_lock(pid):
    return lock_owner(Path("/proc/locks").read_text().splitlines(), (BACKEND / "data/live-reply.lock").stat(), pid)


def source_inventory(app):
    # Keep the /proc/<pid>/root prefix. resolve() would drop process-only bind mounts.
    files = {}
    for path in app.rglob("*"):
        if "__pycache__" in path.parts or not path.is_file():
            continue
        if path.is_symlink() or path.suffix not in (".py", ".md"):
            raise ValueError
        files[path.relative_to(app).as_posix()] = sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    return len(files), fingerprint(files)


def mounts_match(proc, expected, *, count=11):
    prefix = (BACKEND / "app").as_posix() + "/"
    bound = set()
    for line in (proc / "mountinfo").read_text().splitlines():
        target, flags = line.split()[4:6]
        if target.startswith(prefix):
            if "ro" not in flags.split(",") or target[len(prefix):] in bound:
                return False
            bound.add(target[len(prefix):])
    if len(bound) != count or bound != set(expected):
        return False
    return all(sha256((proc / "root" / (prefix + name).lstrip("/")).read_bytes()).hexdigest() == expected[name]
               for name in bound)


def shared_matches(root, previous):
    """Check retained code, runtime route overrides, knowledge, and web assets.

    Walk fixed roots instead of following arbitrary paths from the receipt.
    """
    count = 0
    match = True
    for rel in ("backend/app", "backend/data/route-packages", "data/knowledge/china2go", "frontend/dist"):
        folder = root / rel
        if not folder.is_dir() or folder.resolve() != folder:
            return False, count
        for path in folder.rglob("*"):
            if "__pycache__" in path.parts:
                continue
            if path.is_symlink():
                return False, count
            if not path.is_file():
                continue
            count += 1
            if str(path) not in previous or path.name.startswith(".env"):
                match = False
                continue
            with path.open("rb") as stream:
                if file_digest(stream, "sha256").hexdigest() != previous[str(path)]:
                    match = False
    return match and count == len(previous) and str(root / "frontend/dist/index.html") in previous, count


def listens(proc, port):
    """Correlate the actual IPv4 loopback listener with the service's file descriptors."""
    sockets = set()
    for fd in (proc / "fd").iterdir():
        try:
            sockets.add(os.readlink(fd))
        except FileNotFoundError:  # unrelated connection closed while listing fds
            continue
    address = f"0100007F:{port:04X}"
    listeners = [parts[9] for row in (proc / "net/tcp").read_text().splitlines()[1:]
                 if (parts := row.split())[1] == address and parts[3] == "0A"]
    return len(listeners) == 1 and f"socket:[{listeners[0]}]" in sockets


def tunnel_matches(text):
    from yaml import safe_load
    pending = set(INGRESS)
    for rule in safe_load(text)["ingress"]:
        host = rule.get("hostname", "")
        if not host or "*" in host:
            if pending:
                return False
        if host in INGRESS:
            if host not in pending or rule.get("path") or rule.get("service") != f"http://127.0.0.1:{INGRESS[host]}":
                return False
            pending.remove(host)
    return not pending


def nginx_matches(snapshot, directory=Path("/etc/nginx")):
    """Match files of the last validated nginx -T dump, including newly matched includes.

    Deliberately no 'nginx -T' invocation on the server. Even config-test opens
    configured log sinks. Re-check active proxy configuration at release time.
    """
    chunks = re.split(r"^# configuration file (.+):[ \t]*\n", snapshot, flags=re.M)
    previous = {Path(name): body.rstrip() for name, body in zip(chunks[1::2], chunks[2::2])}
    if directory / "nginx.conf" not in previous:
        return False
    for path, body in previous.items():
        if not path.is_relative_to(directory) or ".." in path.parts or path.read_text().rstrip() != body:
            return False
        for include in re.findall(r"^\s*include\s+([^;\s]+)\s*;", body, flags=re.M):
            mask = directory / include.strip('"\'')
            if not mask.is_relative_to(directory) or ".." in mask.parts:
                return False
            if not set(directory.glob(mask.relative_to(directory).as_posix())) <= previous.keys():
                return False
    return all(value in snapshot for value in ("ai.luoxuecong.asia", "127.0.0.1:8080", str(ROOT / "frontend/dist")))


def _id(value):
    return type(value) is int and 0 < value < 2**63


def _page(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[1-9][0-9]{0,31}", value))


def page_target(approval, approval_sha, observation, output_sha):
    """Compare independently supplied scope and platform evidence, never names.

    The local binding model does not store Facebook page_id. The caller must
    obtain a fresh, sanitized account-wide Facebook inbox map independently.
    """
    if not isinstance(approval_sha, str) or not re.fullmatch("[0-9a-f]{64}", approval_sha):
        raise ValueError
    target = _document(approval, 4096, approval_sha)
    fields = {"tenant_id", "account_id", "binding_id", "inbox_id"}
    if (set(target) != fields | {"page_id", "market", "output_sha", "incumbent_revision"}
            or not all(_id(target[key]) for key in fields) or not _page(target["page_id"])
            or target["market"] not in set.union(*CATALOGS.values()) - {"cn_extended"}
            or target["output_sha"] != output_sha or target["incumbent_revision"] != GUARD_REV):
        raise ValueError
    data = _document(observation, 1024 * 1024)
    if (set(data) != {"account_id", "observed_unix", "facebook_inboxes"}
            or not _id(data["account_id"]) or data["account_id"] != target["account_id"]
            or type(data["observed_unix"]) is not int or not 0 <= time.time() - data["observed_unix"] < 60
            or not isinstance(data["facebook_inboxes"], list)):
        raise ValueError
    inboxes, pages = {}, set()
    for entry in data["facebook_inboxes"]:
        if (set(entry) != {"inbox_id", "page_id"} or not _id(entry["inbox_id"])
                or not _page(entry["page_id"]) or entry["inbox_id"] in inboxes or entry["page_id"] in pages):
            raise ValueError
        inboxes[entry["inbox_id"]] = entry["page_id"]
        pages.add(entry["page_id"])
    if inboxes.get(target["inbox_id"]) != target["page_id"]:
        raise ValueError
    return {key: target[key] for key in fields}


def _target_matches(db, target):
    # Match all tenants to reject a reused external ID. This gate is for a
    # quiescent first handoff, before the dedicated channel is enabled.
    rows = db.execute(
        "SELECT i.tenant_id,c.account_id,i.id,i.channel_type,i.status,i.ai_enabled,c.status "
        "FROM inbox_bindings i LEFT JOIN chatwoot_connections c ON c.tenant_id=i.tenant_id "
        "WHERE i.chatwoot_inbox_id=?", (target["inbox_id"],)).fetchall()
    return rows == [(target["tenant_id"], target["account_id"], target["binding_id"],
                     "Channel::FacebookPage", "active", 0, "connected")]


def _unpublished(db, target):
    # A prior publication implicitly reserves a dedicated page even if its
    # active pointer was rolled back. Only an unpublished draft is inert.
    key = "market:{tenant_id}:{binding_id}:{inbox_id}".format(**target)
    if db.execute("SELECT 1 FROM app_settings WHERE key GLOB ? LIMIT 1", (key + ":v:*",)).fetchone():
        return False
    state = db.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    if state is None:
        return True
    value = json.loads(state[0], object_pairs_hook=_unique)
    return (type(value["revision"]) is int and value["revision"] >= 0
            and all(type(value[k]) is int and value[k] == 0 for k in ("active", "latest")))


def db_report(db, target=None):
    if not db.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError
    account = db.execute("SELECT id,base_url,account_id FROM chatwoot_connections ORDER BY id").fetchall()
    if fingerprint(account) != ACCOUNT or db.execute("SELECT version_num FROM alembic_version").fetchall() != [("a039_business_labels",)]:
        raise ValueError
    # A similarly named, non-unique or engine-specific index is insufficient.
    definition = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND name='uq_v3_live_conversation'"
    ).fetchone()
    normalized = re.sub(r'[\s"]+', "", definition[0]) if definition else ""
    unique = bool(re.fullmatch(
        r"CREATEUNIQUEINDEXuq_v3_live_conversationONautomation_sessions\(conversation_state_id\)WHEREenvironment='live'",
        normalized, flags=re.I,
    )) and normalized.endswith("'live'")
    ages = dict(db.execute(
        "SELECT worker_id,unixepoch()-unixepoch(last_seen_at) FROM worker_heartbeats "
        "WHERE worker_id IN ('live-reply-worker','live-maintenance-worker')"
    ))
    counts = {
        "failed_callbacks": "SELECT count(*) FROM webhook_events WHERE status='dead'",
        "failed_notifications": "SELECT count(*) FROM notification_deliveries "
                                "WHERE status IN ('dead','submission_unknown')",
        "overdue_notifications": "SELECT count(*) FROM notification_deliveries "
                                 "WHERE status IN ('pending','retry') AND unixepoch()-unixepoch(available_at)>=300",
        "callbacks": "SELECT count(*) FROM webhook_events WHERE status IN ('pending','retry')",
        "pilot_sessions": "SELECT count(*) FROM automation_sessions WHERE environment='live' AND engine_version='pilot3'",
        "pilot_bindings": "SELECT count(*) FROM conversation_states WHERE ai_engine_version='pilot3'",
        "pilot_settings": "SELECT count(*) FROM app_settings WHERE key='reception_pilot_batch'",
        "active_runs": "SELECT count(*) FROM automation_runs r JOIN automation_sessions s ON s.id=r.session_id "
                       "WHERE s.environment='live' AND r.status IN ('running','processing','pending','leased')",
        # Live delivery first stores 'submission_unknown' on the outbox and
        # 'submitting' on the corresponding message within the session JSON.
        "submitting": "SELECT count(*) FROM outbound_messages WHERE status IN ('sending','submitting') "
                      "OR (status IN ('submission_unknown','unknown') AND EXISTS "
                      "(SELECT 1 FROM automation_sessions s, json_each(s.messages) m WHERE s.environment='live' "
                      "AND s.conversation_state_id=outbound_messages.conversation_state_id "
                      "AND json_extract(m.value,'$.status')='submitting'))",
        "unknown_receipts": "SELECT count(*) FROM outbound_messages WHERE status IN ('submission_unknown','unknown')",
        "reused_external_inboxes": "SELECT count(*) FROM (SELECT chatwoot_inbox_id FROM inbox_bindings "
                                   "GROUP BY chatwoot_inbox_id HAVING count(*)>1)",
    }
    if target is not None:
        counts["pilot_guards"] = ("SELECT count(*) FROM app_settings "
                                  "WHERE key GLOB 'pilot_entry:*' OR key GLOB 'pilot_page:*'")
    return {"live_session_unique": unique, "heartbeats_s": ages,
            **({"target_matches": _target_matches(db, target), "unpublished": _unpublished(db, target)}
               if target is not None else {}),
            **{name: db.execute(sql).fetchone()[0] for name, sql in counts.items()}}


def read_db(path, target=None):
    # Never import app.db or use immutable=1 (which ignores recent WAL commits).
    # Refuse to open a live WAL database with absent SQLite side files.
    if not all(Path(str(path) + suffix).is_file() for suffix in ("", "-wal", "-shm")):
        raise ValueError
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return db_report(db, target)


def host_matches():
    return (sys.platform == "linux" and sha256(socket.gethostname().encode()).hexdigest() == HOST
            and ROOT.resolve() == ROOT and DATABASE.resolve() == DATABASE and DATABASE.stat().st_ino == 784970)


def _database_checks(db, *, closed_admission=None, continuous_admission=None):
    checks = {}
    if "target_matches" in db:
        checks["dedicated_target"] = db["target_matches"]
        checks["no_previous_publication"] = db["unpublished"]
        checks["no_previous_guard"] = not db["pilot_guards"]
    checks["unique_both_engines"] = db["live_session_unique"]
    checks["heartbeats"] = len(db["heartbeats_s"]) == 2 and all(
        age is not None and 0 <= age < 60 for age in db["heartbeats_s"].values()
    )
    owners = tuple(db[name] for name in ("pilot_sessions", "pilot_bindings", "pilot_settings"))
    if continuous_admission is not None:
        # An already-running page cannot use first-activation or closed-window
        # authorization. Inspect every retained and active owner separately.
        checks["continuous_admission"] = (closed_admission is None and "target_matches" not in db
                                           and owners[0] == owners[1] and owners[0] >= 3 and owners[2] == 1
                                           and continuous_admission(db) is True)
    elif closed_admission is None:
        checks["no_existing_pilot"] = not any(owners)
    else:
        # Replacement is a distinct operation. A dedicated-entry preflight
        # cannot reuse this mode, and all three ownership counts must agree.
        checks["closed_previous_admission"] = ("target_matches" not in db and owners==(1,1,1)
                                                and closed_admission(db) is True)
    checks["queue_quiet_at_sample"] = not any(db[name] for name in ("callbacks", "active_runs", "submitting"))
    # These are separate from in-flight customer sends. A failed staff
    # notification alone can also make /v1/health/ready report degraded.
    checks["no_failed_or_overdue_tasks"] = not any(
        db[name] for name in ("failed_callbacks", "failed_notifications", "overdue_notifications"))
    return checks


def standalone_entry(db, target):
    """A new dedicated Page must not strand the incumbent or take over an active human case."""
    if not db.execute("PRAGMA query_only").fetchone()[0]:
        raise ValueError
    if db.execute("SELECT 1 FROM automation_sessions WHERE environment='live' AND inbox_binding_id=? LIMIT 1",
                  (target['binding_id'],)).fetchone():
        return False
    return not db.execute(
        "SELECT 1 FROM conversation_states c WHERE c.inbox_binding_id=? AND ("
        "c.effective_ai_state='AI_ACTIVE' OR "
        "EXISTS (SELECT 1 FROM automation_sessions s WHERE s.environment='live' AND s.conversation_state_id=c.id) OR "
        "EXISTS (SELECT 1 FROM handoff_tasks t WHERE t.conversation_state_id=c.id "
        "AND t.status IN ('pending','claimed','assigning')) OR "
        "EXISTS (SELECT 1 FROM outbound_messages o WHERE o.conversation_state_id=c.id "
        "AND o.status IN ('planned','pending','sending','submitting','submitted','submission_unknown','unknown'))) LIMIT 1",
        (target['binding_id'],)).fetchone()


def _new_entry(path, target):
    if not all(Path(str(path) + suffix).is_file() for suffix in ("", "-wal", "-shm")):
        raise ValueError
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return _target_matches(db, target) and standalone_entry(db, target)


def installed_incumbent(path, expected, output, processes, receipt):
    """Re-attest a restarted 1.0 worker against a separate, locally pinned stage receipt.

    A restart alone is never evidence of a valid handoff. All normal source,
    mount, host, Page, queue, channel, PID and ownership tests still apply.
    """
    if not re.fullmatch("[0-9a-f]{64}", expected):
        return False
    proof = _document(path, 32768, expected)
    pin = proof['pin']
    current = processes['china2go-worker']['pid']
    if not re.fullmatch("[0-9a-f]{40}", pin):
        return False
    installed = ROOT / "releases" / ("pilot-au-" + pin[:12])
    if (_local(path) != ROOT / "backups" / installed.name / "receipt.json"
            or Path(path).stat().st_uid != 0 or Path(path).stat().st_mode & 0o077):
        return False
    if (proof['state'] != 'staged_offline' or proof['pilot_authorized'] is not False
            or proof['page'] is not None or proof['handed_off'] is not False
            or proof['original_revision'] != GUARD_REV or proof['previous_pid'] != receipt['pid']
            or proof['current_pid'] != current or proof['processes'] != processes
            or proof['source_view']['china2go-worker'] != {'count': 115, 'sha256': GUARD_SOURCE}
            or proof['worker']['output_sha'] != output or proof['probe']['production_database'] is not False
            or proof['active_members'] != 0 or proof['production_writes'] != 0
            or proof['probe'].get('isolated_mounts') is not True
            or any(proof['probe'].get(key) != 0 for key in ('customer_sends', 'model_calls', 'bookings'))
            or any(proof['probe'].get(key) != count for key, count in
                   (('menus', 9), ('cards', 96), ('calendars', 1176), ('repriced', 96), ('blocked_replays', 288)))
            or proof['original_receipt_sha'] != sha256((GUARD_RECEIPT / 'progress.json').read_bytes()).hexdigest()
            or proof['boot_sha'] != sha256(Path('/proc/sys/kernel/random/boot_id').read_bytes()).hexdigest()):
        return False
    if check_bundle(installed / "worker", output) != proof['worker']:
        return False
    view = _local(installed / "runtime")
    # The actual installed tree may include read-only service knowledge and
    # route files. Every one, including any unexpected file, is signed.
    files = {}
    for p in view.rglob("*"):
        if p.is_symlink() or p.resolve() != p:
            return False
        if p.is_file():
            files[p.relative_to(view).as_posix()] = sha256(p.read_bytes()).hexdigest()
    if fingerprint(files) != proof['installed_runtime_sha']:
        return False
    with closing(sqlite3.connect(DATABASE.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA query_only=ON")
        result = db.execute("SELECT value FROM app_settings WHERE key='route_reception_config'").fetchall()
        if len(result) != 1 or sha256(result[0][0].encode()).hexdigest() != proof["config_sha"]:
            return False
    return True


def observe(report, *, target=None, installed=None):
    # Host and database identity precede all inspection of the private snapshot.
    checks = report["checks"]
    checks["host"] = host_matches()
    if not checks["host"]:
        return
    report["stage"] = "database"
    guard = target is not None
    db = report["database"] = read_db(DATABASE, target) if guard else read_db(DATABASE)
    checks.update(_database_checks(db))
    report["stage"] = "processes"
    active = report["processes"] = units()
    worker = active["china2go-worker"]["pid"]
    proc = Path(f"/proc/{worker}")
    checks["exclusive_lock"] = owns_lock(worker)
    checks["db_visible_to_worker"] = (proc / "root" / str(DATABASE).lstrip("/")).samefile(DATABASE)
    report["stage"] = "baseline"
    folder, revision, prior, source = ((GUARD_RECEIPT, GUARD_REV, WORKER_REV, GUARD_SOURCE) if guard
                                       else (RECEIPT, WORKER_REV, PRIOR_REV, SOURCE))
    receipt = json.loads((folder / "progress.json").read_bytes(), object_pairs_hook=_unique)
    current_proven = receipt["pid"] == worker
    if installed is not None:
        if not guard:
            raise ValueError
        current_proven = installed_incumbent(*installed, active, receipt)
        checks["rechecked_install"] = current_proven
        checks["dedicated_clean"] = _new_entry(DATABASE, target)
    checks["receipt"] = (receipt["status"] == "passed" and receipt["commit"] == revision
                         and receipt["base"] == prior and current_proven)
    count, digest = source_inventory(proc / "root" / str(BACKEND / "app").lstrip("/"))
    report["source_count"] = count
    report["source_sha256"] = digest
    checks["worker_source"] = count == 115 and digest == source
    if guard:
        checks["worker_mounts"] = (fingerprint(receipt["digest"]) == GUARD_MOUNTS
                                   and mounts_match(proc, receipt["digest"], count=19))
        checks["guard_inventory"] = receipt["unchanged_files"] == 791
    else:
        checks["worker_mounts"] = mounts_match(proc, receipt["digest"])
    report["stage"] = "ingress"
    # The protected receipt includes unrelated operational details. Never emit it.
    reference = json.loads((folder / "after.json").read_bytes(), object_pairs_hook=_unique)
    if guard:
        checks["guard_inventory"] &= len(reference["files"]) == 791
    tunnel = Path("/etc/cloudflared/config.yml").read_text()
    checks["tunnel"] = tunnel == reference["tunnel"] and tunnel_matches(tunnel)
    checks["nginx_files"] = nginx_matches(reference["nginx"])
    checks["web_listener"] = listens(Path(f"/proc/{active['nginx']['pid']}"), 8080)
    checks["api_listener"] = listens(Path(f"/proc/{active['china2go-api']['pid']}"), 8000)
    report["stage"] = "shared_files"
    checks["shared_unchanged"], report["shared_count"] = shared_matches(ROOT, reference["files"])
    report["stage"] = "resources"
    report["disk_free_mib"] = shutil.disk_usage(ROOT).free // 2**20
    report["memory_available_kib"] = int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1])
    checks["previous_release_capacity_floor"] = report["disk_free_mib"] > 5120 and report["memory_available_kib"] > 1_100_000
    checks["stable_processes"] = units() == active and owns_lock(worker)
    report["stage"] = "sampled"


def _candidate(report, args):
    # Do not echo unexpected arguments or infer a version from a running host.
    guard = args[:1] == ["--inspect-guard"]
    if guard:
        args = args[1:]
    options = {"--check-bundle", "--output-sha"}
    if guard:
        options.update({"--approval", "--approval-sha", "--page-map"})
        if "--installed-receipt" in args[::2]:
            options.update({"--installed-receipt", "--installed-sha"})
    if set(args[::2]) != options or len(args) != 2 * len(options):
        raise ValueError
    values = dict(zip(args[::2], args[1::2]))
    output_sha = values["--output-sha"]
    if not re.fullmatch("[0-9a-f]{64}", output_sha):
        raise ValueError
    if guard and not host_matches():
        report["checks"]["host"] = False
        return
    report["stage"] = "bundle"
    report["bundle"] = check_bundle(values["--check-bundle"], output_sha)
    report["checks"]["bundle"] = True
    if not guard:
        report["stage"] = "offline"
        return
    report["stage"] = "page_evidence"
    evidence = values["--approval"], values["--approval-sha"], values["--page-map"], output_sha
    target = page_target(*evidence)
    report["checks"]["page_evidence"] = True
    installed = None
    if "--installed-receipt" in values:
        if _document(values["--approval"], 4096, values["--approval-sha"])["market"] != "au_page":
            raise ValueError
        installed = (values["--installed-receipt"], values["--installed-sha"], output_sha)
        observe(report, target=target, installed=installed)
    else:
        observe(report, target=target)
    if report["stage"] == "sampled":
        # Re-read both independent inputs and the binding after the slow file walk.
        report["checks"]["stable_target"] = (host_matches() and page_target(*evidence) == target
                                             and all(_database_checks(read_db(DATABASE, target)).values())
                                             and (installed is None or _new_entry(DATABASE, target)))


def main(argv=("--inspect-host",)):
    report = {"stage": "start", "checks": {}, "pilot_authorized": False, "observed_unix": int(time.time())}
    try:
        if list(argv) == ["--inspect-host"]:
            observe(report)
        else:
            _candidate(report, list(argv))
    except Exception:
        # Never include exceptions, raw command output, file content or identifiers.
        report["checks"]["inspection_completed"] = False
    passed = all(report["checks"].values())
    report["baseline_match"] = report["stage"] == "sampled" and passed
    print(json.dumps(report, sort_keys=True))
    return 0 if report["baseline_match"] or (report["stage"] == "offline" and passed) else 2


if __name__ == "__main__":
    if not sys.flags.isolated or not sys.dont_write_bytecode or not __debug__:
        raise SystemExit("Use Python -IB without -O. See docs/pilot-preflight.md")
    raise SystemExit(main(sys.argv[1:]))
