"""zoe-ems-update (M6): signed packages, trusted/revoked keys, A/B slots with automatic rollback.

Package (.zpkg) = tar of three members:
  manifest.json   {"name":"zoe-ems","version":"1.4.0","created":...,"key_id":"...","payload_sha256":"...",
                   "files":{"zoe_ems/...": sha256}}
  manifest.sig    ed25519 signature of manifest.json (raw bytes)
  payload.tar.gz  the zoe_ems/ tree
Trust: /etc/zoe-ems/trust/<key_id>.pem (public keys, root) and /etc/zoe-ems/trust/revoked (one key_id per
line). key_id = first 16 hex of sha256(public key DER). Signatures are checked with the openssl CLI
(OpenSSL 3, ed25519), so the gateway needs no extra Python package.

Install (root, PCS stopped and not enabled):
  verify signature + key not revoked + version newer + payload hash + every file hash
  -> unpack into the inactive slot (/opt/zoe-ems/slots/a|b) -> byte-compile check
  -> switch the /opt/zoe-ems/zoe_ems symlink atomically -> restart services -> health check
  -> on failure switch back and restart (automatic rollback).

  sudo /opt/zoe-ems/venv/bin/python -m zoe_ems.update status
  sudo ... -m zoe_ems.update install zoe-ems-1.4.0.zpkg
  sudo ... -m zoe_ems.update rollback          # back to the other slot (also needs a stopped PCS)
  sudo ... -m zoe_ems.update trust key.pub.pem | revoke <key_id>
  ... -m zoe_ems.update apply-request          # root, started by zoe-ems-update-apply.path (Web tab)
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path("/opt/zoe-ems")
TRUST = Path("/etc/zoe-ems/trust")
STATE = Path("/var/lib/zoe-ems-update")
SERVICES = ["zoe-ems-guard", "zoe-ems-core", "zoe-ems-web", "zoe-ems-cloud"]
HEALTH_S = 40
# Web tab "Cập nhật": Core writes the request, the Web keeps the upload in its StateDirectory.
APPLY_DIR = Path("/var/lib/zoe-ems/update-apply")
UPLOAD = Path("/var/lib/zoe-ems-web/upload.zpkg")


class UpdateError(Exception):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def version_tuple(version: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError:
        return (0,)


def key_id(public_pem: Path) -> str:
    der = subprocess.run(["openssl", "pkey", "-pubin", "-in", str(public_pem), "-outform", "DER"],
                         capture_output=True, check=True).stdout
    return sha256(der)[:16]


def openssl_verify(public_pem: Path, data: bytes, signature: bytes) -> bool:
    with tempfile.TemporaryDirectory() as temporary:
        message, sig = Path(temporary, "m"), Path(temporary, "s")
        message.write_bytes(data)
        sig.write_bytes(signature)
        result = subprocess.run(["openssl", "pkeyutl", "-verify", "-pubin", "-inkey", str(public_pem), "-rawin",
                                 "-in", str(message), "-sigfile", str(sig)], capture_output=True)
        return result.returncode == 0


# -- package ---------------------------------------------------------------------------------
def read_package(path: Path, trust: Path, current_version: str | None) -> tuple[dict, bytes]:
    """Return (manifest, payload) after every check; raise UpdateError otherwise."""
    with tarfile.open(path, "r:") as bundle:
        members = {member.name: member for member in bundle.getmembers()}
        if set(members) != {"manifest.json", "manifest.sig", "payload.tar.gz"}:
            raise UpdateError("package must hold exactly manifest.json, manifest.sig, payload.tar.gz")
        manifest_bytes = bundle.extractfile(members["manifest.json"]).read()
        signature = bundle.extractfile(members["manifest.sig"]).read()
        payload = bundle.extractfile(members["payload.tar.gz"]).read()
    manifest = json.loads(manifest_bytes)
    kid = manifest.get("key_id")
    if not isinstance(kid, str) or not kid.isalnum():
        raise UpdateError("manifest has no key_id")
    revoked = set((trust / "revoked").read_text().split()) if (trust / "revoked").exists() else set()
    if kid in revoked:
        raise UpdateError(f"key {kid} is revoked")
    public = trust / f"{kid}.pem"
    if not public.exists():
        raise UpdateError(f"key {kid} is not trusted on this gateway")
    if not openssl_verify(public, manifest_bytes, signature):
        raise UpdateError("bad signature")
    if manifest.get("name") != "zoe-ems":
        raise UpdateError("not a zoe-ems package")
    if current_version and version_tuple(manifest.get("version", "0")) <= version_tuple(current_version):
        raise UpdateError(f"version {manifest.get('version')} is not newer than {current_version} (use rollback)")
    if sha256(payload) != manifest.get("payload_sha256"):
        raise UpdateError("payload hash mismatch")
    return manifest, payload


def unpack(manifest: dict, payload: bytes, target: Path) -> None:
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        names = [member.name for member in archive.getmembers() if member.isfile()]
        if sorted(names) != sorted(manifest["files"]):
            raise UpdateError("payload files differ from the manifest")
        archive.extractall(target, filter="data")
    for name, digest in manifest["files"].items():
        if sha256((target / name).read_bytes()) != digest:
            raise UpdateError(f"file hash mismatch: {name}")
        if name.endswith(".py"):
            try:
                compile((target / name).read_bytes(), name, "exec")
            except (SyntaxError, ValueError) as exc:
                raise UpdateError(f"does not compile: {name}") from exc
    (target / "VERSION").write_text(manifest["version"])


# -- slots -----------------------------------------------------------------------------------
class Slots:
    def __init__(self, root: Path = ROOT, state: Path = STATE):
        self.root, self.state_file = root, state / "state.json"
        self.link = root / "zoe_ems"

    def active(self) -> str | None:
        if not self.link.is_symlink():
            return None
        return Path(os.readlink(self.link)).parts[-2]  # slots/<x>/zoe_ems

    def version(self, slot: str) -> str | None:
        path = self.root / "slots" / slot / "VERSION"
        return path.read_text().strip() if path.exists() else None

    def migrate(self) -> None:
        """First run: the code directory becomes slot a."""
        if self.link.is_symlink():
            return
        slot = self.root / "slots" / "a"
        slot.mkdir(parents=True, exist_ok=True)
        if self.link.exists():
            if (slot / "zoe_ems").exists():
                shutil.rmtree(slot / "zoe_ems")
            shutil.move(str(self.link), str(slot / "zoe_ems"))
        (slot / "VERSION").write_text("legacy")
        self.switch("a")

    def switch(self, slot: str) -> None:
        temporary = self.root / ".zoe_ems.link"
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(Path("slots") / slot / "zoe_ems")
        os.replace(temporary, self.link)  # atomic on the same filesystem

    def record(self, **values) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        history = self.load().get("history", [])[-19:]
        history.append({"utc": round(time.time()), **values})
        self.state_file.write_text(json.dumps({"active": self.active(), "history": history}, indent=1))

    def load(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, ValueError):
            return {}


# -- gateway checks --------------------------------------------------------------------------
def core_status() -> dict | None:
    from zoe_ems.cli import request
    try:
        return asyncio.run(request(Path("/run/zoe-ems/core.sock"), {"action": "status"}))
    except (OSError, EOFError, ValueError, TimeoutError):
        return None


def require_idle() -> None:
    status = core_status()
    if status is not None and (status.get("enabled") or status.get("started")):
        raise UpdateError("PCS must be stopped and not enabled (STOP, then choose MAINTENANCE)")


def restart_and_check(services: list[str]) -> str | None:
    """Restart, then wait for every service active and Core cycling. Returns an error or None."""
    present = [name for name in services
               if subprocess.run(["systemctl", "cat", name], capture_output=True).returncode == 0]
    subprocess.run(["systemctl", "restart", *present], check=False)
    deadline = time.monotonic() + HEALTH_S
    first = None
    while time.monotonic() < deadline:
        time.sleep(2)
        inactive = [name for name in present
                    if subprocess.run(["systemctl", "is-active", "--quiet", name]).returncode != 0]
        status = core_status()
        if inactive or status is None:
            continue
        if first is None:
            first = status.get("cycles", 0)
            continue
        if status.get("cycles", 0) > first:
            return None
    return f"health check failed (inactive: {inactive or '-'}, core status: {'ok' if status else 'none'})"


def install(package: Path, slots: Slots, trust: Path = TRUST, restart: bool = True) -> str:
    slots.migrate()
    active = slots.active()
    current = slots.version(active)
    manifest, payload = read_package(package, trust, None if current == "legacy" else current)
    require_idle()
    target = "b" if active == "a" else "a"
    unpack(manifest, payload, slots.root / "slots" / target)
    slots.switch(target)
    print(f"switched {active} -> {target} ({current} -> {manifest['version']}), checking health…")
    error = restart_and_check(SERVICES) if restart else None
    if error is None:
        slots.record(event="installed", version=manifest["version"], slot=target, key_id=manifest["key_id"])
        return f"installed {manifest['version']} in slot {target}"
    slots.switch(active)
    if restart:
        restart_and_check(SERVICES)
    slots.record(event="rolled_back", version=manifest["version"], slot=target, error=error)
    raise UpdateError(f"{error}: rolled back to slot {active} ({current})")


def rollback(slots: Slots, restart: bool = True) -> str:
    active = slots.active()
    other = "b" if active == "a" else "a"
    if active is None or slots.version(other) is None:
        raise UpdateError("no other slot to roll back to")
    require_idle()
    slots.switch(other)
    error = restart_and_check(SERVICES) if restart else None
    if error is not None:
        slots.switch(active)
        restart_and_check(SERVICES)
        raise UpdateError(f"{error}: stayed on slot {active}")
    slots.record(event="manual_rollback", version=slots.version(other), slot=other)
    return f"now running slot {other} ({slots.version(other)})"


def apply_request(slots: Slots, apply_dir: Path = APPLY_DIR, upload: Path = UPLOAD, trust: Path = TRUST,
                  restart: bool = True) -> dict:
    """Root oneshot (zoe-ems-update-apply.path): run the request Core staged, leave result.json."""
    request_file = apply_dir / "request.json"
    try:
        request = json.loads(request_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"ok": False, "message": "no readable request"}
    action = request.get("action")
    try:
        if action == "install":
            data = upload.read_bytes()
            if len(data) != request.get("size") or sha256(data) != request.get("sha256"):
                raise UpdateError("uploaded package does not match the requested hash")
            message = install(upload, slots, trust, restart)
        elif action == "rollback":
            message = rollback(slots, restart)
        else:
            raise UpdateError(f"unknown request {action!r}")
        result = {"ok": True, "message": message}
    except (UpdateError, tarfile.TarError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        result = {"ok": False, "message": str(exc)}
    result.update(action=action, by=request.get("by"), utc=time.time())
    temporary = apply_dir / ".result.json"
    temporary.write_text(json.dumps(result), encoding="utf-8")
    os.chmod(temporary, 0o644)
    os.replace(temporary, apply_dir / "result.json")
    request_file.unlink(missing_ok=True)
    upload.unlink(missing_ok=True)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("install").add_argument("package", type=Path)
    commands.add_parser("rollback")
    commands.add_parser("trust").add_argument("public_pem", type=Path)
    commands.add_parser("revoke").add_argument("key_id")
    commands.add_parser("apply-request", help="run the request staged by the Web tab (systemd path unit)")
    args = parser.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("run as root (sudo)")
    slots = Slots()
    try:
        if args.command == "status":
            active = slots.active()
            trusted = sorted(p.stem for p in TRUST.glob("*.pem")) if TRUST.exists() else []
            revoked = (TRUST / "revoked").read_text().split() if (TRUST / "revoked").exists() else []
            print(json.dumps({"active": active, "versions": {s: slots.version(s) for s in ("a", "b")},
                              "trusted_keys": trusted, "revoked": revoked,
                              "history": slots.load().get("history", [])[-5:]}, indent=1))
        elif args.command == "install":
            print(install(args.package, slots))
        elif args.command == "rollback":
            print(rollback(slots))
        elif args.command == "apply-request":
            result = apply_request(slots)
            print(json.dumps(result))
            if not result["ok"]:
                raise SystemExit(1)
        elif args.command == "trust":
            TRUST.mkdir(mode=0o755, parents=True, exist_ok=True)
            kid = key_id(args.public_pem)
            shutil.copy(args.public_pem, TRUST / f"{kid}.pem")
            os.chmod(TRUST / f"{kid}.pem", 0o644)
            print(f"trusted key {kid}")
        elif args.command == "revoke":
            TRUST.mkdir(mode=0o755, parents=True, exist_ok=True)
            with open(TRUST / "revoked", "a") as handle:
                handle.write(args.key_id + "\n")
            (TRUST / f"{args.key_id}.pem").unlink(missing_ok=True)
            print(f"revoked key {args.key_id}")
    except (UpdateError, tarfile.TarError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"update refused: {exc}", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
