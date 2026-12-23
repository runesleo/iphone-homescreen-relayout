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
import os
import platform
import sys
import time
from contextlib import asynccontextmanager

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE_SLOTS = 24
FOLDER_PAGE_SLOTS = 9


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


def icon_id(i):
    return i.get("bundleIdentifier") or i.get("displayIdentifier")


def chunk(icons, n):
    return [icons[k:k + n] for k in range(0, len(icons), n)] or [[]]


def count_icons(state):
    ids = set()
    for page in state:
        found = []
        walk(page, found)
        ids.update(icon_id(i) for i in found)
    return len(ids)


def load_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1, default=str)


def build(state, config, usage):
    """Return (new_state, folders, total_icon_count)."""
    other = config.get("other_folder", "Other")
    offloaded = config.get("offloaded_folder", "Offloaded")
    webclips = config.get("webclips_folder", "Web Clips")

    dock = state[0]
    widgets_page = [i for i in state[1] if isinstance(i, dict) and "gridSize" in i] if len(state) > 1 else []
    icons = []
    for page in state[1:]:
        walk(page, icons)

    by_id = {}
    for i in icons:
        bid = icon_id(i)
        # the same app can appear twice; prefer the entry that carries a display name
        if bid not in by_id or i.get("displayName"):
            by_id[bid] = i

    dock_ids = {icon_id(i) for i in dock}
    home = {b: name for name, ids in config["folders"].items() for b in ids}
    loose_ids = [b for b in config.get("loose", []) if b in by_id]

    folders = {name: [] for page in config["pages"] for name in page}
    for extra in (other, offloaded, webclips):
        folders.setdefault(extra, [])

    for bid, i in by_id.items():
        if bid in dock_ids or bid in loose_ids:
            continue
        if i.get("webClipURL"):
            folders[webclips].append(i)
        elif bid in home:
            folders[home[bid]].append(i)
        elif not i.get("bundleIdentifier"):
            folders[offloaded].append(i)
        else:
            folders[other].append(i)

    order = {b: n for n, b in enumerate(home)}
    for name, items in folders.items():
        if name != webclips:
            items.sort(key=lambda i: (-usage.get(icon_id(i), {}).get("launch", 0),
                                      order.get(icon_id(i), 999),
                                      i.get("displayName") or ""))

    def folder(name):
        return {"displayName": name, "listType": "folder",
                "iconLists": chunk(folders[name], FOLDER_PAGE_SLOTS)}

    pages = [[by_id[b] for b in loose_ids]]
    for page_names in config["pages"]:
        if len(pages) > 1 or len(pages[0]) + len(page_names) > PAGE_SLOTS:
            pages.append([])
        pages[-1].extend(folder(n) for n in page_names if folders[n])
    for extra in (other, offloaded, webclips):
        if folders[extra]:
            pages[-1].append(folder(extra))
    for p in pages:
        if len(p) > PAGE_SLOTS:
            raise SystemExit(f"error: a page would hold {len(p)} items (max {PAGE_SLOTS}); "
                             "split folders across pages")

    head = [dock] + ([widgets_page] if widgets_page else [])
    return head + pages, folders, len(by_id)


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
    return os.path.join(backup_dir, f"homescreen-{udid[-6:]}-{tag}-{stamp}.json")


async def run(args):
    if args.command == "devices":
        for d in await list_devices(args.wireless):
            print(d["udid"], d["via"], d.get("name") or "")
        return

    udid = await resolve_udid(args.udid, args.wireless)

    async with open_springboard(udid, args.wireless) as sb:
        if args.command == "restore":
            current = await sb.get_icon_state()
            path = backup_path(args.backup_dir, udid, "before-restore")
            save_json(path, current)
            print("backup of current layout:", path)
            await sb.set_icon_state(load_json(args.backup))
            after = await sb.get_icon_state()
            print(f"restored {args.backup}; icons now: {count_icons(after)}")
            return

        state = await sb.get_icon_state()

        if args.command == "backup":
            path = args.out or backup_path(args.backup_dir, udid, "backup")
            save_json(path, state)
            print("saved:", path, "| icons:", count_icons(state))
            return

        config = load_json(args.layout)
        usage = {}
        if config.get("usage"):
            upath = config["usage"]
            if not os.path.isabs(upath):
                upath = os.path.join(os.path.dirname(os.path.abspath(args.layout)), upath)
            if os.path.exists(upath):
                usage = load_json(upath)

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
