#!/usr/bin/env bash
# Installs dvarapala root-owned, so an AI agent running as your user can't
# edit what the approval window shows or what runs as root. Run it as your
# user from a clone of this repo; it calls sudo.
#
#   ./install.sh            install whatever differs
#   ./install.sh --check    list what differs, exit 1 if anything does
#   ./install.sh --uninstall
#
# Installs:
#   /usr/local/bin/dvarapala                 the CLI / MCP server agents call
#   /usr/local/lib/dvarapala/dialog.py       the approval window (GTK 4)
#   /usr/local/lib/dvarapala/remote.py       answering from the phone, through ekatva
#   /usr/local/lib/dvarapala/runner.py       runs the approved commands as root
#   /usr/local/lib/dvarapala/rules.py        the request rules (CLI, window and root check)
#   /usr/local/lib/dvarapala/{phone,pair,phoneroot}.py
#                                          approving from your phone, anywhere (ntfy,
#                                          end-to-end encrypted, fingerprint passkey)
#   /etc/systemd/system/dvarapala-phone.socket, dvarapala-phone@.service
#                                          the root check for phone approvals,
#                                          started only when one arrives
#   /usr/local/lib/dvarapala/userrun.py      runs the approved commands as you
#   /usr/local/lib/dvarapala/{config,data}/  empty XDG dirs for the window, so
#                                          your GTK CSS can't restyle it
#   /usr/local/bin/{anumati,vayu-elevate}  -> dvarapala (its old names, kept working)
#   /usr/local/bin/sudo                      plain sudo, except inside an agent
#                                          sandbox, where it points the agent at
#                                          dvarapala (lib/sudo-hint)
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
lib=/usr/local/lib/dvarapala
mode=${1:-install}

if [ "$mode" = "--uninstall" ]; then
  sudo systemctl disable --now dvarapala-phone.socket 2>/dev/null || true
  sudo rm -f /etc/systemd/system/dvarapala-phone.socket /etc/systemd/system/dvarapala-phone@.service
  sudo rm -rf /etc/dvarapala /var/lib/dvarapala
  sudo systemctl daemon-reload
  sudo rm -rf /usr/local/bin/dvarapala "$lib"
  for old in anumati vayu-elevate; do [ -L "/usr/local/bin/$old" ] && sudo rm -f "/usr/local/bin/$old"; done
  # Only our stand-in: never a sudo something else put there.
  if grep -qs "dvarapala's sudo stand-in" /usr/local/bin/sudo; then sudo rm -f /usr/local/bin/sudo; fi
  echo "dvarapala removed (the audit log /var/log/dvarapala.log is kept)"
  exit 0
fi
check=false
[ "$mode" = "--check" ] && check=true

n=0
differs() { n=$((n + 1)); if $check; then echo "differs: $1"; fi; }

# Dependencies: Arch and Debian/Ubuntu package names; others, see the README.
if command -v pacman >/dev/null; then
  missing=()
  for p in python python-gobject gtk4 libadwaita libnotify sudo python-cryptography qrencode; do
    pacman -Q "$p" >/dev/null 2>&1 || missing+=("$p")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    differs "packages not installed: ${missing[*]}"
    $check || sudo pacman -S --needed --noconfirm "${missing[@]}"
  fi
elif command -v apt-get >/dev/null; then
  missing=()
  for p in python3 python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 libnotify-bin sudo python3-cryptography qrencode; do
    dpkg-query -W -f='${Status}' "$p" 2>/dev/null | grep -q 'install ok installed' || missing+=("$p")
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    differs "packages not installed: ${missing[*]}"
    $check || sudo apt-get install -y "${missing[@]}"
  fi
fi
# A sudo already in /usr/local/bin that isn't ours: leave it alone.
sudo_hint=true
if [ -e /usr/local/bin/sudo ] && ! grep -qs "dvarapala's sudo stand-in" /usr/local/bin/sudo; then
  sudo_hint=false
  echo "note: /usr/local/bin/sudo exists and isn't dvarapala's; not replacing it (agents won't get the hint)"
fi

files=(
  "bin/dvarapala:/usr/local/bin/dvarapala"
  "lib/dialog.py:$lib/dialog.py"
  "lib/remote.py:$lib/remote.py"
  "lib/runner.py:$lib/runner.py"
  "lib/userrun.py:$lib/userrun.py"
  "lib/rules.py:$lib/rules.py"
  "lib/phone.py:$lib/phone.py"
  "lib/pair.py:$lib/pair.py"
  "lib/phoneroot.py:$lib/phoneroot.py"
)
# Modules older versions installed and this one no longer uses (the Vyom
# theme and vim keys, before the window became stock Adwaita: ADR 13).
for gone in theme.py keys.py; do
  if [ -e "$lib/$gone" ]; then
    differs "$lib/$gone (no longer used, to remove)"
    $check || sudo rm -f "$lib/$gone"
  fi
done
$sudo_hint && files+=("lib/sudo-hint:/usr/local/bin/sudo")
for pair in "${files[@]}"; do
  src=$here/${pair%%:*} dst=${pair#*:}
  if cmp -s "$src" "$dst" 2>/dev/null && [ "$(stat -c '%U %a' "$dst")" = "root 755" ]; then continue; fi
  differs "$dst"
  $check || sudo install -Dm755 -o root -g root "$src" "$dst"
done
for d in "$lib" "$lib/config" "$lib/data"; do
  if [ -d "$d" ] && [ "$(stat -c '%U %a' "$d")" = "root 755" ]; then continue; fi
  differs "$d (root-owned directory)"
  $check || sudo install -d -m755 -o root -g root "$d"
done

# The root check for phone approvals: socket-activated, idle until one arrives.
units_changed=false
for u in dvarapala-phone.socket dvarapala-phone@.service; do
  if cmp -s "$here/systemd/$u" "/etc/systemd/system/$u" 2>/dev/null; then continue; fi
  differs "/etc/systemd/system/$u"
  $check || sudo install -Dm644 -o root -g root "$here/systemd/$u" "/etc/systemd/system/$u"
  units_changed=true
done
if ! $check && { $units_changed || ! systemctl is-active --quiet dvarapala-phone.socket; }; then
  sudo systemctl daemon-reload
  sudo systemctl enable --now dvarapala-phone.socket
fi

# The old names: root-owned links, so agents and notes that still say
# anumati or vayu-elevate keep working. The old installs' files go.
for old in anumati vayu-elevate; do
  if [ "$(readlink "/usr/local/bin/$old" 2>/dev/null)" != /usr/local/bin/dvarapala ]; then
    differs "/usr/local/bin/$old (link to dvarapala)"
    $check || sudo ln -sfn /usr/local/bin/dvarapala "/usr/local/bin/$old"
  fi
  if [ -e "/usr/local/lib/$old" ]; then
    differs "/usr/local/lib/$old (old install, to remove)"
    $check || sudo rm -rf "/usr/local/lib/$old"
  fi
done

if $check; then
  [ "$n" -eq 0 ] && echo "dvarapala is installed and matches this repo"
  [ "$n" -eq 0 ]
  exit
fi
[ "$n" -eq 0 ] && { echo "dvarapala already up to date"; exit 0; }
echo "dvarapala installed: $n change(s). Try: dvarapala --why 'Test' --cmd 'id'"
