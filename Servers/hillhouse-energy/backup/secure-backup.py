#!/usr/bin/env python3
"""Opt-in local Energy backup, based on the original Restic/SQLite/Influx routine.

No disk formatting, no system-wide backup, no snapshot deletion by default.
Run from an installed systemd service or explicitly as root.
"""
import argparse
import contextlib
import fcntl
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess as sp
import tempfile
import time

CONFIG_DIR = Path("/etc/hillhouse-energy-backup")
CONFIG_FILE = CONFIG_DIR / "config.json"
PASSWORD_FILE = CONFIG_DIR / "restic-password"
STATE = Path("/var/lib/hillhouse-energy-backup")
RUNTIME = Path("/run/hillhouse-energy-backup")
MOUNT = RUNTIME / "media"
LOCK = RUNTIME / "lock"
BINARY = Path("/usr/local/sbin/hillhouse-energy-backup.py")
UNIT_DIR = Path("/etc/systemd/system")
SERVICE = "hillhouse-energy-backup.service"
TIMER = "hillhouse-energy-backup.timer"
TAG = "hillhouse-energy"
GRAFANA = "hillhouse-grafana"
INFLUX = "hillhouse-influxdb"
GIB = 1024 ** 3
UUID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{2,79}")
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{1,63}")
HOUR_RE = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
SNAP_RE = re.compile(r"(?:latest|[0-9a-f]{8,64})")
SERVICE_TEMPLATE = """[Unit]
Description=Hillhouse encrypted Energy backup
Requires=docker.service
After=docker.service
[Service]
Type=oneshot
Nice=10
UMask=0077
TimeoutStartSec=4h
PrivateMounts=yes
ExecStart=/usr/bin/python3 -I -B /usr/local/sbin/hillhouse-energy-backup.py run
"""
TIMER_TEMPLATE = """[Unit]
Description=Hillhouse daily Energy backup
[Timer]
OnCalendar=*-*-* @TIME@:00
Persistent=true
[Install]
WantedBy=timers.target
"""


class BackupError(RuntimeError):
    pass


def need(ok, message):
    if not ok:
        raise BackupError(message)


def run(*a, **kw):
    return sp.run([str(x) for x in a], check=True, **kw)


def out(*a):
    return run(*a, stdout=sp.PIPE, text=True).stdout.strip()


def exists(path):
    return path.exists() or path.is_symlink()


def canonical(path, *, directory=False, regular=False):
    """Require absolute, present, non-symlink path and non-symlink ancestors."""
    p = Path(path)
    need(p.is_absolute(), "An absolute path is required")
    need(p.resolve(strict=True) == p, "Symlink or noncanonical path refused")
    mode = p.lstat().st_mode
    if directory:
        need(stat.S_ISDIR(mode), "Directory required")
    if regular:
        need(stat.S_ISREG(mode), "Regular file required")
    return p


def private(path, directory=False):
    p = canonical(path, directory=directory, regular=not directory)
    st = p.lstat()
    need(st.st_uid == 0 and not st.st_mode & 0o077, "Private root-owned path required")
    return p


def secure_dir(path, mode=0o700):
    try:
        path.mkdir(mode=mode)
    except FileExistsError:
        pass
    else:
        # umask is intentionally 077; the public status directory needs an
        # explicit mode to remain visible to the unprivileged HC3 watcher.
        path.chmod(mode)
    p = canonical(path, directory=True)
    st = p.lstat()
    need(st.st_uid == 0 and not st.st_mode & 0o022, "Unsafe root directory")
    if mode == 0o700:
        need(not st.st_mode & 0o077, "Directory is not private")
    elif mode == 0o755:
        need(stat.S_IMODE(st.st_mode) == 0o755, "Status directory permissions require review")
    return p


