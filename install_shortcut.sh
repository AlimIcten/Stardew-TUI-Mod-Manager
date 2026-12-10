#!/usr/bin/env bash
# Masaüstüne ve uygulama menüsüne Stardew-TUI kısayolu (.desktop) oluşturur.
set -e

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
LAUNCHER="$SCRIPT_DIR/stardew-tui.sh"
chmod +x "$LAUNCHER"

DESKTOP_DIR="$(xdg-user-dir DESKTOP 2>/dev/null)"
[ -z "$DESKTOP_DIR" ] || [ "$DESKTOP_DIR" = "$HOME" ] && DESKTOP_DIR="$HOME/Desktop"
APPS_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
mkdir -p "$DESKTOP_DIR" "$APPS_DIR"

# Steam kurulumundaki oyun ikonunu kullanmayı dene, yoksa sistem ikonuna düş
ICON="applications-games"
for candidate in \
    "$HOME/.local/share/icons/hicolor/256x256/apps/steam_icon_413150.png" \
    "$HOME/.local/share/icons/hicolor/128x128/apps/steam_icon_413150.png" \
    "$HOME/.local/share/icons/hicolor/64x64/apps/steam_icon_413150.png"; do
    if [ -f "$candidate" ]; then ICON="$candidate"; break; fi
done

write_entry() {
    cat > "$1" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=Stardew-TUI Mod Manager
GenericName=Stardew Valley Mod Yöneticisi
Comment=Stardew Valley için Symlink tabanlı terminal mod ve profil yöneticisi
Exec="$LAUNCHER"
Path=$SCRIPT_DIR
Icon=$ICON
Terminal=false
Categories=Game;Utility;
Keywords=stardew;smapi;mod;nexus;
StartupNotify=false
EOF
    chmod +x "$1"
}

write_entry "$DESKTOP_DIR/stardew-tui.desktop"
write_entry "$APPS_DIR/stardew-tui.desktop"

# KDE / GNOME: masaüstü dosyasını "güvenilir" olarak işaretle
if command -v gio >/dev/null 2>&1; then
    gio set "$DESKTOP_DIR/stardew-tui.desktop" metadata::trusted true 2>/dev/null || true
fi
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS_DIR" 2>/dev/null || true

echo "[OK] Masaüstü kısayolu: $DESKTOP_DIR/stardew-tui.desktop"
echo "[OK] Uygulama menüsü:   $APPS_DIR/stardew-tui.desktop"
