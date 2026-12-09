"""Build and sign a zoe-ems update package (M6). Run on the build machine, never on the gateway.

  python scripts/make_package.py keygen keys/                    # once: keys/zoe-sign.pem (secret) + .pub.pem
  python scripts/make_package.py build 1.4.0 --key keys/zoe-sign.pem --out dist/
Copy only the .pub.pem to the gateway (zoe_ems.update trust). The secret key never leaves this machine.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def key_id(public_pem: Path) -> str:
    der = subprocess.run(["openssl", "pkey", "-pubin", "-in", str(public_pem), "-outform", "DER"],
                         capture_output=True, check=True).stdout
    return hashlib.sha256(der).hexdigest()[:16]


def keygen(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    secret, public = directory / "zoe-sign.pem", directory / "zoe-sign.pub.pem"
    if secret.exists():
        raise SystemExit(f"{secret} exists")
    subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", str(secret)], check=True)
    subprocess.run(["openssl", "pkey", "-in", str(secret), "-pubout", "-out", str(public)], check=True)
    print(f"key_id {key_id(public)}: keep {secret} secret, install {public} on gateways")


def add(bundle: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size, info.mtime, info.mode = len(data), int(time.time()), 0o644
    bundle.addfile(info, io.BytesIO(data))


def build(version: str, secret: Path, out: Path) -> Path:
    files = sorted(p for p in (ROOT / "zoe_ems").rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts
                   and (p.suffix == ".py" or "static" in p.parts or ("profiles" in p.parts and p.suffix == ".yaml")))
    payload_buffer = io.BytesIO()
    hashes = {}
    with tarfile.open(fileobj=payload_buffer, mode="w:gz") as payload:
        for path in files:
            name = path.relative_to(ROOT).as_posix()
            data = path.read_bytes()
            hashes[name] = hashlib.sha256(data).hexdigest()
            add(payload, name, data)
    payload_bytes = payload_buffer.getvalue()
    public = Path(tempfile.mkdtemp()) / "pub.pem"
    subprocess.run(["openssl", "pkey", "-in", str(secret), "-pubout", "-out", str(public)], check=True)
    manifest = json.dumps({"name": "zoe-ems", "version": version, "created": round(time.time()),
                           "key_id": key_id(public), "payload_sha256": hashlib.sha256(payload_bytes).hexdigest(),
                           "files": hashes}, indent=1).encode()
    with tempfile.TemporaryDirectory() as temporary:
        message, sig = Path(temporary, "m"), Path(temporary, "s")
        message.write_bytes(manifest)
        subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", str(secret), "-rawin", "-in", str(message),
                        "-out", str(sig)], check=True)
        signature = sig.read_bytes()
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"zoe-ems-{version}.zpkg"
    with tarfile.open(target, "w") as bundle:
        add(bundle, "manifest.json", manifest)
        add(bundle, "manifest.sig", signature)
        add(bundle, "payload.tar.gz", payload_bytes)
    print(f"{target} ({len(files)} files, key {key_id(public)})")
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("keygen").add_argument("directory", type=Path)
    builder = commands.add_parser("build")
    builder.add_argument("version")
    builder.add_argument("--key", type=Path, required=True)
    builder.add_argument("--out", type=Path, default=Path("dist"))
    args = parser.parse_args()
    if args.command == "keygen":
        keygen(args.directory)
    else:
        build(args.version, args.key, args.out)


if __name__ == "__main__":
    sys.exit(main())