def atomic_private(path, data, mode=0o600):
    """Create, never overwrite a configured credential or system file."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as file:
        os.fchmod(file.fileno(), mode)
        file.write(data)
        file.flush()
        os.fsync(file.fileno())


def atomic_update(path, data, mode):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        p = Path(temp.name)
        try:
            os.fchmod(temp.fileno(), mode)
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(p, path)
        finally:
            if p.exists():
                p.unlink()


def root_required():
    need(os.geteuid() == 0, "Run this command as root (sudo)")


def validate_project(path, intercom=False):
    p = canonical(path, directory=True)
    need(len(p.parts) >= 3, "Backing up broad OS/parent directories is not allowed")
    forbidden = (Path("/etc"), Path("/boot"), Path("/dev"), Path("/proc"),
                 Path("/sys"), Path("/run"), Path("/usr"), Path("/var/lib/docker"),
                 Path("/var/lib/hillhouse-energy-backup"), Path("/var/tmp"),
                 Path("/tmp"), Path("/mnt"), Path("/media"))
    need(not any(p == q or q in p.parents for q in forbidden),
         "Select an installed project directory, not an OS, temporary, or mount path")
    canonical(p / "compose.yaml", regular=True)
    if intercom:
        canonical(p / "hillhouse-audio-auto.py", regular=True)
    else:
        token = canonical(p / "secrets/influx_token", regular=True)
        need(token.stat().st_size > 0 and not token.stat().st_mode & 0o077,
             "InfluxDB token must be a nonempty private file")
    return p


def validate_config(c, check_paths=True):
    need(set(c) == {"uuid", "filesystem", "label", "repo_name", "energy_dir", "intercom_dir", "time"},
         "Unexpected/missing backup configuration keys")
    need(isinstance(c["uuid"], str) and UUID_RE.fullmatch(c["uuid"]),
         "Invalid disk UUID")
    need(c["filesystem"] in ("exfat", "ext4"), "Supported filesystems: exFAT and ext4")
    need(isinstance(c["label"], str) and "\n" not in c["label"] and "\x00" not in c["label"],
         "Invalid configured disk label")
    need(isinstance(c["repo_name"], str) and NAME_RE.fullmatch(c["repo_name"]),
         "Invalid repository directory name")
    need(isinstance(c["time"], str) and HOUR_RE.fullmatch(c["time"]),
         "Invalid local schedule HH:MM")
    need(isinstance(c["energy_dir"], str) and Path(c["energy_dir"]).is_absolute(),
         "Invalid Energy path")
    need(c["intercom_dir"] is None or
         isinstance(c["intercom_dir"], str) and Path(c["intercom_dir"]).is_absolute(),
         "Invalid optional Intercom path")
    if check_paths:
        e = validate_project(c["energy_dir"])
        if c["intercom_dir"] is not None:
            i = validate_project(c["intercom_dir"], intercom=True)
            need(e != i and e not in i.parents and i not in e.parents,
                 "Energy and Intercom directories must not overlap")
    return c


def load_config(check_paths=True):
    private(CONFIG_DIR, directory=True)
    return validate_config(json.loads(private(CONFIG_FILE).read_text()), check_paths)


def blkid_value(device, key, required=True):
    p = sp.run(["blkid", "-s", key, "-o", "value", str(device)], check=False,
               stdout=sp.PIPE, stderr=sp.DEVNULL, text=True)
    need(not required or p.returncode == 0 and p.stdout.strip(),
         "Cannot identify selected block device")
    return p.stdout.strip() if p.returncode == 0 else ""


def identify(uuid):
    need(UUID_RE.fullmatch(uuid), "Invalid disk UUID")
    # Match UUID with lsblk too, fail on ambiguity (cloned filesystems).
    rows = json.loads(out("lsblk", "-J", "-o", "PATH,UUID,FSTYPE,TYPE,MOUNTPOINTS"))["blockdevices"]
    def flatten(ds):
        for d in ds:
            yield d
            yield from flatten(d.get("children", []))
    matches = [d for d in flatten(rows) if d.get("uuid") == uuid]
    need(len(matches) == 1, "Selected UUID is absent or ambiguous")
    dev = (Path("/dev/disk/by-uuid") / uuid).resolve(strict=True)
    need(dev == Path(matches[0]["path"]).resolve(strict=True) and dev.is_block_device(),
         "Selected block device does not match UUID")
    need(blkid_value(dev, "UUID") == uuid, "Filesystem UUID mismatch")
    fs = blkid_value(dev, "TYPE")
    need(fs in ("exfat", "ext4"), "Expected existing exFAT or ext4 filesystem. No formatting is done.")
    return dev, fs, blkid_value(dev, "LABEL", required=False)


def device_mounted(device):
    s = device.stat()
    major_minor = f"{os.major(s.st_rdev)}:{os.minor(s.st_rdev)}"
    # Check device identity, not merely source path aliases.
    with open("/proc/self/mountinfo") as f:
        return any(line.split()[2] == major_minor for line in f)


@contextlib.contextmanager
def locked():
    secure_dir(RUNTIME)
    fd = os.open(LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a+") as lock:
        private(LOCK)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise BackupError("Another backup/check/restore is active")
        yield


@contextlib.contextmanager
def mounted(c, readonly=False):
    device, fs, label = identify(c["uuid"])
    need((fs, label) == (c["filesystem"], c["label"]), "Selected filesystem or label changed")
    need(not device_mounted(device), "Backup filesystem is already mounted; unmount it manually only when safe")
    secure_dir(RUNTIME)
    mp = secure_dir(MOUNT)
    need(not mp.is_mount() and not any(mp.iterdir()), "Private mountpoint is occupied")
    opts = ["ro" if readonly else "rw", "nodev", "nosuid", "noexec"]
    if fs == "exfat":
        opts += ["uid=0", "gid=0", "umask=0077"]
    elif readonly:
        # ext4 can otherwise replay a journal even on a read-only mount.
        opts.append("noload")
    run("mount", "-t", fs, "-o", ",".join(opts), device, mp)
    try:
        need(out("findmnt", "-rn", "-M", mp, "-o", "UUID") == c["uuid"],
             "Mounted UUID is not the selected filesystem")
        yield mp
    finally:
        # Never force/lazy unmount another service's disk.
        run("umount", mp)


def repository(mp, c, mode):
    root = mp / c["repo_name"]
    repo = root / "repo"
    if mode == "new":
        need(not exists(root), "Repository directory already exists; choose reuse or another name")
        root.mkdir(mode=0o700)
    private(root, directory=True)
    if mode == "new":
        need(not exists(repo), "Repository already exists")
        repo.mkdir(mode=0o700)
    private(repo, directory=True)
    if mode != "new":
        # A restic repository can have symlinked directories on a modified
        # disk; refuse symlink/root layout changes before operating on it.
        for name in ("config", "keys", "data", "index", "snapshots", "locks"):
            p = repo / name
            if exists(p):
                need(not p.is_symlink(), "Unexpected symlink in repository")
        canonical(repo / "config", regular=True)
    return repo


class Restic:
    def __init__(self, repo, password_file, readonly=False):
        self.password = private(password_file)
        self.repo = repo
        self.readonly = readonly
        self.env = dict(os.environ)
        # Discard inherited alternate repository/credential settings.
        for key in list(self.env):
            if key.startswith("RESTIC_"):
                self.env.pop(key)
        self.env["RESTIC_PASSWORD_FILE"] = str(self.password)
        self.env["RESTIC_REPOSITORY"] = str(self.repo)

    def call(self, *args, **kw):
        return run("restic", *(["--no-lock"] if self.readonly else []),
                   *args, env=self.env, **kw)

    def snapshots(self):
        return self.call("snapshots")


def inspect_source(container, destination):
    mount_source = out("docker", "inspect", "-f",
                       '{{range .Mounts}}{{if eq .Destination "' + destination + '"}}{{.Source}}{{end}}{{end}}',
                       container)
    need(bool(mount_source) and "\n" not in mount_source and "," not in mount_source,
         "Expected unique Docker data volume")
    return canonical(mount_source, directory=True)


def sqlite_backup(source, destination):
    src = canonical(source, regular=True)
    with sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=30) as db, \
            sqlite3.connect(destination, timeout=30) as copied:
        db.backup(copied)
        need(copied.execute("pragma quick_check").fetchone() == ("ok",),
             "Grafana SQLite backup is invalid")
    return destination


def image_id(container):
    image = out("docker", "inspect", "-f", "{{.Image}}", container)
    need(bool(re.fullmatch(r"sha256:[0-9a-f]{64}", image)), "Docker image ID unavailable")
    return image


def influx_backup(stage, energy):
    token = canonical(energy / "secrets/influx_token", regular=True)
    need(token.stat().st_size > 0 and not token.stat().st_mode & 0o077,
         "Private InfluxDB operator token file required")
    # --mount uses comma-delimited options; refuse an ambiguous host path.
    need("," not in str(token) and "," not in str(stage), "Comma in Docker bind path")
    image = image_id(INFLUX)
    # This is the production native backup command. Token is in a read-only
    # bind-mounted file and shell expands it inside this temporary container,
    # never as a literal in the host argv or public source.
    run("docker", "run", "--rm", "--pull", "never",
        "--network", "container:" + INFLUX, "--user", "0:0",
        "--mount", f"type=bind,src={stage},dst=/backup",
        "--mount", f"type=bind,src={token},dst=/run/token,readonly",
        "--entrypoint", "/bin/sh", image, "-ec",
        'export INFLUX_TOKEN="$(cat /run/token)" && exec influx backup --host http://127.0.0.1:8086 /backup/influx')
    dump = stage / "influx"
    need(dump.is_dir() and any(dump.glob("*.manifest")) and any(dump.glob("*.tar.gz")),
         "InfluxDB backup is incomplete")
    for p in dump.glob("*.gz"):
        canonical(p, regular=True)
        run("gzip", "-t", p)
    return image


def digest(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def backup_snapshot(r, args):
    # Restic's summary reports the exact just-created snapshot. Avoid
    # snapshots --latest 1 (groups by paths, and staging names vary).
    result = r.call(args[0], "--json", "--quiet", *args[1:], stdout=sp.PIPE, text=True)
    summary = None
    for line in result.stdout.splitlines():
        obj = json.loads(line)
        if obj.get("message_type") == "summary":
            summary = obj
    need(summary is not None and re.fullmatch(r"[0-9a-f]{8,64}",
                                             summary.get("snapshot_id", "")),
         "New Restic snapshot was not confirmed")
    return summary["snapshot_id"]


def restore_trial(r, stage, snapshot):
    with tempfile.TemporaryDirectory(prefix="hillhouse-restore-test-", dir="/var/tmp") as temp:
        target = Path(temp)
        selected = [stage / "grafana.db", stage / "manifest.json"]
        args = ["restore", snapshot, "--target", str(target)]
        for p in selected:
            args += ["--include", str(p)]
        r.call(*args)
        for p in selected:
            copy = target / p.relative_to("/")
            need(copy.is_file() and digest(p) == digest(copy), "Restore verification failed")
        print("RESTORE TEST OK (Grafana SQLite and backup manifest)")


def backup(r, c, mp, first=False):
    validate_config(c)
    need(shutil.disk_usage(mp).free > 20 * GIB, "Backup disk has less than 20 GiB free")
    need(shutil.disk_usage("/var/tmp").free > 4 * GIB, "Local staging needs more than 4 GiB free")
    energy = Path(c["energy_dir"])
    grafana = inspect_source(GRAFANA, "/var/lib/grafana")
    need((grafana / "grafana.db").is_file(), "Grafana SQLite data not found")
    # Consistent application-level dumps; do not copy live volume DB files.
    with tempfile.TemporaryDirectory(prefix="hillhouse-backup-stage-", dir="/var/tmp") as temp:
        t = Path(temp)
        sqlite_backup(grafana / "grafana.db", t / "grafana.db")
        influx_image = influx_backup(t, energy)
        grafana_image = image_id(GRAFANA)
        paths = [t, energy]
        if c["intercom_dir"]:
            paths.append(Path(c["intercom_dir"]))
        plugins = grafana / "plugins"
        if plugins.is_dir():
            paths.append(canonical(plugins, directory=True))
        manifest = {
            "schema": 1, "created_epoch": int(time.time()), "configuration": c,
            "grafana_container": GRAFANA, "influxdb_container": INFLUX,
            "grafana_image_id": grafana_image, "influxdb_image_id": influx_image,
            "grafana_plugins": str(plugins) if plugins.is_dir() else None,
            "grafana_sqlite": "grafana.db", "influx_native_dump": "influx",
            "source_paths": [str(p) for p in paths],
            "note": "The local Restic password is intentionally not backed up; retain it separately.",
        }
        (t / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        shutil.copyfile(Path(__file__), t / "secure-backup.py")
        # Inspect actual DB mounts and exclude if a deployment has bind-mounted
        # them into its selected project dir. Match production engine exclusions.
        raw = [grafana, inspect_source(INFLUX, "/var/lib/influxdb2"),
               inspect_source(INFLUX, "/etc/influxdb2")]
        excludes = [str(energy / "**/engine/data"), str(energy / "**/engine/wal")]
        for p in raw:
            if energy == p or energy in p.parents:
                need(energy != p, "Energy install path must not be a raw database mount")
                excludes.append(str(p))
        args = ["backup", "--one-file-system", "--tag", TAG]
        for x in excludes:
            args += ["--exclude", x]
        snapshot = backup_snapshot(r, [*args, *paths])
        r.call("check", *(["--read-data"] if first else []))
        if first:
            restore_trial(r, t, snapshot)
    return snapshot


def state_data():
    try:
        return json.loads((STATE / "status.json").read_text())
    except (OSError, ValueError):
        return {}


def set_state(status, *, snapshot=None, category=None):
    secure_dir(STATE, mode=0o755)
    old = state_data()
    now = int(time.time())
    data = {"status": status, "updated": now, "last_ok": old.get("last_ok"),
            "snapshot": old.get("snapshot")}
    if status == "ok":
        data.update(last_ok=now, snapshot=snapshot)
    if category:
        data["failure_category"] = category
    atomic_update(STATE / "status.json", (json.dumps(data, indent=2) + "\n").encode(), 0o644)
    if status == "ok":
        atomic_update(STATE / "last-ok", (str(now) + "\n").encode(), 0o644)


def execute_backup(c, pw, mode="existing", first=False):
    set_state("running")
    try:
        with mounted(c) as mp:
            need(shutil.disk_usage(mp).free > 20 * GIB, "Backup disk has less than 20 GiB free")
            repo = repository(mp, c, mode)
            r = Restic(repo, pw)
            if mode == "new":
                r.call("init")
            r.snapshots()
            snapshot = backup(r, c, mp, first=first)
        # Mark success only after successful integrity check and unmount.
        set_state("ok", snapshot=snapshot)
        print("BACKUP OK")
    except BaseException as e:
        set_state("failed", category=type(e).__name__)
        raise


def install(args):
    root_required()
    need(shutil.which("restic"), "Install restic first with: sudo apt install restic")
    for cmd in ("docker", "lsblk", "blkid", "mount", "umount", "findmnt", "gzip", "systemctl"):
        need(shutil.which(cmd), f"Missing prerequisite: {cmd}")
    targets = [CONFIG_DIR, BINARY, UNIT_DIR / SERVICE, UNIT_DIR / TIMER]
    need(not any(exists(p) for p in targets), "Existing portable backup install found; do not overwrite")
    need(not exists(UNIT_DIR / "hillhouse-secure.timer") and
         sp.run(["systemctl", "is-active", "--quiet", "hillhouse-secure.timer"]).returncode != 0,
         "Existing Hillhouse secure backup found. Review migration separately.")
    need(os.isatty(0), "Run the backup wizard interactively; never pipe passwords")
    energy = validate_project(args.energy_dir)
    print("Existing block device inventory (never format a disk):")
    run("lsblk", "-o", "NAME,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINTS,MODEL")
    uuid = input("Backup filesystem UUID: ").strip()
    device, fs, label = identify(uuid)
    need(not device_mounted(device), "Selected disk is already mounted; stop and review safely")
    print(f"Selected existing {fs} filesystem, UUID={uuid}, label={label!r}")
    repo = input("Repository directory on disk [Hillhouse-energy-backup]: ").strip() or "Hillhouse-energy-backup"
    mode = input("Create new repository or reuse encrypted existing repository? [new/reuse]: ").strip().lower() or "new"
    need(mode in ("new", "reuse"), "Enter new or reuse")
    time_text = input("Daily backup time in Pi's local timezone [04:15]: ").strip() or "04:15"
    intercom = None
    if input("Also back up an installed local Intercom project? [y/N]: ").strip().lower() == "y":
        default = args.intercom_default
        path = input(f"Intercom install directory [{default}]: ").strip() or default
        intercom = str(validate_project(path, intercom=True))
    c = validate_config({"uuid": uuid, "filesystem": fs, "label": label,
                         "repo_name": repo, "energy_dir": str(energy),
                         "intercom_dir": intercom, "time": time_text})
    print("Will back up selected Energy project, consistent Grafana/InfluxDB exports"
          + (", and selected Intercom project." if intercom else "."))
    print("No other OS files, disk formatting, existing repository deletion or automatic prune.")
    print("The initial backup verifies data integrity and restores a sample in a private temporary directory.")
    need(input("Type YES to mount the selected filesystem and create/reuse the encrypted repository: ").strip() == "YES",
         "Installation cancelled before mounting")
    pw = getpass.getpass("Restic repository password (store a recovery copy separately): ")
    if mode == "new":
        need(len(pw) >= 16 and pw == getpass.getpass("Repeat password: "),
             "New backup password must match and be at least 16 characters")
    need(bool(pw) and pw == pw.strip() and "\n" not in pw and "\x00" not in pw,
         "Password is empty or contains unsupported whitespace")
    # First backup via private temporary password file; no persistent system
    # files/timer before successful backup, check, restore verification.
    with tempfile.TemporaryDirectory(prefix="hillhouse-backup-setup-", dir="/var/tmp") as temp:
        temp_pw = Path(temp) / "password"
        atomic_private(temp_pw, (pw + "\n").encode())
        execute_backup(c, temp_pw, "new" if mode == "new" else "existing", first=True)
        CONFIG_DIR.mkdir(mode=0o700)
        atomic_private(CONFIG_FILE, (json.dumps(c, indent=2) + "\n").encode())
        atomic_private(PASSWORD_FILE, temp_pw.read_bytes())
        atomic_private(BINARY, Path(__file__).read_bytes(), 0o755)
        atomic_private(UNIT_DIR / SERVICE, SERVICE_TEMPLATE.encode(), 0o644)
        atomic_private(UNIT_DIR / TIMER, TIMER_TEMPLATE.replace("@TIME@", time_text).encode(), 0o644)
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", TIMER)
    run("systemctl", "list-timers", TIMER)
    print("Scheduled backup installed. Keep the recovery password outside this Pi.")


def tagged_snapshot(r, identifier):
    need(SNAP_RE.fullmatch(identifier), "Invalid snapshot identifier")
    result = r.call("snapshots", "--tag", TAG, "--json", stdout=sp.PIPE, text=True)
    rows = json.loads(result.stdout)
    rows = [x for x in rows if TAG in x.get("tags", []) and re.fullmatch(r"[0-9a-f]{64}", x.get("id", ""))]
    if identifier == "latest":
        need(bool(rows), "No matching Energy backup snapshots found")
        # Restic stores RFC3339 timestamps; select using restic's own latest
        # resolver with tag match, rather than confusing unrelated backups.
        return "latest"
    matches = [x["id"] for x in rows if x["id"].startswith(identifier)]
    need(len(matches) == 1, "Snapshot not found or ambiguous for this backup tag")
    return matches[0]


def restore_to(r, snapshot, target, project_paths=()):
    selected = tagged_snapshot(r, snapshot)
    target = Path(target)
    need(target.is_absolute() and not exists(target), "Restore target must be a new absolute directory")
    canonical(target.parent, directory=True)
    need(target.name not in ("", ".", ".."), "Unsafe restore destination")
    blocked = [CONFIG_DIR, RUNTIME, STATE, Path("/etc"), Path("/boot"),
               Path("/dev"), Path("/proc"), Path("/sys"), Path("/usr"),
               Path("/var/lib/docker"), *map(Path, project_paths)]
    need(not any(target == p or p in target.parents or target in p.parents for p in blocked),
         "Restore only into an isolated new directory outside running configuration/projects")
    target.mkdir(mode=0o700)
    # No --delete, no overwrite of a live directory. Mount is read-only.
    try:
        r.call("restore", selected, "--tag", TAG, "--target", target)
    finally:
        # Restic restores original metadata. Never leave recovered secrets
        # browsable because the synthetic restore root acquired mode 0755.
        canonical(target, directory=True).chmod(0o700)
    print("Isolated restore complete; no live application state was overwritten.")


def read_operation(args):
    c = load_config(check_paths=False)
    pw = private(PASSWORD_FILE)
    with mounted(c, readonly=True) as mp:
        r = Restic(repository(mp, c, "existing"), pw, readonly=True)
        if args.command == "list":
            r.call("snapshots", "--tag", TAG)
        elif args.command == "check":
            r.call("check", *([] if not args.read_data else ["--read-data"]))
        elif args.command == "restore":
            projects = [c["energy_dir"]]
            if c["intercom_dir"]:
                projects.append(c["intercom_dir"])
            restore_to(r, args.snapshot, args.target, projects)
        elif args.command == "retention-plan":
            # Production policy for review only. Never prune by default.
            r.call("forget", "--dry-run", "--tag", TAG, "--group-by", "host,tags",
                   "--keep-daily", "14", "--keep-weekly", "8",
                   "--keep-monthly", "24", "--keep-yearly", "20")


def recover(args):
    # Disaster recovery on another machine requires neither the old Pi's
    # installation paths nor a running Docker stack. No config/timer writes.
    need(shutil.which("restic") and os.isatty(0),
         "Install restic and run recovery interactively")
    run("lsblk", "-o", "NAME,SIZE,FSTYPE,LABEL,UUID,MOUNTPOINTS,MODEL")
    uuid = input("Backup filesystem UUID: ").strip()
    _, fs, label = identify(uuid)
    repo_name = input("Repository directory [Hillhouse-energy-backup]: ").strip() or "Hillhouse-energy-backup"
    need(NAME_RE.fullmatch(repo_name), "Invalid repository name")
    c = {"uuid": uuid, "filesystem": fs, "label": label, "repo_name": repo_name}
    password = getpass.getpass("Restic recovery password: ")
    need(bool(password) and password == password.strip() and "\n" not in password and "\x00" not in password,
         "Invalid recovery password")
    with tempfile.TemporaryDirectory(prefix="hillhouse-recovery-password-", dir="/var/tmp") as tmp:
        pw = Path(tmp) / "password"
        atomic_private(pw, (password + "\n").encode())
        with mounted(c, readonly=True) as mp:
            r = Restic(repository(mp, c, "existing"), pw, readonly=True)
            if args.list:
                r.call("snapshots", "--tag", TAG)
            else:
                need(args.target is not None, "A new isolated --target is required")
                restore_to(r, args.snapshot, args.target)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("install")
    p.add_argument("--energy-dir", required=True)
    p.add_argument("--intercom-default", required=True)
    sub.add_parser("run")
    sub.add_parser("status")
    sub.add_parser("list")
    p = sub.add_parser("check")
    p.add_argument("--read-data", action="store_true")
    p = sub.add_parser("restore")
    p.add_argument("snapshot")
    p.add_argument("--target", required=True)
    sub.add_parser("retention-plan")
    p = sub.add_parser("recover")
    p.add_argument("--list", action="store_true")
    p.add_argument("--snapshot", default="latest")
    p.add_argument("--target")
    args = parser.parse_args()
    if args.command == "status":
        print(json.dumps(state_data(), indent=2))
        return
    root_required()
    with locked():
        if args.command == "install":
            install(args)
        elif args.command == "run":
            execute_backup(load_config(), PASSWORD_FILE)
        elif args.command == "recover":
            recover(args)
        else:
            read_operation(args)


if __name__ == "__main__":
    try:
        main()
    except (BackupError, OSError, ValueError, sp.CalledProcessError) as e:
        # CalledProcessError includes argv (which may contain paths); do not
        # relay command data. The subprocess already reported its own failure.
        message = str(e) if isinstance(e, BackupError) else type(e).__name__
        raise SystemExit("Backup failed: " + message)
