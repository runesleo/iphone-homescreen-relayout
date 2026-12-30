#!/usr/bin/env python3
"""Relayout an iPhone home screen by category, over USB or wirelessly over Wi-Fi.

Commands:
  devices                       list reachable iPhones (USB/usbmux, or --wireless)
  backup  [--out FILE]          save the current home screen layout to a JSON file
  plan                          preview the new layout without changing the phone
  apply                         back up the current layout, then write the new one
  restore BACKUP.json           write a previously saved layout back to the phone

Connection:
  default        USB (usbmux). Network-paired devices visible to usbmux are also usable.
  --wireless     macOS native wireless tunnel (Apple remoted / remotepairingd, no root),
                 via pymobiledevice3's NativeRemotedTunnel. Requires a Mac and an
                 iPhone that was paired with it and has Wi-Fi sync / developer access.

Layout config (--layout FILE, JSON):
  {
    "loose":   ["com.apple.mobilesafari"],          # optional: apps kept loose on page 1
    "pages":   [["Social", "AI"], ["Tools"]],       # folder names per page, in order
    "folders": {"Social": ["com.atebits.Tweetie2"], "AI": ["com.openai.chat"]},
    "other_folder": "Other",                        # optional name for the catch-all folder
    "usage":   "usage.json"                         # optional: {bundle_id: {"launch": N}}
  }
Apps not listed in any folder go into the "Other" folder. The Dock and widgets on the
first page are preserved. Every write is preceded by an automatic backup.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import re
import tempfile
import time
from contextlib import asynccontextmanager, suppress

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE_SLOTS = 24
FOLDER_PAGE_SLOTS = 9
CATCH_ALLS = {
    "other_folder": "Other",
    "offloaded_folder": "Offloaded",
    "webclips_folder": "Web Clips",
}


# ---------------------------------------------------------------- layout logic

def walk(items, sink):
    for i in items:
        if not isinstance(i, dict):
            continue
        if i.get("listType") == "folder":
            for page in i.get("iconLists", []):
                walk(page, sink)
        elif "gridSize" not in i:
            sink.append(i)


def identifier(value):
    return value if isinstance(value, str) and value.strip() else None


def icon_id(i):
    bundle = identifier(i.get("bundleIdentifier"))
    display = identifier(i.get("displayIdentifier"))
    if i.get("webClipURL") and (bundle or display):
        return (bundle, display, i["webClipURL"])
    return bundle or display


def chunk(icons, n):
    return [icons[k:k + n] for k in range(0, len(icons), n)] or [[]]


def index_icons(pages):
    by_id = {}
    for page in pages:
        found = []
        walk(page, found)
        for icon in found:
            # Only keyed apps can be duplicates. Keep each anonymous icon in order.
            key = icon_id(icon) or object()
            if key not in by_id or icon.get("displayName"):
                by_id[key] = icon
    return by_id


def count_icons(state):
    return len(index_icons(state))


def validate_state(state):
    def validate_page(page, location, in_folder=False):
        if not isinstance(page, list):
            raise SystemExit(f"error: {location} must be a list of icon objects")
        for item in page:
            if not isinstance(item, dict):
                raise SystemExit(f"error: {location} must be a list of icon objects")
            if item.get("listType") != "folder":
                continue
            if in_folder:
                raise SystemExit(f"error: nested folder in {location}")
            if "gridSize" in item:
                raise SystemExit(f"error: folder in {location} cannot have gridSize")
            pages = item.get("iconLists")
            if not isinstance(pages, list):
                raise SystemExit(f"error: folder in {location} requires an iconLists list")
            for n, child_page in enumerate(pages):
                validate_page(child_page, f"{location} folder page {n}", in_folder=True)

    if not isinstance(state, list) or not state:
        raise SystemExit("error: expected a non-empty list of pages starting with the Dock")
    for n, page in enumerate(state):
        validate_page(page, f"state page {n}")


def validate_config(config):
    def valid_name(name):
        return isinstance(name, str) and bool(name.strip())

    def valid_ids(items):
        return isinstance(items, list) and all(valid_name(i) for i in items)

    if not isinstance(config, dict):
        raise SystemExit("error: layout config must be a JSON object")
    if not isinstance(config.get("pages"), list):
        raise SystemExit("error: pages must be a list of lists of folder names")
    listed = set()
    for n, page in enumerate(config["pages"], 1):
        if not isinstance(page, list) or not all(valid_name(name) for name in page):
            raise SystemExit(f"error: pages entry {n} must be a list of non-empty folder names")
        for name in page:
            if name in listed:
                raise SystemExit(f"error: duplicate folder in pages: {name}")
            listed.add(name)

    if not isinstance(config.get("folders"), dict):
        raise SystemExit("error: folders must be a JSON object")
    assigned = {}
    for name, ids in config["folders"].items():
        if not valid_name(name):
            raise SystemExit("error: folders must have non-empty string keys")
        if not valid_ids(ids):
            raise SystemExit(f"error: folders[{name!r}] must be a list of non-empty app ID strings")
        for bid in ids:
            previous = assigned.setdefault(bid, name)
            if previous != name:
                raise SystemExit(f"error: bundle ID {bid!r} assigned to both {previous!r} and {name!r}")
    if not valid_ids(config.get("loose", [])):
        raise SystemExit("error: loose must be a list of non-empty app ID strings")
    if config.get("usage") is not None and not isinstance(config["usage"], str):
        raise SystemExit("error: usage must be a path string or null")
    for key, default in CATCH_ALLS.items():
        name = config.get(key, default)
        if not valid_name(name):
            raise SystemExit(f"error: {key} must be a non-empty string")
        listed.add(name)
    missing = config["folders"].keys() - listed
    if missing:
        raise SystemExit("error: folders missing from pages: " + ", ".join(sorted(missing)))


def validate_usage(usage):
    if not isinstance(usage, dict):
        raise SystemExit("error: usage must be a JSON object mapping app IDs to launch data")


def launch_count(entry):
    value = entry.get("launch") if isinstance(entry, dict) else None
    if type(value) is int or (type(value) is float and math.isfinite(value)):
        return value
    return 0


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise SystemExit(f"error: cannot read JSON from {path}: {exc}") from exc


def save_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False)
    try:
        with tmp:
            json.dump(data, tmp, ensure_ascii=False, indent=1, default=str)
            tmp.flush()
        os.replace(tmp.name, path)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(tmp.name)
        raise


def build(state, config, usage):
    """Return (new_state, folders, non_dock_icon_count)."""
    validate_state(state)
    validate_config(config)
    validate_usage(usage)
    other, offloaded, webclips = (config.get(k, v) for k, v in CATCH_ALLS.items())

    dock = state[0]
    dock_icons = []
    walk(dock, dock_icons)
    dock_ids = {bid for i in dock_icons if (bid := icon_id(i))}
    widgets_page = [i for i in state[1] if "gridSize" in i] if len(state) > 1 else []
    by_id = index_icons(state[1:])
    home = {b: name for name, ids in config["folders"].items() for b in ids}
    loose_ids = [b for b in dict.fromkeys(config.get("loose", []))
                 if b in by_id and b not in dock_ids]

    folders = {name: [] for page in config["pages"] for name in page}
    trailing = [name for name in dict.fromkeys((other, offloaded, webclips)) if name not in folders]
    for name in trailing:
        folders[name] = []

    for bid, i in by_id.items():
        if bid in dock_ids or bid in loose_ids:
            continue
        if i.get("webClipURL"):
            folders[webclips].append(i)
        elif bid in home:
            folders[home[bid]].append(i)
        elif not identifier(i.get("bundleIdentifier")):
            folders[offloaded].append(i)
        else:
            folders[other].append(i)

    order = {b: n for n, b in enumerate(home)}
    for name, items in folders.items():
        if name != webclips:
            items.sort(key=lambda i: (-launch_count(usage.get(icon_id(i))),
                                      order.get(icon_id(i), 999),
                                      i.get("displayName") or ""))

    def folder(name):
        return {"displayName": name, "listType": "folder",
                "iconLists": chunk(folders[name], FOLDER_PAGE_SLOTS)}

    pages = [[by_id[b] for b in loose_ids]] if loose_ids else []
    for page_names in config["pages"]:
        items = [folder(n) for n in page_names if folders[n]]
        if not items:
            continue
        if len(pages) == 1 and len(pages[0]) + len(items) <= PAGE_SLOTS:
            pages[0].extend(items)
        else:
            pages.append(items)
    for extra in trailing:
        if folders[extra]:
            if not pages or len(pages[-1]) >= PAGE_SLOTS:
                pages.append([])
            pages[-1].append(folder(extra))
    for p in pages:
        if len(p) > PAGE_SLOTS:
            raise SystemExit(f"error: a page would hold {len(p)} items (max {PAGE_SLOTS}); "
                             "split folders across pages")

    head = [dock] + ([widgets_page] if widgets_page else [])
    total = len(loose_ids) + sum(map(len, folders.values()))
    return head + pages, folders, total


def describe(state, folders, total, config):
    webclips = config.get("webclips_folder", "Web Clips")
    for n, page in enumerate(state[1:], 1):
        names = []
        for i in page:
            label = i.get("displayName") or "?"
            if i.get("listType") == "folder":
                inner = sum(len(p) for p in i.get("iconLists", []))
                label = f"[{label}:{inner}]"
            elif "gridSize" in i:
                label = f"<widget {label}>"
            names.append(label)
        print(f"page {n} ({len(page)} slots): {' '.join(names)}")
    for name, items in folders.items():
        if items and name != webclips:
            print(f"  [{name}] {len(items)}: " + " ".join(i.get("displayName") or "?" for i in items))
    print("total icons:", total)


# ---------------------------------------------------------------- connections

@asynccontextmanager
async def open_springboard(udid, wireless):
    from pymobiledevice3.services.springboard import SpringBoardServicesService

    if wireless:
        if platform.system() != "Darwin":
            raise SystemExit("error: --wireless uses the macOS native tunnel and only works on a Mac")
        from pymobiledevice3.remote.native_tunnel import NativeRemotedTunnel
        async with NativeRemotedTunnel(serial=udid) as rsd:
            async with SpringBoardServicesService(rsd) as sb:
                yield sb
    else:
        from pymobiledevice3.lockdown import create_using_usbmux
        lockdown = await create_using_usbmux(serial=udid)
        try:
            async with SpringBoardServicesService(lockdown) as sb:
                yield sb
        finally:
            await lockdown.close()


async def list_devices(wireless):
    out = []
    if wireless:
        from pymobiledevice3.remote.native_tunnel import browse_native_devices
        for d in await browse_native_devices():
            if not isinstance(d, dict):
                continue
            info = d.get("deviceInfo", d)
            if not isinstance(info, dict):
                info = d
            out.append({"udid": info.get("udid") or info.get("identifier") or d.get("udid"),
                        "name": info.get("name") or info.get("deviceName"),
                        "via": "wireless"})
    else:
        from pymobiledevice3 import usbmux
        for d in await usbmux.list_devices():
            out.append({"udid": d.serial, "name": None, "via": d.connection_type})
    return out


async def resolve_udid(udid, wireless):
    if udid:
        return udid
    serials = sorted({d["udid"] for d in await list_devices(wireless) if d.get("udid")})
    if len(serials) == 1:
        return serials[0]
    if not serials:
        raise SystemExit("error: no iPhone found; connect it over USB or add --wireless "
                         "(run the 'devices' command to check)")
    raise SystemExit("error: several iPhones found, pass --udid: " + ", ".join(serials))


# ---------------------------------------------------------------- commands

def backup_path(backup_dir, udid, tag):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    device = re.sub(r"[^A-Za-z0-9_-]", "_", udid[-6:] or "device")
    base = os.path.join(backup_dir, f"homescreen-{device}-{tag}-{stamp}")
    path = base + ".json"
    suffix = 0
    while os.path.exists(path):
        suffix += 1
        path = f"{base}-{suffix}.json"
    return path


async def run(args):
    if args.command == "devices":
        for d in await list_devices(args.wireless):
            print(d["udid"], d["via"], d.get("name") or "")
        return

    if args.command == "restore":
        restore_state = load_json(args.backup)
        validate_state(restore_state)
    elif args.command in ("plan", "apply"):
        config = load_json(args.layout)
        validate_config(config)
        usage = {}
        if config.get("usage"):
            upath = config["usage"]
            if not os.path.isabs(upath):
                upath = os.path.join(os.path.dirname(os.path.abspath(args.layout)), upath)
            if os.path.exists(upath):
                usage = load_json(upath)
                validate_usage(usage)

    udid = await resolve_udid(args.udid, args.wireless)

    async with open_springboard(udid, args.wireless) as sb:
        if args.command == "restore":
            current = await sb.get_icon_state()
            validate_state(current)
            path = backup_path(args.backup_dir, udid, "before-restore")
            save_json(path, current)
            print("backup of current layout:", path)
            await sb.set_icon_state(restore_state)
            after = await sb.get_icon_state()
            print(f"restored {args.backup}; icons now: {count_icons(after)}")
            return

        state = await sb.get_icon_state()

        if args.command == "backup":
            validate_state(state)
            path = args.out or backup_path(args.backup_dir, udid, "backup")
            save_json(path, state)
            print("saved:", path, "| icons:", count_icons(state))
            return

        pages, folders, total = build(state, config, usage)
        print(f"current layout: {len(state) - 1} page(s) + dock, {count_icons(state)} icons")
        describe(pages, folders, total, config)

        if args.save:
            save_json(args.save, pages)
            print("planned layout written to:", args.save)

        if args.command == "plan":
            print("(plan only: nothing was changed on the phone)")
            return

        path = backup_path(args.backup_dir, udid, "before-apply")
        save_json(path, state)
        print("backup:", path)
        await sb.set_icon_state(pages)
        after = await sb.get_icon_state()
        before_n, after_n = count_icons(state), count_icons(after)
        print(f"applied. icons before: {before_n}, after: {after_n}")
        if after_n != before_n:
            print(f"warning: icon count changed; restore with: restore {path}")


def main():
    p = argparse.ArgumentParser(description="Relayout an iPhone home screen by category (USB or wireless).")
    p.add_argument("--udid", help="device UDID (optional if exactly one iPhone is reachable)")
    p.add_argument("--wireless", action="store_true",
                   help="use the macOS native wireless tunnel instead of USB")
    p.add_argument("--layout", default=os.path.join(HERE, "layout.json"),
                   help="layout config JSON (default: layout.json next to this script)")
    p.add_argument("--backup-dir", default=os.path.join(os.getcwd(), "backups"),
                   help="directory for automatic backups (default: ./backups)")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("devices", help="list reachable iPhones")
    b = sub.add_parser("backup", help="save the current layout")
    b.add_argument("--out", help="output file (default: backups/homescreen-...)")
    pl = sub.add_parser("plan", help="preview the new layout (read-only)")
    pl.add_argument("--save", help="also write the planned layout to this JSON file")
    ap = sub.add_parser("apply", help="back up, then write the new layout")
    ap.add_argument("--save", help="also write the planned layout to this JSON file")
    r = sub.add_parser("restore", help="write a saved layout back")
    r.add_argument("backup", help="layout JSON produced by backup, plan or apply")
    args = p.parse_args()

    if args.command in ("plan", "apply") and not os.path.exists(args.layout):
        raise SystemExit(f"error: layout config not found: {args.layout} "
                         "(copy layout.example.json to layout.json and edit it)")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
