# iphone-homescreen-relayout

Reorganize your iPhone home screen by category from a Mac — **no jailbreak, no app to install on the phone**, over **USB or wirelessly over Wi-Fi**. Preview first, automatic backup, one-command restore.

在 Mac 上按分类一键整理 iPhone 桌面图标：**不用越狱、不用在手机上装 App**，支持 **USB 和 Wi-Fi 无线（不插线）**。先预览、自动备份、一条命令还原。

---

## Highlights / 核心卖点

- **No jailbreak, no on-device app.** Uses Apple's own SpringBoard services through [`pymobiledevice3`](https://github.com/doronz88/pymobiledevice3).
- **USB or wireless.** `--wireless` rides the macOS native wireless tunnel (Apple `remoted` / `remotepairingd`, no root), so a paired iPhone on the same Wi-Fi can be reorganized without a cable.
- **Preview before writing.** `plan` prints the resulting pages and folders and changes nothing.
- **Automatic backups.** `apply` and `restore` always save the current layout to `./backups/` first.
- **One-command restore.** `restore <backup.json>` puts the old layout back.
- **Config-driven.** Describe your folders in a small JSON file (`layout.example.json`). Apps you didn't categorize go into an "Other" folder; the Dock and first-page widgets are kept.
- **Multiple devices.** Pick one with `--udid`; list them with `devices`.

中文要点：不用越狱、不用装 App；USB 或 Wi-Fi 无线都能用；`plan` 只预览不改手机；`apply` / `restore` 前自动备份到 `./backups/`；`restore` 一键还原；分类规则写在 JSON 里，未分类的 App 自动收进「Other」。

## Requirements / 环境要求

- A Mac (the wireless mode uses macOS system services; USB mode also works on Linux/Windows where usbmux is available).
- Python 3.9+.
- An iPhone that has been paired with this Mac once ("Trust This Computer"), with Developer Mode enabled.
- For wireless: the iPhone must be on the same Wi-Fi network as the Mac and reachable by macOS.

## Install / 安装

~~~bash
git clone https://github.com/runesleo/iphone-homescreen-relayout.git
cd iphone-homescreen-relayout
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp layout.example.json layout.json   # then edit layout.json
~~~

## Usage / 使用

~~~bash
# List reachable iPhones
python relayout.py devices
python relayout.py --wireless devices

# 1. Preview the new layout (read-only)
python relayout.py plan
python relayout.py --wireless --udid <UDID> --layout layout.json plan

# 2. Back up the current layout explicitly (optional; apply/restore back up automatically)
python relayout.py backup

# 3. Apply (backs up first, then writes, then reads back and compares icon counts)
python relayout.py apply
python relayout.py --wireless apply

# 4. Undo
python relayout.py restore backups/homescreen-XXXXXX-before-apply-YYYYMMDD-HHMMSS.json
~~~

### Layout config / 布局配置

~~~json
{
  "loose": [],
  "pages": [
    ["Social", "AI", "Productivity", "Finance", "Tools"],
    ["Shopping", "Travel", "Media", "Reading"]
  ],
  "folders": {
    "Social": ["com.tencent.xin", "com.atebits.Tweetie2"],
    "AI": ["com.openai.chat", "com.anthropic.claude"]
  }
}
~~~

- `pages`: folder names per home-screen page, in order.
- `folders`: folder name → list of bundle identifiers.
- `loose` (optional): bundle identifiers kept outside folders on the first page.
- `usage` (optional): path to a JSON `{bundle_id: {"launch": count}}`; apps inside each folder are sorted by launch count.
- `other_folder` (optional): rename the catch-all folder (default `Other`).

To find bundle identifiers of installed apps: `pymobiledevice3 apps list`.

Tip: home-screen backups are JSON dumps of your layout (app names and bundle identifiers). They are git-ignored by default — don't commit them if you publish your repo.

## How it works / 原理

SpringBoard exposes the home-screen layout as a nested list (Dock, pages, folders). `relayout.py` reads it (`getIconState`), rebuilds pages of category folders from your config, and writes it back (`setIconState`). Over USB this goes through usbmux/lockdown; with `--wireless` it goes through the macOS native RemoteXPC tunnel (`pymobiledevice3.remote.native_tunnel.NativeRemotedTunnel`), which needs no root.

## iOS Automation / WDA Troubleshooting Notes（实战避坑指南）

Notes from running iPhones as automation devices with WebDriverAgent (WDA) / XCTest alongside this tool.

1. **The "Enter iPhone Passcode for XCTest / Enable UI Automation" prompt (iOS 15+).**
   When a passcode is set, iOS requires the passcode on the device itself before UI Automation can be enabled. Nothing on the Mac can type it. The authorization normally survives until the automation session is torn down — e.g. the phone reboots, or iOS kills the automation services under memory pressure — after which the prompt appears again.

   设了锁屏密码的 iPhone，开启 UI 自动化时必须在手机上输一次密码，Mac 端无法代输；手机重启或系统因内存压力回收自动化服务后会再次弹出。

2. **Keep-alive loops can re-trigger the prompt.**
   A watchdog that relaunches WDA every few minutes will keep bringing the passcode prompt back to the screen while it is unanswered. Make the watchdog pause and notify instead of retrying blindly.

   定时保活脚本在没人处理弹窗时反复重试，会不断把密码框顶出来；应改为暂停并通知。

3. **Why a dedicated automation phone may refuse to turn off its passcode.**
   On the automation phone we used, *Settings → Face ID & Passcode → Turn Passcode Off* was visible but disabled, with the note that a passcode is required while Face ID is set up. Screen Time restrictions, configuration profiles/MDM and Advanced Data Protection were all off. Resetting Face ID (*Reset Face ID*) re-enabled *Turn Passcode Off*; iOS then asked for the Apple Account password to confirm.
   Resetting Face ID and turning off the passcode removes a layer of device security — only do it on a dedicated test/automation device you control.

   专用自动化机上「关闭密码」是灰的，原因是已设置面容 ID；先「重设面容 ID」后才能关闭密码，最后要输 Apple 账户密码确认。这会降低设备安全性，只建议在自己可控的专用测试机上做。

4. **Auto-Lock.** Set *Settings → Display & Brightness → Auto-Lock → Never* on an automation device so the lock screen doesn't interrupt runs.

5. **Wireless reachability.** The iPhone and the Mac must be on the same Wi-Fi network / subnet. A phone joined to a different SSID or VLAN will time out even though it looks connected. USB port forwarding (`iproxy`) remains the most reliable fallback.

6. **Direct wireless WDA launch vs. USB-then-Wi-Fi.** Launching WDA directly over the wireless developer channel can fail on some setups; starting it over USB and then controlling it over the network is a more reliable pattern. Home-screen relayout does not need WDA at all.

## Disclaimer

This tool writes your home-screen layout. Always keep the automatic backups, and review the `plan` output before `apply`. Use it only on devices you own.

## License

[MIT](LICENSE) © 2026 Leo Zhang (runesleo)
