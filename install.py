#!/usr/bin/env python3
"""Extract both Osiris timing ZIPs side by side and run this script from Part 1. Uses Python 3.9+."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time

KIT = Path(__file__).resolve().parent
PAYLOAD = KIT / "payload"
PART_TWO = KIT.parent / "Osiris-Timing-Kit-Part-2"
SIMULATOR = "ios-arm64-simulator"
NAMES = {"sams": "glass-app", "diamond": "diamond-ios-sdk", "sdk": "osiris-ios"}
MODULES = ("Osiris", "OsirisBarcode", "OsirisCamera")
SAM_FRAMEWORKS = tuple(f"Carthage/Build/{n}.xcframework" for n in MODULES)
BRIDGE = "Packages/DiamondOsirisBridge/"
SWIFT = ("Sources/Osiris", "Sources/OsirisCamera", "Sources/OsirisBarcode", "Sources/OsirisDigitalLocks")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(path):
    require(not path.is_symlink(), f"Refusing to replace a symlink at {path}")
    if not path.exists():
        return None
    if path.is_file():
        return sha(path.read_bytes())
    require(path.is_dir(), f"Unexpected file type at {path}")
    result = []
    for f in sorted(path.rglob("*")):
        require(not f.is_symlink(), f"Unexpected symlink at {f}")
        if f.is_file() and f.name != ".DS_Store" and not f.name.startswith("._"):
            result.append([f.relative_to(path).as_posix(), sha(f.read_bytes())])
    return sha(json.dumps(result).encode())


def is_link(state):
    return isinstance(state, str) and state.startswith("link:")


def is_framework_slot(path):
    return "/".join(path.parts[-3:]) in SAM_FRAMEWORKS


def target_state(dest):
    # Glass puts individual XCFramework links here. Inspect only the link text.
    if is_framework_slot(dest) and dest.is_symlink():
        return "link:" + sha(os.fsencode(os.readlink(dest)))
    return fingerprint(dest)


def backup_file(folder, item):
    saved = folder / item["repo"] / item["file"]
    if is_link(item["before"]):
        require(item["repo"] == "sams" and item["file"] in SAM_FRAMEWORKS,
                "Unexpected link in backup.")
        return saved.with_suffix(".xcframework.link")
    return saved


def backup_state(saved, expected):
    if is_link(expected):
        require(not saved.is_symlink() and saved.is_file(), f"Invalid link backup at {saved}")
        return "link:" + sha(saved.read_bytes())
    return fingerprint(saved)


def unchanged_source(root, excluded):
    rows = []
    for folder in SWIFT:
        for f in sorted((root / folder).rglob("*.swift")):
            name = f.relative_to(root).as_posix()
            if name not in excluded:
                rows.append([name, sha(f.read_bytes())])
    return sha(json.dumps(rows).encode())


def copy(source, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    if source.is_dir():
        shutil.copytree(source, dest)
    else:
        shutil.copy2(source, dest)


def choose_root(key, explicit, default, dry):
    path = Path(explicit).expanduser() if explicit else default
    if not explicit and not path.is_dir() and sys.stdin.isatty() and not dry:
        text = input(f"Enter the full path to {NAMES[key]} and press Return\n").strip().strip("'\"")
        if text:
            path = Path(text.replace("\\ ", " ")).expanduser()
    require(path.is_dir(), f"Cannot find {path}. Supply --{key} with its full folder path.")
    return path.resolve()


def find_roots(args):
    root = Path(args.root).expanduser().resolve()
    sams = choose_root("sams", args.sams, root / NAMES["sams"], args.dry_run)
    pair = root / "New_Osiris_n_Sample"
    if not (pair / NAMES["diamond"]).is_dir():
        pair = root
    diamond = choose_root("diamond", args.diamond, pair / NAMES["diamond"], args.dry_run)
    sdk = choose_root("sdk", args.sdk, diamond.parent / NAMES["sdk"], args.dry_run)
    return {"sams": sams, "diamond": diamond, "sdk": sdk}


def check_projects(roots, meta, shared):
    sam, diamond, sdk = (roots[k] for k in ("sams", "diamond", "sdk"))
    require((diamond / "Diamond.xcodeproj/project.pbxproj").is_file(), "Select the Diamond repo root.")
    require((sdk / "Package.swift").is_file(), "Select the Osiris SDK repo root.")
    require(sdk.name == "osiris-ios", "Keep the SDK folder named osiris-ios for SwiftPM.")
    sdk_edits = {x["file"] for x in meta["items"] if x["repo"] == "sdk"}
    require(unchanged_source(sdk, sdk_edits) == meta["other_sdk_swift"],
            "The SDK sources differ from 7f1e8f9b. Use the supplied clone revision so Sam’s and Diamond match.")
    lock = (sam / "Cartfile.resolved").read_bytes()
    project = (sam / "Plugins/Scanner/Scanner.xcodeproj/project.pbxproj").read_text()
    app = (sam / "markets/usa-sams/SamsClub-us.xcodeproj/project.pbxproj").read_text()
    for name in MODULES:
        spec = f"BinaryDependencySpecification/{name}.json"
        require(f'binary "{spec}" "2026.9.16"'.encode() in lock and
                "2026.09.16.9-glass-poc.1" in json.loads((sam / spec).read_text())["2026.9.16"],
                f"Unexpected Sam’s dependency for {name}. Check the selected checkout.")
        dep = f"Carthage/Build/{name}.xcframework"
        require(dep in project and dep in app, f"Unexpected project references for {name}.")
    carthage = sam / "Carthage"
    if carthage.is_symlink() or (carthage / "Build").is_symlink():
        require(shared, "Shared Carthage directory detected. Review the destination and add --allow-shared-carthage if intended.")
        print(f"Shared frameworks will change in {(carthage / 'Build').resolve()}")
    cached = carthage / "Cartfile.resolved"
    if not cached.is_file() or cached.read_bytes() != lock:
        print("WARNING — Sam’s dependency setup is incomplete or stale. Its next Xcode build may replace the frameworks.")
        print("Finish normal Sam’s dependency setup and rerun this installer before collecting logs.")
    require((diamond / BRIDGE / "Scripts/swap-osiris-flavor.sh").is_file(), "Missing the Diamond bridge switch script.")
    app_lock = diamond / "Diamond.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
    if app_lock.is_file() and '"osiris-ios"' in app_lock.read_text():
        print("Diamond previously used remote Osiris. Resolve package versions in Xcode before the first build.")


def safe_dest(roots, item, shared):
    key, name = item["repo"], item["file"]
    root = roots[key]
    require(key in NAMES and not Path(name).is_absolute() and ".." not in Path(name).parts, "Invalid target path.")
    if key == "sams":
        require(name in SAM_FRAMEWORKS, "Unexpected Sam’s path.")
    dest = root / name
    require(dest.parent.resolve() == dest.parent or (shared and key == "sams"),
            f"Unexpected linked parent for {dest}")
    return dest


def assemble_framework(key, name, material):
    # Build a temporary copy and check it against the original one-piece manifest.
    # Keep both extracted folders intact for --verify and subsequent installations.
    first = PAYLOAD / key / name
    second = PART_TWO / "payload" / key / name / SIMULATOR
    for part, path in ((1, first), (2, second)):
        require(path.is_dir() and not path.is_symlink(),
                f"Missing or invalid {Path(name).name} in Part {part}. Extract both ZIPs side by side.")
    joined = material / "frameworks" / key / name
    shutil.copytree(first, joined, symlinks=True)
    shutil.copytree(second, joined / SIMULATOR, symlinks=True)
    return joined


def plan_install(roots, meta, material, shared):
    check_projects(roots, meta, shared)
    relative = os.path.relpath(roots["sdk"], roots["diamond"] / BRIDGE)
    require(not any(c in relative for c in ('"', '\\', '\n', '\r')), "Unsupported characters in the relative SDK path.")
    plan = []
    for entry in meta["items"]:
        item = dict(entry)
        key, name = item["repo"], item["file"]
        dest = safe_dest(roots, item, shared)
        src = PAYLOAD / key / name
        if name.endswith(".xcframework"):
            src = assemble_framework(key, name, material)
        require(fingerprint(src) == item["installed"],
                f"Damaged or mismatched payload for {name}. Extract both ZIPs again into the same folder.")
        if key == "diamond" and name.endswith(".swift") and relative != "../../../osiris-ios":
            text = src.read_text().replace("../../../osiris-ios", relative)
            src = material / name
            src.parent.mkdir(parents=True, exist_ok=True)
            src.write_text(text)
            item["installed"] = fingerprint(src)
        current = target_state(dest)
        if current == item["installed"]:
            continue
        if not name.endswith(".xcframework"):
            require(current in item["accepted"], f"Local edits or unexpected revision at {dest}. No files changed.")
        if current is not None and not is_link(current):
            require(src.is_dir() == dest.is_dir(), f"Unexpected file type at {dest}")
        item["before"] = current
        plan.append((item, src, dest))
    return plan


def swap(dest, source, expected, current):
    # Stage next to the destination so no partial framework becomes visible.
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".timing-") as temp:
        previous, staged = Path(temp) / "previous", Path(temp) / "replacement"
        if is_link(expected):
            require(is_framework_slot(dest) and backup_state(source, expected) == expected,
                    f"Invalid link backup for {dest}")
            # A relative link resolves correctly only after the final rename.
            # Never search inside the link or change permissions on its target.
            staged.symlink_to(os.fsdecode(source.read_bytes()))
            require("link:" + sha(os.fsencode(os.readlink(staged))) == expected,
                    f"Could not stage original link for {dest}")
        elif expected is not None:
            copy(source, staged)
            require(fingerprint(staged) == expected, f"Copy failed for {dest}")
            if dest.name.endswith(".xcframework") and source.name != "ZXingCPP.xcframework":
                module = dest.stem
                for binary in staged.glob(f"*/{module}.framework/{module}"):
                    binary.chmod(binary.stat().st_mode | 0o111)
        require(target_state(dest) == current, f"File changed while installing at {dest}")
        if current is not None:
            dest.rename(previous)
        try:
            if expected is not None:
                staged.rename(dest)
        except BaseException:
            if os.path.lexists(previous):
                previous.rename(dest)
            raise


def apply(plan, roots, folder, shared):
    folder.mkdir(parents=True, exist_ok=False)
    for item, _, dest in plan:
        if item["before"] is not None:
            saved = backup_file(folder, item)
            if is_link(item["before"]):
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(os.fsencode(os.readlink(dest)))
            else:
                copy(dest, saved)
            require(backup_state(saved, item["before"]) == item["before"],
                    f"Backup verification failed for {dest}")
    record = dict(roots={k: str(v) for k, v in roots.items()}, items=[i for i, _, _ in plan], shared=shared)
    (folder / "backup.json").write_text(json.dumps(record, indent=2))
    print(f"Verified backup in {folder}", flush=True)
    done = []
    try:
        for item, src, dest in plan:
            swap(dest, src, item["installed"], item["before"])
            done.append((item, dest))
        for item, _, dest in plan:
            require(fingerprint(dest) == item["installed"], f"Verification failed for {dest}")
    except BaseException:
        for item, dest in reversed(done):
            swap(dest, backup_file(folder, item), item["before"], item["installed"])
        print("Rolled back changes.")
        raise


def restore(folder, meta, dry):
    record = json.loads((folder / "backup.json").read_text())
    roots = {k: Path(record["roots"][k]).resolve() for k in NAMES}
    allowed = {(x["repo"], x["file"]) for x in meta["items"]}
    todo = []
    for item in record["items"]:
        require((item["repo"], item["file"]) in allowed, "Unexpected path in backup.")
        dest = safe_dest(roots, item, record["shared"])
        saved = backup_file(folder, item)
        current = target_state(dest)
        if current == item["before"]:
            continue
        require(current == item["installed"], f"Changed after installation, leaving files alone. Review {dest}")
        require(backup_state(saved, item["before"]) == item["before"], f"Could not verify backup for {dest}")
        todo.append((item, saved, dest))
    if not dry:
        for item, saved, dest in todo:
            swap(dest, saved, item["before"], item["installed"])
    print(("Would restore " if dry else "Restored ") + f"{len(todo)} paths.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(KIT.parent), help="Folder containing the projects")
    for k in NAMES:
        parser.add_argument("--" + k, help="Full path to " + NAMES[k])
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--verify", action="store_true", help="Check all installed files without changing them")
    modes.add_argument("--restore", type=Path, metavar="BACKUP", help="Restore a backup folder created by this installer")
    parser.add_argument("--dry-run", action="store_true", help="List changes without modifying the projects")
    parser.add_argument("--allow-shared-carthage", action="store_true", help="Allow changes to linked Carthage directory")
    args = parser.parse_args()
    meta = json.loads((KIT / "manifest.json").read_text())
    if args.restore:
        restore(args.restore.expanduser().resolve(), meta, args.dry_run)
        return
    require((PART_TWO / "payload").is_dir(),
            f"Missing Part 2. Extract Osiris-Timing-Kit-Part-2.zip beside the Part 1 folder.\nExpected {PART_TWO}")
    roots = find_roots(args)
    for key, root in roots.items():
        print(f"{NAMES[key]}  {root}")
    with tempfile.TemporaryDirectory(prefix="osiris-installer-") as temp:
        plan = plan_install(roots, meta, Path(temp), args.allow_shared_carthage)
        if not plan:
            print("Verified all files. Both projects are configured for ZXing 2026.09.16.37.")
            return
        for entry, _, target in plan:
            if is_link(entry["before"]):
                print(f"  Save link and install local framework at {target} (cache stays unchanged)")
            else:
                print(("  Back up and remove " if entry["installed"] is None else "  Install ") + str(target))
        require(not args.verify, "The files above do not match the profiling build.")
        if args.dry_run:
            print(f"Would update {len(plan)} paths. No changes made.")
            return
        folder = KIT / "backups" / time.strftime("%Y%m%d-%H%M%S")
        apply(plan, roots, folder, args.allow_shared_carthage)
        print("Installed and verified. Clean the build folder in Xcode for both apps.")
        print("To undo, run the following from the Part 1 folder")
        print("python3 install.py --restore backups/" + folder.name)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, shutil.Error) as exc:
        sys.exit(f"Stopped — {exc}")
