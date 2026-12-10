#!/usr/bin/env bash
# Stardew-TUI Mod Manager başlatıcısı.
# - Dosya yöneticisinden çift tıklanınca (terminal yoksa) kendini bir terminal penceresinde yeniden açar.
# - Sanal ortam (.venv) yoksa oluşturur ve bağımlılıkları kurar.

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

# Terminal içinde değilsek uygun bir terminal emülatöründe kendimizi yeniden başlat
if [ ! -t 0 ] || [ ! -t 1 ]; then
    SELF="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"
    for term in konsole gnome-terminal kgx ptyxis xfce4-terminal alacritty kitty wezterm foot xterm; do
        if command -v "$term" >/dev/null 2>&1; then
            case "$term" in
                konsole)         exec konsole --hide-menubar -p tabtitle="Stardew-TUI" -e bash "$SELF" ;;
                gnome-terminal)  exec gnome-terminal --title="Stardew-TUI" -- bash "$SELF" ;;
                kgx|ptyxis)      exec "$term" -- bash "$SELF" ;;
                xfce4-terminal)  exec xfce4-terminal --title="Stardew-TUI" -x bash "$SELF" ;;
                wezterm)         exec wezterm start -- bash "$SELF" ;;
                alacritty)       exec alacritty --title "Stardew-TUI" -e bash "$SELF" ;;
                kitty)           exec kitty --title "Stardew-TUI" bash "$SELF" ;;
                *)               exec "$term" -e bash "$SELF" ;;
            esac
        fi
    done
    command -v notify-send >/dev/null 2>&1 && notify-send "Stardew-TUI" "Uygun bir terminal emülatörü bulunamadı."
    exit 1
fi

# Sanal ortamı hazırla
if [ ! -x ".venv/bin/python" ]; then
    echo "[*] İlk çalıştırma: sanal ortam oluşturuluyor..."
    python3 -m venv .venv || { echo "[HATA] venv oluşturulamadı."; read -r -p "Kapatmak için Enter..."; exit 1; }
    .venv/bin/pip install --upgrade pip >/dev/null
    .venv/bin/pip install textual httpx json5 || { echo "[HATA] Bağımlılıklar kurulamadı."; read -r -p "Kapatmak için Enter..."; exit 1; }
fi

.venv/bin/python app.py "$@"
status=$?

if [ $status -ne 0 ]; then
    echo
    echo "[HATA] Stardew-TUI $status koduyla kapandı."
    read -r -p "Pencereyi kapatmak için Enter'a basın..."
fi
exit $status
