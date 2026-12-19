#!/usr/bin/env python3
"""Build the pinned, application-local agent-browser CDP wait transport.

No global package or executable is modified. Requires Rust/cargo and patch.
The source archive and Cargo.lock checksum every dependency; the manifest
records the source, patch, compiler and resulting executable identities.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import urllib.request

PATCH_ID = "rpa-cdp-wait-v3"
COMMIT = "e7519957b9067c541825afa21a792fbe1f483047"
SOURCE_SHA256 = "c807f6af3b83ed4ccbd1fe7c0eedd446b4273c9b55866df42f5ea640e226bc21"
URL = f"https://codeload.github.com/vercel-labs/agent-browser/tar.gz/{COMMIT}"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / ".rpa/tools/agent-browser-cdp-wait")
    parser.add_argument("--cargo", default=shutil.which("cargo") or "/opt/homebrew/bin/cargo")
    parser.add_argument("--test", action="store_true", help="Run focused native regression tests before installing")
    parser.add_argument("--low-memory", action="store_true", help="Use one job, disable ThinLTO and reduce application-crate optimization; record overrides")
    parser.add_argument("--temp-dir", type=Path, help="Place compiler temporary files in this directory")
    args = parser.parse_args()
    build_env = os.environ.copy()
    overrides = {}
    if args.low_memory:
        overrides.update(CARGO_BUILD_JOBS="1", CARGO_PROFILE_CI_LTO="false")
    if args.temp_dir is not None:
        temporary_root = args.temp_dir.expanduser().resolve()
        temporary_root.mkdir(parents=True, exist_ok=True)
        overrides["TMPDIR"] = str(temporary_root)
    build_env.update(overrides)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    archive = output / "upstream.tar.gz"
    if not archive.exists():
        temporary = output / "upstream.tar.gz.download"
        with urllib.request.urlopen(URL) as response, temporary.open("wb") as stream:
            shutil.copyfileobj(response, stream)
        if sha256(temporary) != SOURCE_SHA256:
            raise SystemExit("Official source archive checksum mismatch; no build performed")
        temporary.replace(archive)
    if sha256(archive) != SOURCE_SHA256:
        raise SystemExit("Cached official source archive checksum mismatch; no build performed")

    # Re-extract the exact upstream files on every build, keeping only Cargo's
    # build cache. A modified source tree cannot silently produce the manifest.
    source = output / f"agent-browser-{COMMIT}"
    if source.exists():
        for child in source.iterdir():
            candidates = list(child.iterdir()) if child.name == "cli" and child.is_dir() else [child]
            for candidate in candidates:
                if candidate == source / "cli/target":
                    continue
                if candidate.is_dir() and not candidate.is_symlink():
                    shutil.rmtree(candidate)
                else:
                    candidate.unlink()
    with tarfile.open(archive) as bundle:
        bundle.extractall(output, filter="data")
    patch = HERE / "cdp-wait.patch"
    subprocess.run(["patch", "--batch", "--forward", "-p1", "-i", str(patch)], cwd=source, check=True)
    cargo_manifest = source / "cli/Cargo.toml"
    memory_args = (["--config", "profile.ci.package.agent-browser.opt-level=0",
                    "--config", "profile.ci.package.agent-browser.codegen-units=256"] if args.low_memory else [])
    command = [args.cargo, "build", "--locked", "--profile", "ci", *memory_args, "--manifest-path", str(cargo_manifest)]
    with (output / "build.log").open("w") as log:
        subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True, env=build_env)
    if args.test:
        with (output / "test.log").open("w") as log:
            subprocess.run([args.cargo, "test", "--locked", "--profile", "ci", *memory_args, "--manifest-path", str(cargo_manifest), "rpa_"], stdout=log, stderr=subprocess.STDOUT, check=True, env=build_env)
    built = source / "cli/target/ci/agent-browser"
    target = output / "agent-browser"
    temporary_binary = output / "agent-browser.installing"
    shutil.copy2(built, temporary_binary)
    temporary_binary.chmod(0o755)
    binary_sha256 = sha256(temporary_binary)
    version = subprocess.check_output([str(temporary_binary), "--version"], text=True).strip()
    manifest = {
        "patch_id": PATCH_ID,
        "binary": target.name,
        "binary_sha256": binary_sha256,
        "version": version,
        "source_tag": "v0.42.0",
        "source_commit": COMMIT,
        "source_url": URL,
        "source_sha256": SOURCE_SHA256,
        "patch_sha256": sha256(patch),
        "cargo_lock_sha256": sha256(source / "cli/Cargo.lock"),
        "cargo_version": subprocess.check_output([args.cargo, "--version"], text=True).strip(),
        "build_command": command,
        "build_environment_overrides": overrides,
        "capability": "explicit_connect_unbounded_cdp_wait",
        "capabilities": ["explicit_connect_unbounded_cdp_wait", "before_input_actionability_v1", "target_resolution_v1"],
        "activation_environment": "RPA_AGENT_BROWSER_CDP_WAIT=unbounded",
        "ordinary_command_timeouts": "upstream defaults",
        "dashboard": "upstream Rust-only build placeholder; unused by browser adapter",
    }
    manifest_temp = output / "manifest.json.installing"
    manifest_temp.write_text(json.dumps(manifest, indent=2) + "\n")
    # A concurrent reader sees either a matching pair or a safe checksum error.
    os.replace(temporary_binary, target)
    os.replace(manifest_temp, output / "manifest.json")
    shutil.copy2(HERE / "LICENSE.upstream", output / "LICENSE.upstream")
    print(json.dumps({"binary": str(target), "manifest": str(output / "manifest.json"), "binary_sha256": binary_sha256}))


if __name__ == "__main__":
    main()
