# Stardew-TUI Mod Manager (Linux)

[![CI](https://github.com/AlimIcten/Stardew-TUI-Mod-Manager/actions/workflows/ci.yml/badge.svg)](https://github.com/AlimIcten/Stardew-TUI-Mod-Manager/actions/workflows/ci.yml)
[![CodeQL](https://github.com/AlimIcten/Stardew-TUI-Mod-Manager/actions/workflows/codeql.yml/badge.svg)](https://github.com/AlimIcten/Stardew-TUI-Mod-Manager/actions/workflows/codeql.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Platform: Linux](https://img.shields.io/badge/Platform-Linux-FCC624.svg)](#kurulum-adımları)

Linux sistemler için Python 3.11+ ve **Textual** ile geliştirilmiş; Stardrop benzeri **Symlink tabanlı profil yalıtımı**, **SMAPI Resmi Web API** üzerinden tek istekte toplu güncelleme kontrolü, **Nexus Mods Koleksiyonu (GraphQL)** doğrudan içe aktarma ve **GitHub + Tarayıcı Userscript Köprüsü** ile tam otomatik mod paketi (`modpack.json`) kurulumu sunan modern terminal (TUI) mod yöneticisi.

> **EN:** A modern Linux terminal (TUI) mod manager for Stardew Valley built with Python 3.11+ and Textual — featuring symlink-based profile isolation, per-profile `config.json` separation, batch SMAPI Web API update checks, direct Nexus Collection (GraphQL) imports, and hybrid GitHub + browser Userscript downloads.

---

## Mimari ve Modüller

- `config.py`: Linux XDG Base Directory standartlarına uygun dizin yönetimi (`~/.local/share/stardew-tui/mods_pool`, `profiles`, `~/.cache/stardew-tui/downloads`, `~/.config/stardew-tui/settings.json`) ve otomatik Stardew Valley oyun dizini tespiti (Steam, Flatpak, GOG).
- `manifest_parser.py`: SMAPI `manifest.json` dosyalarındaki UTF-8 BOM karakterlerini, `//` ve `/* */` yorumlarını ve fazladan virgülleri (trailing commas) temizleyen hata toleranslı ayrıştırıcı. Arşiv içindeki çoklu alt modları (`[CP]`, `[FTM]` vb.) iç içe mükerrer kopyalama yapmadan tespit eder.
- `database.py`: Yüklü modları `(unique_id, version)` birleşik anahtarıyla ve profilleri SQLite üzerinde yöneten yerel veritabanı katmanı.
- `profile_manager.py`: Merkezi mod havuzundan (`mods_pool`) oyunun `Mods/` dizinine sembolik bağ (`os.symlink`) kuran, her profilin `config.json` ayarlarını birbirinden yalıtan, bağımlılık (`Dependencies` / `ContentPackFor`) doğrulaması yapan ve boşta kalan havuz modlarını temizleyen çekirdek motor.
- `smapi_client.py`: `https://smapi.io/api/v3.0/mods` uç noktasına API anahtarı gerektirmeden tek bir POST isteği atarak yüzlerce modun güncel sürümünü, gerçek `UniqueID` değerini, uyumluluk durumunu, GitHub deposunu ve Nexus ID'sini sorgular.
- `github_downloader.py`: Açık kaynaklı Stardew Valley modlarını GitHub Releases üzerinden bekleme süresi olmadan doğrudan indirir (Opsiyonel GitHub Token desteği ile yüksek hız ve rate-limit koruması).
- `updater.py`: Profildeki modları kontrol edip GitHub'da olanları anında güncelleyen, Nexus'ta olanları yerel köprü kuyruğuna hazırlayan orkestratör.
- `stardew_bridge.user.js`: Tarayıcınıza (Violentmonkey / Tampermonkey) kurulan Userscript. Açık bir Nexus sekmesi üzerinden `127.0.0.1:19230` ile haberleşerek Cloudflare engeline takılmadan doğrudan CDN indirme adreslerini çözer.
- `bridge.py`: `127.0.0.1:19230` portunu dinleyen yerel HTTP köprü sunucusu ve çoklu akışlı (streaming) Nexus arşiv indiricisi.
- `collection_import.py`: Nexus Mods Koleksiyon URL veya slug bilgisinden GraphQL API aracılığıyla tüm mod listesini çeken modül.
- `modpack.py`: Seçilen bir `.json` mod paketini veya doğrudan **Nexus Koleksiyonunu** sırasıyla `Yerel Havuz -> GitHub Releases (Paralel) -> Nexus Userscript Köprüsü` üzerinden otomatik indirip seçili profile kuran motor.
- `app.py`: Arama/filtreleme, dahili `config.json` düzenleyici modal penceresi, bağımlılık kontrolü ve tek tıkla koleksiyon kurulumu sunan Textual TUI arayüzü.
- `cli_test.py`: Komut satırı üzerinden hızlı kurulum, listeleme, bağımlılık doğrulama, koleksiyon çekme ve profil dağıtım aracı.

---

## Kurulum Adımları

### 1. Python Sanal Ortamı ve Bağımlılıklar

```bash
python -m venv .venv
source .venv/bin/activate
pip install textual httpx json5
```

### 2. Tarayıcı Userscript Kurulumu (Nexus Otomatik İndirme İçin)

1. Tarayıcınızda **Violentmonkey** veya **Tampermonkey** eklentisinin kurulu olduğundan emin olun.
2. Proje klasöründeki `stardew_bridge.user.js` dosyasının içeriğini eklentiye yeni betik olarak ekleyin ve kaydedin.
3. Tarayıcınızda `nexusmods.com` üzerinde hesabınıza giriş yapılmış tek bir sekme açık olduğunda sağ alt köşede **`Stardew-TUI Köprüsü: Bağlı`** rozetini göreceksiniz.

---

## Kullanım

### Textual TUI Arayüzünü Başlatma

```bash
./stardew-tui.sh        # veya: python app.py
```

`stardew-tui.sh` dosya yöneticisinden çift tıklanınca kendini bir terminal penceresinde (Konsole, GNOME Terminal, Alacritty vb.) açar ve ilk çalıştırmada `.venv` ortamını otomatik kurar. Masaüstü ve uygulama menüsü kısayolu oluşturmak için:

```bash
./install_shortcut.sh
```

> SMAPI/oyun konsol çıktısı TUI ekranını bozmaması için `~/.cache/stardew-tui/smapi_launch.log` dosyasına yazılır (Ayarlar sekmesinden açılabilir).

### Klavye Kısayolları (TUI)

- `Space`: Seçili modu aktif profilde **Etkin (AKTİF)** veya **Devre Dışı (PASİF)** yapar.
- `I`: Dosya seçiciyi (KDE `kdialog` / GTK `zenity` veya TUI içi dosya gezgini) açarak bir veya birden fazla mod arşivini (`.zip`/`.7z`/`.rar`) seçip kurar.
- `C`: Seçili modun profile özel `config.json` dosyasını TUI içindeki dahili JSON editöründe açar ve kaydeder.
- `Del` veya `X`: Seçili modu silme penceresini açar (**Sadece Profilden Kaldır** veya **Diskten Kalıcı Sil**).
- `V`: Aktif profildeki etkin modların zorunlu bağımlılıklarını (`Dependencies` ve `ContentPackFor`) kontrol eder.
- `/`: Mod arama ve filtreleme çubuğuna odaklanır.
- `O`: Seçili modun havuzdaki klasörünü dosya yöneticisinde açar.
- `M`: Oyunun `Mods/` klasörünü dosya yöneticisinde açar.
- `D`: Aktif profilin modlarını oyunun `Mods/` klasörüne Symlink olarak dağıtır (`deploy`).
- `U`: Aktif profildeki tüm modları SMAPI API ile kontrol eder; GitHub ve Nexus Köprüsü üzerinden otomatik günceller.
- `G`: Aktif profili dağıttıktan sonra doğrudan `StardewModdingAPI` (SMAPI) ile oyunu başlatır.
- `R`: Tabloyu ve profil listesini yeniler.
- `Q`: Köprü sunucusunu kapatır ve uygulamadan çıkar.

### Doğrudan Nexus Koleksiyonu veya Mod Paketi Kurulumu

1. TUI arayüzünde **`2. Koleksiyon & Mod Paketi`** sekmesine geçin.
2. **Nexus Koleksiyon URL'si veya Slug kodu** kutusuna koleksiyon adresini (örn: `https://www.nexusmods.com/games/stardewvalley/collections/tckf0m` veya `tckf0m`) yazın.
3. **`Koleksiyonu Çek ve Doğrudan Kur`** butonuna basın.
4. Uygulama koleksiyonu Nexus GraphQL API'den otomatik çeker, JSON olarak kaydeder ve tüm modları sırasıyla Yerel Havuz, GitHub Releases ve Nexus Userscript Köprüsü üzerinden indirip hedef profile kurar.

---

## Ortam Değişkenleri / Environment Variables

| Değişken | Varsayılan | Açıklama |
| --- | --- | --- |
| `XDG_DATA_HOME` | `~/.local/share` | Mod havuzu (`mods_pool`), profiller ve SQLite veritabanı (`mods.db`) kök dizini |
| `XDG_CONFIG_HOME` | `~/.config` | `settings.json` yapılandırma dosyasının tutulduğu dizin |
| `XDG_CACHE_HOME` | `~/.cache` | İndirilen arşivler ve `smapi_launch.log` önbellek dizini |

---

## Katkıda Bulunma, Güvenlik ve Lisans

- **Katkı:** [CONTRIBUTING.md](CONTRIBUTING.md) ve [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
- **Güvenlik Bildirimi:** [SECURITY.md](SECURITY.md)
- **Lisans:** [MIT License](LICENSE)
