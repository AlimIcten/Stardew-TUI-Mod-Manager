import asyncio
import json
import os
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path
from rich.markup import escape
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    DirectoryTree,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from config import (
    APP_CACHE_DIR,
    DOWNLOADS_DIR,
    MODS_POOL_DIR,
    PROFILES_DIR,
    detect_game_path,
    load_settings,
    safe_child_path,
    sanitize_path_component,
    save_settings,
    validate_profile_name,
)
from database import ModDatabase
from profile_manager import ProfileManager
from updater import ModUpdater
from bridge import BridgeDownloadTask, LocalBridgeServer
from modpack import ModpackManager
from collection_import import fetch_collection_as_modpack_async


class ConfigEditorModal(ModalScreen[bool]):
    """Seçili modun profile özel config.json dosyasını doğrudan TUI içinde düzenleyen pencere."""

    BINDINGS = [
        Binding("escape", "cancel", "İptal"),
        Binding("ctrl+s", "save", "Kaydet"),
    ]

    CSS = """
    ConfigEditorModal {
        align: center middle;
    }
    #modal_dialog {
        width: 85%;
        height: 80%;
        background: #181825;
        border: thick #89b4fa;
        padding: 1 2;
    }
    #config_editor {
        height: 1fr;
        border: solid #45475a;
        margin: 1 0;
    }
    """

    def __init__(self, mod_name: str, config_path: Path) -> None:
        super().__init__()
        self.mod_name = mod_name
        self.config_path = config_path

    def compose(self) -> ComposeResult:
        initial_text = "{\n}\n"
        if self.config_path.exists():
            try:
                initial_text = self.config_path.read_text(encoding="utf-8")
            except Exception:
                pass

        with Vertical(id="modal_dialog"):
            yield Label(
                f"[bold #89b4fa]{escape(self.mod_name)}[/] — Profil Yapılandırması ({escape(self.config_path.name)})"
            )
            yield TextArea(initial_text, language="json", id="config_editor")
            with Horizontal(classes="toolbar"):
                yield Button("Kaydet [Ctrl+S]", id="btn_modal_save", variant="success")
                yield Button("İptal [Esc]", id="btn_modal_cancel", variant="error")

    def action_cancel(self) -> None:
        self.dismiss(False)

    def action_save(self) -> None:
        editor = self.query_one("#config_editor", TextArea)
        raw_text = editor.text
        try:
            json.loads(raw_text)
        except Exception as exc:
            self.notify(f"Geçersiz JSON formatı: {exc}", severity="error")
            return

        self.config_path.write_text(raw_text, encoding="utf-8")
        self.dismiss(True)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_modal_save":
            self.action_save()
        elif event.button.id == "btn_modal_cancel":
            self.action_cancel()


class DeleteModModal(ModalScreen[str]):
    """Seçili modu yalnızca profilden kaldırma veya diskten kalıcı silme onay penceresi."""

    BINDINGS = [
        Binding("escape", "cancel", "İptal"),
    ]

    CSS = """
    DeleteModModal {
        align: center middle;
    }
    #delete_dialog {
        width: 72;
        height: auto;
        background: #181825;
        border: thick #f38ba8;
        padding: 1 2;
    }
    #delete_title {
        color: #f38ba8;
        text-style: bold;
        margin-bottom: 1;
    }
    #delete_desc {
        color: #cdd6f4;
        margin-bottom: 1;
    }
    #delete_buttons {
        height: auto;
        margin-top: 1;
    }
    #delete_buttons Button {
        margin-right: 1;
    }
    """

    def __init__(
        self,
        mod_name: str,
        unique_id: str,
        version: str,
        active_profile: str,
        used_profiles: list[str],
    ) -> None:
        super().__init__()
        self.mod_name = mod_name
        self.unique_id = unique_id
        self.version = version
        self.active_profile = active_profile
        self.used_profiles = used_profiles

    def compose(self) -> ComposeResult:
        other_profiles = [p for p in self.used_profiles if p != self.active_profile]
        other_info = (
            f"\n[yellow]Not:[/] Bu mod şu profillerde de kullanılıyor: [bold]{escape(', '.join(other_profiles))}[/]"
            if other_profiles
            else "\n[dim]Bu mod başka hiçbir profilde kullanılmıyor.[/]"
        )

        with Vertical(id="delete_dialog"):
            yield Label(
                f"Modu Sil: {escape(self.mod_name)} (v{escape(self.version)})",
                id="delete_title",
            )
            yield Static(
                f"UniqueID: [cyan]{escape(self.unique_id)}[/]\n"
                f"Aktif Profil: [bold]{escape(self.active_profile)}[/]{other_info}\n\n"
                "Modu yalnızca bu profilden mi kaldırmak istiyorsunuz, yoksa diskten (havuzdan) kalıcı olarak mı silmek istiyorsunuz?",
                id="delete_desc",
            )
            with Horizontal(id="delete_buttons"):
                yield Button("Sadece Profilden Kaldır", id="btn_del_profile", variant="warning")
                yield Button("Kalıcı Sil (Diskten)", id="btn_del_permanent", variant="error")
                yield Button("İptal [Esc]", id="btn_del_cancel", variant="default")

    def action_cancel(self) -> None:
        self.dismiss("cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "btn_del_profile":
            self.dismiss("profile")
        elif event.button.id == "btn_del_permanent":
            self.dismiss("permanent")
        elif event.button.id == "btn_del_cancel":
            self.dismiss("cancel")


ARCHIVE_EXTENSIONS = {".zip", ".7z", ".rar", ".tar", ".gz", ".xz", ".bz2"}


def _get_default_downloads_dir() -> Path:
    """Sistemin varsayılan İndirilenler klasörünü bulur (xdg-user-dir DOWNLOAD)."""
    if shutil.which("xdg-user-dir"):
        try:
            res = subprocess.run(
                ["xdg-user-dir", "DOWNLOAD"],
                capture_output=True,
                text=True,
                timeout=2,
            )
            candidate = Path(res.stdout.strip())
            if res.returncode == 0 and candidate.is_dir():
                return candidate
        except Exception:
            pass
    for fallback in (Path.home() / "İndirilenler", Path.home() / "Downloads", Path.home()):
        if fallback.is_dir():
            return fallback
    return Path.home()


async def _pick_files_native_async(
    start_dir: Path,
    title: str,
    mode: str = "archive",
    multiple: bool = True,
) -> list[Path] | None:
    """
    Sistem dosya seçici penceresini (KDE kdialog veya GTK zenity) asenkron açar.
    Grafik ortam/araç yoksa None döndürür (TUI içi yedek dosya seçici devreye girer).
    Kullanıcı iptal ederse boş liste ([]) döndürür.
    """
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return None

    start_str = str(start_dir if start_dir.is_dir() else Path.home())

    if shutil.which("kdialog"):
        flt = (
            "Mod Arşivleri (*.zip *.7z *.rar *.tar.gz)"
            if mode == "archive"
            else "Mod Paketi JSON (*.json)"
        )
        cmd = ["kdialog", "--title", title, "--getopenfilename", start_str, flt]
        if multiple:
            cmd.extend(["--multiple", "--separate-output"])
    elif shutil.which("zenity"):
        flt = (
            "Mod Arşivleri | *.zip *.7z *.rar *.tar.gz"
            if mode == "archive"
            else "Mod Paketi JSON | *.json"
        )
        cmd = [
            "zenity",
            "--file-selection",
            f"--title={title}",
            f"--filename={start_str}/",
            f"--file-filter={flt}",
            "--file-filter=Tüm Dosyalar | *",
        ]
        if multiple:
            cmd.extend(["--multiple", "--separator=\n"])
    else:
        return None

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout_bytes, _ = await proc.communicate()
        if proc.returncode != 0:
            return []
        lines = [ln.strip() for ln in stdout_bytes.decode("utf-8", errors="replace").splitlines() if ln.strip()]
        return [Path(ln) for ln in lines]
    except Exception:
        return None


class FilteredDirectoryTree(DirectoryTree):
    """Yalnızca klasörleri ve izin verilen uzantıdaki dosyaları gösteren dizin ağacı."""

    def __init__(self, path: str | Path, allowed_extensions: set[str], id: str | None = None) -> None:
        super().__init__(path, id=id)
        self.allowed_extensions = allowed_extensions

    def filter_paths(self, paths: Iterable[Path]) -> Iterable[Path]:
        result: list[Path] = []
        for p in paths:
            if p.name.startswith("."):
                continue
            if p.is_dir() or p.suffix.lower() in self.allowed_extensions:
                result.append(p)
        return result


class ArchivePickerModal(ModalScreen[Path | None]):
    """Grafik dosya seçici olmadığında TUI içinden arşiv veya JSON dosyası seçme penceresi."""

    BINDINGS = [
        Binding("escape", "cancel", "İptal"),
    ]

    CSS = """
    ArchivePickerModal {
        align: center middle;
    }
    #picker_dialog {
        width: 85%;
        height: 82%;
        background: #181825;
        border: thick #89b4fa;
        padding: 1 2;
    }
    #picker_tree {
        height: 1fr;
        border: solid #45475a;
        background: #11111b;
        margin: 1 0;
    }
    #picker_selected {
        color: #a6e3a1;
        margin-bottom: 1;
    }
    """

    def __init__(self, start_dir: Path, title: str, allowed_extensions: set[str]) -> None:
        super().__init__()
        self.current_dir = start_dir if start_dir.is_dir() else Path.home()
        self.picker_title = title
        self.allowed_extensions = allowed_extensions
        self.selected_file: Path | None = None

    def compose(self) -> ComposeResult:
        with Vertical(id="picker_dialog"):
            yield Label(f"[bold #89b4fa]{escape(self.picker_title)}[/]")
            with Horizontal(classes="toolbar"):
                yield Button("İndirilenler", id="btn_pick_downloads", variant="default")
                yield Button("Ev Dizini", id="btn_pick_home", variant="default")
                yield Button("Önbellek (Downloads)", id="btn_pick_cache", variant="default")
                yield Button("Üst Klasör (..)", id="btn_pick_up", variant="default")
            yield FilteredDirectoryTree(
                self.current_dir,
                allowed_extensions=self.allowed_extensions,
                id="picker_tree",
            )
            yield Static("Bir dosya seçin (Enter veya tıklama)...", id="picker_selected")
            with Horizontal(classes="toolbar"):
                yield Button("Seçili Dosyayı Onayla", id="btn_pick_confirm", variant="success")
                yield Button("İptal [Esc]", id="btn_pick_cancel", variant="error")

    def _change_root(self, new_dir: Path) -> None:
        if new_dir.is_dir():
            self.current_dir = new_dir
            tree = self.query_one("#picker_tree", FilteredDirectoryTree)
            tree.path = new_dir
            tree.reload()

    def on_directory_tree_file_selected(self, event: DirectoryTree.FileSelected) -> None:
        self.selected_file = event.path
        self.query_one("#picker_selected", Static).update(
            f"[bold green]Seçilen:[/] {escape(str(event.path))}"
        )

    def action_cancel(self) -> None:
        self.dismiss(None)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id
        if bid == "btn_pick_downloads":
            self._change_root(_get_default_downloads_dir())
        elif bid == "btn_pick_home":
            self._change_root(Path.home())
        elif bid == "btn_pick_cache":
            self._change_root(DOWNLOADS_DIR)
        elif bid == "btn_pick_up":
            self._change_root(self.current_dir.parent)
        elif bid == "btn_pick_confirm":
            if self.selected_file and self.selected_file.is_file():
                self.dismiss(self.selected_file)
            else:
                self.notify("Lütfen ağaçtan bir dosya seçin.", severity="warning")
        elif bid == "btn_pick_cancel":
            self.dismiss(None)


class StardewTUIApp(App):
    """
    Stardew Valley Linux Mod Manager - Tam Kapsamlı Textual TUI Arayüzü.
    Profilleri, Symlink dağıtımını, bağımlılık doğrulamasını, SMAPI toplu güncelleme
    kontrolünü, GitHub + Userscript Köprüsü hibrit indirmelerini ve doğrudan
    Nexus Koleksiyon / Mod Paketi kurulumunu yönetir.
    """

    CSS = """
    Screen {
        background: #1e1e2e;
        color: #cdd6f4;
    }
    Header {
        background: #181825;
        color: #89b4fa;
    }
    Footer {
        background: #181825;
        color: #a6e3a1;
    }
    .panel {
        border: round #45475a;
        padding: 1 2;
        margin: 0 0 1 0;
        background: #181825;
        height: auto;
    }
    .toolbar {
        height: auto;
        margin: 0 0 1 0;
    }
    .toolbar Button {
        margin-right: 1;
    }
    .section-title {
        color: #89b4fa;
        text-style: bold;
        margin-bottom: 1;
    }
    #filter_bar {
        height: auto;
        margin: 0 0 1 0;
        align: left middle;
    }
    #input_search {
        width: 1fr;
        margin-right: 2;
        margin-bottom: 0;
    }
    #select_filter_state {
        width: 24;
        margin-right: 2;
    }
    #lbl_profile_stats {
        width: auto;
        color: #a6e3a1;
        padding: 1 1;
    }
    DataTable {
        height: 1fr;
        background: #11111b;
        color: #cdd6f4;
        border: solid #313244;
    }
    DataTable > .datatable--header {
        background: #313244;
        color: #89b4fa;
        text-style: bold;
    }
    #mod_detail_bar {
        height: auto;
        min-height: 2;
        background: #181825;
        color: #bac2de;
        border: solid #313244;
        padding: 0 1;
        margin-top: 1;
    }
    RichLog {
        height: 9;
        background: #11111b;
        color: #cdd6f4;
        border: solid #313244;
        padding: 0 1;
    }
    Input {
        background: #11111b;
        color: #cdd6f4;
        border: solid #45475a;
        margin-bottom: 1;
    }
    Select {
        width: 32;
        margin-right: 2;
    }
    """

    TITLE = "Stardew-TUI Mod Manager"
    SUB_TITLE = "Linux Symlink Profil, Nexus Koleksiyon & Otomatik Mod Paketi Motoru"

    BINDINGS = [
        Binding("space", "toggle_selected_mod", "Aktif/Pasif"),
        Binding("i", "pick_and_install_archive", "Arşiv Seç & Kur"),
        Binding("c", "edit_selected_mod_config", "Config Düzenle"),
        Binding("delete", "remove_selected_mod", "Modu Sil"),
        Binding("x", "remove_selected_mod", "Modu Sil", show=False),
        Binding("v", "validate_dependencies", "Bağımlılık Testi"),
        Binding("d", "deploy_active_profile", "Dağıt (Symlink)"),
        Binding("u", "check_and_update_all", "Güncelle"),
        Binding("slash", "focus_search", "Ara", show=True),
        Binding("r", "refresh_ui", "Yenile"),
        Binding("o", "open_selected_mod_folder", "Mod Klasörü"),
        Binding("m", "open_game_mods_folder", "Mods/ Klasörü"),
        Binding("g", "launch_smapi", "Oyunu Başlat"),
        Binding("q", "quit", "Çıkış"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.settings = load_settings()
        self.db = ModDatabase()
        self.game_path = (
            Path(self.settings["game_path"]) if self.settings.get("game_path") else None
        )
        self.profile_manager = ProfileManager(db=self.db, game_path=self.game_path)
        self.updater = ModUpdater(db=self.db, profile_manager=self.profile_manager)

        port = int(self.settings.get("bridge_port", 19230))
        self.bridge_server = LocalBridgeServer(port=port)
        self.bridge_server.start()

        self.modpack_manager = ModpackManager(
            db=self.db,
            profile_manager=self.profile_manager,
            bridge_server=self.bridge_server,
        )
        self._row_mod_map: dict[str, dict] = {}
        self._cached_mods: list[dict] = []
        self._cached_profile: str | None = None
        self._search_query: str = ""
        self._state_filter: str = "all"

    @property
    def active_profile(self) -> str:
        return str(self.settings.get("active_profile", "default"))

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(initial="tab_mods"):
            # SEKME 1: MOD HAVUZU VE PROFİL YÖNETİMİ
            with TabPane("1. Modlar & Profiller", id="tab_mods"):
                with Vertical(classes="panel"):
                    yield Label("Aktif Profil ve Hızlı İşlemler", classes="section-title")
                    with Horizontal(classes="toolbar"):
                        profiles = self.db.list_profiles()
                        options = [(p, p) for p in profiles]
                        yield Select(
                            options=options,
                            value=self.active_profile if self.active_profile in profiles else "default",
                            allow_blank=False,
                            id="select_profile",
                        )
                        yield Input(
                            placeholder="Yeni profil adı veya (boş bırakıp 'Arşivden Mod Kur'a basın -> dosya seçici açılır)...",
                            id="input_quick_action",
                        )
                    with Horizontal(classes="toolbar"):
                        yield Button("Yeni Profil", id="btn_new_profile", variant="default")
                        yield Button("Profili Sil", id="btn_delete_profile", variant="error")
                        yield Button("Arşivden Mod Kur [I]", id="btn_install_zip", variant="primary")
                        yield Button("Profili Dağıt [D]", id="btn_deploy", variant="success")
                        yield Button("Tümünü Güncelle [U]", id="btn_update_all", variant="warning")
                        yield Button("Bağımlılık Kontrolü [V]", id="btn_validate_deps", variant="default")
                        yield Button("SMAPI Başlat [G]", id="btn_launch", variant="default")
                    with Horizontal(classes="toolbar"):
                        yield Button("Seçili Modu Sil [Del]", id="btn_delete_mod", variant="error")
                        yield Button("Oyun Mods/ Klasörünü Aç [M]", id="btn_open_game_mods", variant="default")
                        yield Button("Seçili Modun Klasörünü Aç [O]", id="btn_open_mod_folder", variant="default")
                        yield Button("Mod Havuzunu Aç", id="btn_open_pool", variant="default")
                        yield Button("Profil Config Klasörünü Aç", id="btn_open_profile_dir", variant="default")

                    with Horizontal(id="filter_bar"):
                        yield Input(
                            placeholder="Mod adı, UniqueID, yazar veya kaynak ara... [/]",
                            id="input_search",
                        )
                        yield Select(
                            options=[
                                ("Tümü", "all"),
                                ("Yalnızca Aktif", "enabled"),
                                ("Yalnızca Pasif", "disabled"),
                            ],
                            value="all",
                            allow_blank=False,
                            id="select_filter_state",
                        )
                        yield Label("", id="lbl_profile_stats")

                yield DataTable(id="mods_table")
                yield Static(
                    "Tablodan bir mod seçin. Kısayollar: [bold cyan]Space[/] Aktif/Pasif | [bold cyan]C[/] Config Düzenle | [bold cyan]Del/X[/] Modu Sil",
                    id="mod_detail_bar",
                )

            # SEKME 2: NEXUS KOLEKSİYONU & MOD PAKETİ (MODPACK) OTOMATİK İNDİRİCİ
            with TabPane("2. Koleksiyon & Mod Paketi", id="tab_modpack"):
                with VerticalScroll():
                    with Vertical(classes="panel"):
                        yield Label(
                            "A) Nexus Mods Koleksiyonundan Doğrudan Kurulum (Tek Adım)",
                            classes="section-title",
                        )
                        yield Label("Nexus Collection URL veya Slug Kodu:")
                        yield Input(
                            value="https://www.nexusmods.com/games/stardewvalley/collections/tckf0m",
                            placeholder="https://www.nexusmods.com/games/stardewvalley/collections/tckf0m veya tckf0m",
                            id="input_collection_url",
                        )
                        yield Label("Hedef Profil Adı (Boş bırakılırsa collection_<slug> oluşturulur):")
                        yield Input(
                            value="",
                            placeholder="Örn: stardew_mega_pack",
                            id="input_collection_profile",
                        )
                        with Horizontal(classes="toolbar"):
                            yield Button(
                                "Koleksiyonu Çek ve Doğrudan Kur",
                                id="btn_fetch_and_install_collection",
                                variant="success",
                            )
                            yield Button(
                                "Sadece JSON Listesi Olarak İndir",
                                id="btn_fetch_collection_only",
                                variant="primary",
                            )
                            yield Button(
                                "Tarayıcıda Nexus Sekmesini Aç",
                                id="btn_open_nexus",
                                variant="default",
                            )

                    with Vertical(classes="panel"):
                        yield Label(
                            "B) Yerel Mod Paketi (.json) Kurulumu ve Profil Dışa Aktarma",
                            classes="section-title",
                        )
                        yield Label("Mod Paketi JSON Dosya Yolu:")
                        yield Input(
                            value="example_modpack.json",
                            placeholder="/yol/modpack.json",
                            id="input_modpack_path",
                        )
                        yield Label("Hedef Profil Adı (Boş bırakılırsa paketin kendi profili kullanılır):")
                        yield Input(
                            value="",
                            placeholder="Örn: expanded_pack",
                            id="input_modpack_profile",
                        )
                        with Horizontal(classes="toolbar"):
                            yield Button(
                                "JSON Dosyası Seç...",
                                id="btn_browse_modpack",
                                variant="default",
                            )
                            yield Button(
                                "JSON Mod Paketini Otomatik İndir ve Kur",
                                id="btn_install_modpack",
                                variant="success",
                            )
                            yield Button(
                                "Aktif Profili Modpack Olarak Dışa Aktar",
                                id="btn_export_modpack",
                                variant="primary",
                            )

            # SEKME 3: NEXUS KÖPRÜ KUYRUĞU, HAVUZ BAKIMI VE SİSTEM AYARLARI
            with TabPane("3. Köprü & Ayarlar", id="tab_settings"):
                with VerticalScroll():
                    with Vertical(classes="panel"):
                        yield Label("Stardew Valley, Sürüm ve API Ayarları", classes="section-title")
                        yield Label("Stardew Valley Oyun Ana Dizini:")
                        yield Input(
                            value=str(self.game_path) if self.game_path else "",
                            placeholder="~/.local/share/Steam/steamapps/common/Stardew Valley",
                            id="input_game_path",
                        )
                        with Horizontal(classes="toolbar"):
                            with Vertical():
                                yield Label("SMAPI Sürümü (API Sorgusu İçin):")
                                yield Input(
                                    value=str(self.settings.get("smapi_version", "4.1.0")),
                                    placeholder="4.1.0",
                                    id="input_smapi_version",
                                )
                            with Vertical():
                                yield Label("Oyun Sürümü (API Sorgusu İçin):")
                                yield Input(
                                    value=str(self.settings.get("game_version", "1.6.14")),
                                    placeholder="1.6.14",
                                    id="input_game_version",
                                )
                        yield Label(
                            "GitHub Personal Access Token (Opsiyonel - Saatlik 60 istek limitini 5000'e çıkarır):"
                        )
                        yield Input(
                            value=str(self.settings.get("github_token", "")),
                            placeholder="ghp_...",
                            password=True,
                            id="input_github_token",
                        )
                        yield Label(
                            f"Mod Havuzu: {escape(str(MODS_POOL_DIR))}  |  Profiller: {escape(str(PROFILES_DIR))}  |  Önbellek: {escape(str(DOWNLOADS_DIR))}"
                        )
                        yield Label(
                            f"Userscript Localhost Köprüsü: http://127.0.0.1:{self.bridge_server.port} (Aktif)"
                        )
                        yield Label("Köprü Oturum Tokeni (X-Bridge-Token — Userscript rozetine tıklayıp yapıştırın):")
                        yield Input(
                            value=self.bridge_server.token,
                            id="input_bridge_token",
                        )
                        with Horizontal(classes="toolbar"):
                            yield Button("Ayarları Kaydet", id="btn_save_settings", variant="warning")
                            yield Button("Oyun Dizinini Otomatik Bul", id="btn_autodetect_game", variant="default")
                            yield Button("Boştaki Havuz Modlarını Temizle", id="btn_cleanup_pool", variant="error")
                            yield Button("Nexus Sekmesini Aç", id="btn_open_nexus_settings", variant="primary")
                        with Horizontal(classes="toolbar"):
                            yield Button("SMAPI Başlatma Logunu Aç", id="btn_open_launch_log", variant="default")
                            yield Button("SMAPI Hata Logları Klasörü", id="btn_open_smapi_logs", variant="default")
                            yield Button("Oyun Dizinini Aç", id="btn_open_game_dir", variant="default")

        yield RichLog(id="status_log", highlight=True, markup=True)
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#mods_table", DataTable)
        table.cursor_type = "row"
        table.add_columns("Durum", "Mod Adı", "Sürüm", "Yazar", "UniqueID", "Güncelleme Kaynağı")
        self.log_message(
            f"[bold green]Stardew-TUI başlatıldı.[/] Localhost Köprüsü: [cyan]127.0.0.1:{self.bridge_server.port}[/]"
        )
        self.refresh_mods_table()

    def log_message(self, message: str) -> None:
        log_widget = self.query_one("#status_log", RichLog)
        log_widget.write(message)

    def refresh_profile_select(self) -> None:
        select = self.query_one("#select_profile", Select)
        profiles = self.db.list_profiles()
        select.set_options([(p, p) for p in profiles])
        if self.active_profile in profiles:
            select.value = self.active_profile

    def refresh_mods_table(self, preserve_uid: str | None = None, reload_db: bool = True) -> None:
        table = self.query_one("#mods_table", DataTable)
        table.clear()
        self._row_mod_map.clear()

        if reload_db or self._cached_profile != self.active_profile:
            self._cached_mods = self.db.get_profile_mods(self.active_profile)
            self._cached_profile = self.active_profile

        all_mods = self._cached_mods
        total_count = len(all_mods)
        active_count = sum(1 for m in all_mods if m.get("enabled"))
        inactive_count = total_count - active_count

        stats_lbl = self.query_one("#lbl_profile_stats", Label)
        stats_lbl.update(
            f"[bold]Toplam:[/] {total_count}  [green]Aktif:[/] {active_count}  [red]Pasif:[/] {inactive_count}"
        )

        query = self._search_query.lower().strip()
        target_row_index = 0
        added_idx = 0

        for m in all_mods:
            is_enabled = bool(m.get("enabled"))
            if self._state_filter == "enabled" and not is_enabled:
                continue
            if self._state_filter == "disabled" and is_enabled:
                continue

            uid = str(m["unique_id"])
            name = str(m.get("name") or "")
            author = str(m.get("author") or "Bilinmiyor")
            version = str(m.get("version") or "")
            sources = []
            if m.get("github_repo"):
                sources.append(f"GitHub:{m['github_repo']}")
            if m.get("nexus_id"):
                sources.append(f"Nexus:{m['nexus_id']}")
            source_str = " | ".join(sources) if sources else "-"

            if query:
                haystack = f"{name} {uid} {author} {source_str}".lower()
                if query not in haystack:
                    continue

            status_badge = "[bold green]✔ AKTİF[/]" if is_enabled else "[bold red]✖ PASİF[/]"
            row_key = table.add_row(
                status_badge,
                Text(name),
                Text(version),
                Text(author),
                Text(uid),
                Text(source_str),
                key=uid,
            )
            self._row_mod_map[str(row_key.value)] = m
            if preserve_uid and uid == preserve_uid:
                target_row_index = added_idx
            added_idx += 1

        if table.row_count > 0:
            table.move_cursor(row=target_row_index)
            self._update_selected_mod_detail()
        else:
            detail_bar = self.query_one("#mod_detail_bar", Static)
            detail_bar.update("[dim]Bu profilde veya filtrede görüntülenecek mod yok.[/]")

    def _get_selected_mod(self) -> dict | None:
        table = self.query_one("#mods_table", DataTable)
        if table.row_count == 0:
            return None
        try:
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
            return self._row_mod_map.get(str(row_key.value))
        except Exception:
            return None

    def _update_selected_mod_detail(self) -> None:
        mod = self._get_selected_mod()
        detail_bar = self.query_one("#mod_detail_bar", Static)
        if not mod:
            detail_bar.update("")
            return

        desc = str(mod.get("description") or "Açıklama belirtilmemiş.")
        cp_for = mod.get("content_pack_for")
        deps_raw = mod.get("dependencies_json")
        req_deps = []
        if cp_for:
            req_deps.append(f"Ana Paket: {cp_for}")
        if deps_raw:
            try:
                for d in json.loads(deps_raw):
                    if isinstance(d, dict) and d.get("IsRequired", True) and d.get("UniqueID"):
                        req_deps.append(str(d["UniqueID"]))
            except Exception:
                pass
        dep_str = f" | [yellow]Gereksinimler:[/] {escape(', '.join(req_deps))}" if req_deps else ""
        detail_bar.update(
            f"[bold #89b4fa]{escape(str(mod['name']))}[/] v{escape(str(mod['version']))}: {escape(desc)}{dep_str}\n"
            "[dim]Kısayollar: \\[Space] Aktif/Pasif Değiştir | \\[C] config.json Düzenle | \\[Del/X] Modu Sil | \\[O] Klasörü Aç | \\[V] Bağımlılık Testi[/]"
        )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "mods_table":
            self._update_selected_mod_detail()

    def on_input_changed(self, event: Input.Changed) -> None:
        if event.input.id == "input_search":
            self._search_query = event.value
            self.refresh_mods_table(reload_db=False)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id == "select_profile" and event.value:
            new_profile = str(event.value)
            if new_profile != self.active_profile:
                self.settings["active_profile"] = new_profile
                save_settings(self.settings)
                self.refresh_mods_table(reload_db=True)
                self.log_message(f"[cyan]Aktif profil değiştirildi:[/] [bold]{escape(new_profile)}[/]")
        elif event.select.id == "select_filter_state" and event.value:
            self._state_filter = str(event.value)
            self.refresh_mods_table(reload_db=False)

    def action_focus_search(self) -> None:
        self.query_one("#input_search", Input).focus()

    def action_refresh_ui(self) -> None:
        self.refresh_profile_select()
        self.refresh_mods_table()
        self.log_message("[dim]Tablo ve profil listesi yenilendi.[/]")

    def action_toggle_selected_mod(self) -> None:
        mod_data = self._get_selected_mod()
        if not mod_data:
            return

        uid = mod_data["unique_id"]
        new_state = not bool(mod_data["enabled"])
        self.db.set_profile_mod(
            self.active_profile,
            uid,
            mod_data["version"],
            enabled=new_state,
        )
        state_txt = "AKTİF" if new_state else "PASİF"
        self.log_message(
            f"[yellow]{escape(str(mod_data['name']))}[/] durumu [bold]{state_txt}[/] olarak güncellendi."
        )
        self.refresh_mods_table(preserve_uid=uid, reload_db=True)

    def action_remove_selected_mod(self) -> None:
        mod_data = self._get_selected_mod()
        if not mod_data:
            self.notify("Önce tablodan silmek istediğiniz modu seçin.", severity="warning")
            return

        uid = mod_data["unique_id"]
        name = mod_data["name"]
        version = mod_data["version"]
        pool_path = Path(mod_data["pool_path"])
        used_profiles = self.db.get_mod_profiles(uid, version)

        def _after_delete(choice: str | None) -> None:
            if choice == "profile":
                self.profile_manager.remove_mod_from_profile(self.active_profile, uid)
                self.log_message(
                    f"[bold yellow]'{escape(name)}' ({escape(uid)})[/] '{escape(self.active_profile)}' profilinden kaldırıldı (Havuzda korunuyor)."
                )
                self.notify(f"{name} profilden kaldırıldı.")
                self.refresh_mods_table(reload_db=True)
            elif choice == "permanent":
                self.profile_manager.delete_mod_completely(uid, version, pool_path)
                self.log_message(
                    f"[bold red]\\[Kalıcı Silindi][/] '{escape(name)}' v{escape(version)} ({escape(uid)}) tüm profillerden ve diskten silindi."
                )
                self.notify(f"{name} kalıcı olarak silindi.", severity="warning")
                self.refresh_mods_table(reload_db=True)

        self.push_screen(
            DeleteModModal(
                mod_name=name,
                unique_id=uid,
                version=version,
                active_profile=self.active_profile,
                used_profiles=used_profiles,
            ),
            _after_delete,
        )

    def action_edit_selected_mod_config(self) -> None:
        mod_data = self._get_selected_mod()
        if not mod_data:
            self.notify("Önce tablodan bir mod seçin.", severity="warning")
            return

        pool_path = Path(mod_data["pool_path"])
        cfg_path = self.profile_manager.get_or_prepare_mod_config(
            self.active_profile, mod_data["unique_id"], pool_path
        )

        def _after_edit(saved: bool | None) -> None:
            if saved:
                self.log_message(
                    f"[bold green]\\[Config Kaydedildi][/] {escape(str(mod_data['name']))} ({escape(self.active_profile)}): {escape(str(cfg_path))}"
                )
                self.notify(f"{mod_data['name']} config.json kaydedildi.")

        self.push_screen(ConfigEditorModal(mod_data["name"], cfg_path), _after_edit)

    def action_validate_dependencies(self) -> None:
        warnings = self.profile_manager.validate_profile_dependencies(self.active_profile)
        if not warnings:
            self.log_message(
                f"[bold green]\\[Bağımlılık Kontrolü: {escape(self.active_profile)}][/] Tüm etkin modların bağımlılıkları eksiksiz!"
            )
            self.notify("Tüm bağımlılıklar tamam!", severity="information")
        else:
            self.log_message(
                f"[bold yellow]\\[Bağımlılık Uyarısı: {escape(self.active_profile)}][/] {len(warnings)} eksik/pasif gereksinim tespit edildi:"
            )
            for w in warnings:
                self.log_message(f"  [yellow]⚠[/] {escape(w)}")
            self.notify(f"{len(warnings)} bağımlılık uyarısı bulundu (Log paneline bakın).", severity="warning")

    def action_deploy_active_profile(self) -> None:
        self.run_worker(self._deploy_active_profile_async(), exclusive=False)

    async def _deploy_active_profile_async(self) -> None:
        profile = self.active_profile
        try:
            warnings = self.profile_manager.validate_profile_dependencies(profile)
            for w in warnings:
                self.log_message(f"[yellow]\\[Bağımlılık Uyarısı][/] {escape(w)}")

            res = await asyncio.to_thread(self.profile_manager.deploy_profile, profile)
            msg = (
                f"[bold green]Profil Dağıtıldı ({escape(profile)}):[/] "
                f"{res['deployed']} Symlink bağlandı, {res['removed']} eski bağ temizlendi."
            )
            self.log_message(msg)
            self.notify(f"{profile} profili Mods/ klasörüne bağlandı.")
        except Exception as exc:
            self.log_message(f"[bold red]Dağıtım Hatası:[/] {escape(str(exc))}")
            self.notify(str(exc), severity="error")

    def action_check_and_update_all(self) -> None:
        self.run_worker(self._run_full_update_workflow(), exclusive=False)

    async def _run_full_update_workflow(self) -> None:
        profile = self.active_profile
        existing_mods = self.db.get_profile_mods(profile)
        enabled_snapshot = {
            str(m["unique_id"]).lower(): bool(m.get("enabled", 1))
            for m in existing_mods
        }

        self.log_message(
            f"[bold cyan]\\[{escape(profile)}] SMAPI Web API üzerinden toplu güncelleme kontrolü başlatıldı...[/]"
        )
        try:
            summary = await self.updater.auto_update_profile(profile, redeploy=False)
            self.log_message(
                f"Kontrol tamamlandı: [bold]{summary.checked_count}[/] mod tarandı, "
                f"[green]{summary.up_to_date_count}[/] mod güncel."
            )
            for gh_up in summary.updated_via_github:
                self.log_message(f"[bold green]\\[GitHub Güncellendi][/] {escape(gh_up)}")

            if summary.pending_nexus_queue:
                count = len(summary.pending_nexus_queue)
                self.log_message(
                    f"[bold yellow]\\[Nexus Köprüsü][/] {count} mod için tarayıcıdaki Userscript üzerinden CDN bağlantısı çözülüyor..."
                )
                batch_items = [
                    {
                        "unique_id": item.unique_id,
                        "name": item.name,
                        "nexus_id": item.nexus_id,
                        "file_id": None,
                    }
                    for item in summary.pending_nexus_queue
                ]

                def _on_bridge_progress(t: BridgeDownloadTask) -> None:
                    self.log_message(f"[cyan]\\[Köprü][/] {escape(t.name)} -> {escape(t.status)}")

                tasks = await self.bridge_server.resolve_and_download_batch(
                    batch_items, on_progress=_on_bridge_progress, open_browser=True
                )

                for task in tasks:
                    if task.status == "completed" and task.local_archive:
                        try:
                            installed = await asyncio.to_thread(
                                self.profile_manager.install_from_archive,
                                task.local_archive,
                                profile,
                            )
                            for m in installed:
                                was_enabled = enabled_snapshot.get(
                                    m.unique_id.lower(),
                                    enabled_snapshot.get(task.unique_id.lower(), True),
                                )
                                self.db.set_profile_mod(
                                    profile, m.unique_id, m.version, enabled=was_enabled
                                )
                                self.log_message(
                                    f"[bold green]\\[Nexus Güncellendi][/] {escape(m.name)} -> v{escape(m.version)}"
                                )
                        except Exception as install_exc:
                            self.log_message(
                                f"[bold red]\\[Nexus Kurulum Hatası][/] {escape(task.name)}: {escape(str(install_exc))}"
                            )
                    else:
                        self.log_message(
                            f"[bold red]\\[Nexus Hata][/] {escape(task.name)}: {escape(str(task.error or ''))}"
                        )

            for uid, err in summary.failed_mods.items():
                self.log_message(f"[bold red]\\[Hata][/] {escape(uid)}: {escape(str(err))}")

            if self.profile_manager.game_path:
                await asyncio.to_thread(self.profile_manager.deploy_profile, profile)

            self.refresh_mods_table(reload_db=True)
            self.notify("Güncelleme işlemi tamamlandı.")
        except Exception as exc:
            self.log_message(f"[bold red]Güncelleme hatası:[/] {escape(str(exc))}")

    def action_launch_smapi(self) -> None:
        if not self.game_path or not self.game_path.exists():
            self.notify("Önce Ayarlar sekmesinden Stardew Valley dizinini kaydedin!", severity="error")
            return

        try:
            self.profile_manager.deploy_profile(self.active_profile)
        except Exception as exc:
            self.log_message(f"[bold red]Dağıtım uyarısı:[/] {escape(str(exc))}")

        smapi_bin = self.game_path / "StardewModdingAPI"
        vanilla_bin = self.game_path / "StardewValley"
        target_bin = smapi_bin if smapi_bin.exists() else vanilla_bin

        if not target_bin.exists():
            self.log_message(f"[bold red]Çalıştırılabilir dosya bulunamadı:[/] {escape(str(target_bin))}")
            return

        # SMAPI/oyun çıktısı TUI ekranının üstüne yazılmasın diye: stdout/stderr bir log
        # dosyasına yönlendirilir, stdin kapatılır ve süreç TUI'nin terminal oturumundan
        # tamamen ayrılır (start_new_session). Böylece Ctrl+C / TUI kapanışı oyunu öldürmez.
        launch_log = APP_CACHE_DIR / "smapi_launch.log"
        launch_log.parent.mkdir(parents=True, exist_ok=True)
        try:
            with launch_log.open("w", encoding="utf-8") as log_fh:
                subprocess.Popen(
                    [str(target_bin)],
                    cwd=str(self.game_path),
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
        except Exception as exc:
            self.log_message(f"[bold red]Oyun başlatılamadı:[/] {escape(str(exc))}")
            self.notify(f"Oyun başlatılamadı: {exc}", severity="error")
            return

        self.log_message(
            f"[bold green]Oyun başlatıldı:[/] {escape(target_bin.name)} (Profil: {escape(self.active_profile)}) "
            f"[dim]| Konsol çıktısı: {escape(str(launch_log))}[/]"
        )
        self.notify("Oyun başlatıldı. SMAPI çıktısı log dosyasına yazılıyor.")

    # ------------------------------------------------------------------
    # Klasör / dosya açma yardımcıları
    # ------------------------------------------------------------------
    def _open_path(self, path: Path, create: bool = False) -> None:
        """Bir klasörü veya dosyayı varsayılan dosya yöneticisi/uygulama ile açar (TUI'yi kirletmeden)."""
        try:
            if create:
                path.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                self.notify(f"Yol bulunamadı: {path}", severity="warning")
                return
            subprocess.Popen(
                ["xdg-open", str(path)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            self.log_message(f"[cyan]Açıldı:[/] {escape(str(path))}")
        except FileNotFoundError:
            self.notify("xdg-open bulunamadı (xdg-utils paketini kurun).", severity="error")
        except Exception as exc:
            self.notify(f"Açılamadı: {exc}", severity="error")

    def action_open_game_mods_folder(self) -> None:
        if not self.game_path:
            self.notify("Önce Ayarlar sekmesinden oyun dizinini kaydedin!", severity="error")
            return
        self._open_path(self.game_path / "Mods", create=True)

    def action_open_selected_mod_folder(self) -> None:
        mod = self._get_selected_mod()
        if not mod:
            self.notify("Önce tablodan bir mod seçin.", severity="warning")
            return
        self._open_path(Path(mod["pool_path"]))

    def _install_archive_paths(self, paths: list[Path]) -> None:
        """Verilen bir veya birden fazla arşiv dosyasını arka planda aktif profile kurar."""
        self.run_worker(self._install_archive_paths_async(paths), exclusive=False)

    async def _install_archive_paths_async(self, paths: list[Path]) -> None:
        profile = self.active_profile
        total_installed = 0
        for raw_path in paths:
            zip_path = raw_path.expanduser().resolve()
            if not zip_path.is_file():
                self.log_message(f"[bold red]Dosya bulunamadı:[/] {escape(str(zip_path))}")
                continue
            try:
                manifests = await asyncio.to_thread(
                    self.profile_manager.install_from_archive,
                    zip_path,
                    profile,
                )
                for m in manifests:
                    total_installed += 1
                    self.log_message(
                        f"[bold green]\\[Arşiv Kuruldu][/] {escape(m.name)} v{escape(m.version)} -> {escape(profile)}"
                    )
            except Exception as exc:
                self.log_message(
                    f"[bold red]Arşiv Kurulum Hatası ({escape(zip_path.name)}):[/] {escape(str(exc))}"
                )
                self.notify(f"{zip_path.name}: {exc}", severity="error")

        if total_installed > 0:
            self.refresh_mods_table(reload_db=True)
            self.notify(f"{total_installed} mod '{profile}' profiline kuruldu.")

    def action_pick_and_install_archive(self) -> None:
        """Sistem dosya seçicisini (veya TUI dosya gezginini) açarak arşiv seçtirir ve kurar."""
        self.run_worker(self._open_archive_picker_flow(), exclusive=False)

    async def _open_archive_picker_flow(self) -> None:
        start_dir = _get_default_downloads_dir()
        picked = await _pick_files_native_async(
            start_dir=start_dir,
            title="Kurulacak Stardew Mod Arşivini Seçin",
            mode="archive",
            multiple=True,
        )
        if picked is None:
            # Grafik dosya seçici yoksa TUI içi dosya gezginini aç
            def _after_tui_pick(selected: Path | None) -> None:
                if selected:
                    self._install_archive_paths([selected])

            self.push_screen(
                ArchivePickerModal(
                    start_dir=start_dir,
                    title="Kurulacak Mod Arşivini Seçin (.zip / .7z / .rar)",
                    allowed_extensions=ARCHIVE_EXTENSIONS,
                ),
                _after_tui_pick,
            )
            return

        if picked:
            self._install_archive_paths(picked)

    async def _open_modpack_picker_flow(self) -> None:
        start_dir = Path.cwd()
        picked = await _pick_files_native_async(
            start_dir=start_dir,
            title="Mod Paketi (.json) Dosyası Seçin",
            mode="json",
            multiple=False,
        )
        if picked is None:
            def _after_tui_pick(selected: Path | None) -> None:
                if selected:
                    self.query_one("#input_modpack_path", Input).value = str(selected)

            self.push_screen(
                ArchivePickerModal(
                    start_dir=start_dir,
                    title="Mod Paketi Dosyası Seçin (.json)",
                    allowed_extensions={".json"},
                ),
                _after_tui_pick,
            )
            return

        if picked:
            self.query_one("#input_modpack_path", Input).value = str(picked[0])

    async def _run_collection_fetch(
        self, url_or_slug: str, custom_profile: str | None, auto_install: bool
    ) -> None:
        if not url_or_slug:
            self.notify("Lütfen bir Nexus Collection URL'si veya slug kodu girin!", severity="warning")
            return

        self.log_message(f"[bold cyan]Nexus Koleksiyonu çekiliyor:[/] {escape(url_or_slug)}")
        try:
            if custom_profile:
                custom_profile = validate_profile_name(custom_profile)
            pack_path = await fetch_collection_as_modpack_async(url_or_slug)
            self.query_one("#input_modpack_path", Input).value = str(pack_path)
            if custom_profile:
                self.query_one("#input_modpack_profile", Input).value = custom_profile

            self.log_message(
                f"[bold green]Koleksiyon JSON listesi oluşturuldu:[/] {escape(pack_path.name)}"
            )
            if auto_install:
                await self._run_modpack_install(pack_path, custom_profile)
            else:
                self.notify(f"Koleksiyon kaydedildi: {pack_path.name}")
        except Exception as exc:
            self.log_message(f"[bold red]Koleksiyon çekme hatası:[/] {escape(str(exc))}")
            self.notify(f"Koleksiyon hatası: {exc}", severity="error")

    async def _run_modpack_install(self, pack_path: Path, custom_profile: str | None) -> None:
        if not pack_path.exists():
            self.log_message(f"[bold red]Mod paketi dosyası bulunamadı:[/] {escape(str(pack_path))}")
            self.notify("Mod paketi dosyası bulunamadı!", severity="error")
            return

        self.log_message(f"[bold cyan]Mod paketi kurulumu başlatılıyor:[/] {escape(pack_path.name)}")
        try:
            if custom_profile:
                custom_profile = validate_profile_name(custom_profile)
            report = await self.modpack_manager.install_modpack(
                pack_path=pack_path,
                target_profile=custom_profile if custom_profile else None,
                deploy_after=True,
                on_status=lambda s: self.log_message(f"[cyan]{escape(str(s))}[/]"),
            )
            self.settings["active_profile"] = report.profile_name
            save_settings(self.settings)
            self.refresh_profile_select()
            self.refresh_mods_table(reload_db=True)

            self.log_message(
                f"[bold green]Mod Paketi Kuruldu ({escape(report.pack_name)} -> {escape(report.profile_name)}):[/] "
                f"Havuzdan: {len(report.reused_from_pool)}, "
                f"GitHub: {len(report.installed_from_github)}, "
                f"Nexus Köprüsü: {len(report.installed_from_nexus)}, "
                f"Hatalı: {len(report.failed_mods)}"
            )
            for uid, err in report.failed_mods.items():
                self.log_message(f"[bold red]  - {escape(uid)}:[/] {escape(str(err))}")

            self.notify(f"'{report.pack_name}' paketi '{report.profile_name}' profiline kuruldu!")
        except Exception as exc:
            self.log_message(f"[bold red]Mod paketi kurulum hatası:[/] {escape(str(exc))}")

    async def _run_cleanup_pool(self) -> None:
        try:
            removed, freed = await asyncio.to_thread(
                self.profile_manager.cleanup_unused_pool_mods
            )
            mb = freed / (1024 * 1024)
            self.log_message(
                f"[bold green]\\[Havuz Temizliği][/] Hiçbir profilde kullanılmayan {removed} mod silindi ({mb:.2f} MB alan açıldı)."
            )
            self.notify(f"{removed} boşta mod temizlendi ({mb:.1f} MB).")
        except Exception as exc:
            self.log_message(f"[bold red]Havuz temizleme hatası:[/] {escape(str(exc))}")
            self.notify(f"Havuz temizleme hatası: {exc}", severity="error")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id

        if bid == "btn_new_profile":
            inp = self.query_one("#input_quick_action", Input)
            raw_name = inp.value.strip()
            if not raw_name:
                self.notify("Yeni profil adını kutucuğa yazın.", severity="warning")
                return
            try:
                name = validate_profile_name(raw_name)
                self.db.create_profile(name)
            except ValueError as exc:
                self.log_message(f"[bold red]Geçersiz profil adı:[/] {escape(str(exc))}")
                self.notify(str(exc), severity="error")
                return
            self.settings["active_profile"] = name
            save_settings(self.settings)
            inp.value = ""
            self.refresh_profile_select()
            self.refresh_mods_table(reload_db=True)
            self.log_message(f"[bold green]Yeni profil oluşturuldu ve seçildi:[/] {escape(name)}")

        elif bid == "btn_delete_profile":
            prof = self.active_profile
            if prof == "default":
                self.notify("'default' profili silinemez!", severity="warning")
                return
            try:
                deleted = self.profile_manager.delete_profile_completely(prof)
            except ValueError as exc:
                self.log_message(f"[bold red]Profil silme hatası:[/] {escape(str(exc))}")
                self.notify(str(exc), severity="error")
                return
            if deleted:
                self.settings["active_profile"] = "default"
                save_settings(self.settings)
                self.refresh_profile_select()
                self.refresh_mods_table(reload_db=True)
                self.log_message(f"[bold yellow]'{escape(prof)}' profili silindi.[/] Aktif profil: default")
                self.notify(f"'{prof}' profili silindi.")

        elif bid == "btn_install_zip":
            inp = self.query_one("#input_quick_action", Input)
            raw_path = inp.value.strip()
            if not raw_path:
                # Kutu boşsa doğrudan dosya seçici penceresini aç
                self.action_pick_and_install_archive()
                return
            inp.value = ""
            self._install_archive_paths([Path(raw_path)])

        elif bid == "btn_deploy":
            self.action_deploy_active_profile()

        elif bid == "btn_update_all":
            self.action_check_and_update_all()

        elif bid == "btn_validate_deps":
            self.action_validate_dependencies()

        elif bid == "btn_launch":
            self.action_launch_smapi()

        elif bid == "btn_delete_mod":
            self.action_remove_selected_mod()

        elif bid == "btn_open_game_mods":
            self.action_open_game_mods_folder()

        elif bid == "btn_open_mod_folder":
            self.action_open_selected_mod_folder()

        elif bid == "btn_open_pool":
            self._open_path(MODS_POOL_DIR, create=True)

        elif bid == "btn_open_profile_dir":
            try:
                prof_dir = safe_child_path(PROFILES_DIR, validate_profile_name(self.active_profile))
            except ValueError as exc:
                self.log_message(f"[bold red]Profil dizini hatası:[/] {escape(str(exc))}")
                self.notify(str(exc), severity="error")
                return
            self._open_path(prof_dir, create=True)

        elif bid == "btn_open_launch_log":
            self._open_path(APP_CACHE_DIR / "smapi_launch.log")

        elif bid == "btn_open_smapi_logs":
            self._open_path(Path.home() / ".config" / "StardewValley" / "ErrorLogs")

        elif bid == "btn_open_game_dir":
            if self.game_path:
                self._open_path(self.game_path)
            else:
                self.notify("Oyun dizini tanımlı değil.", severity="warning")

        elif bid == "btn_fetch_and_install_collection":
            col_url = self.query_one("#input_collection_url", Input).value.strip()
            col_prof = self.query_one("#input_collection_profile", Input).value.strip()
            self.run_worker(
                self._run_collection_fetch(col_url, col_prof or None, auto_install=True),
                exclusive=False,
            )

        elif bid == "btn_fetch_collection_only":
            col_url = self.query_one("#input_collection_url", Input).value.strip()
            col_prof = self.query_one("#input_collection_profile", Input).value.strip()
            self.run_worker(
                self._run_collection_fetch(col_url, col_prof or None, auto_install=False),
                exclusive=False,
            )

        elif bid == "btn_browse_modpack":
            self.run_worker(self._open_modpack_picker_flow(), exclusive=False)

        elif bid == "btn_install_modpack":
            pack_str = self.query_one("#input_modpack_path", Input).value.strip()
            prof_str = self.query_one("#input_modpack_profile", Input).value.strip()
            pack_path = Path(pack_str).expanduser().resolve()
            self.run_worker(
                self._run_modpack_install(pack_path, prof_str or None),
                exclusive=False,
            )

        elif bid == "btn_export_modpack":
            try:
                safe_prof = validate_profile_name(self.active_profile)
                out_file = safe_child_path(
                    Path.cwd(),
                    f"{sanitize_path_component(safe_prof)}_modpack.json",
                )
                self.modpack_manager.export_profile_to_modpack(safe_prof, out_file)
                self.log_message(f"[bold green]Profil dışa aktarıldı:[/] {escape(str(out_file))}")
                self.notify(f"Kaydedildi: {out_file.name}")
            except ValueError as exc:
                self.log_message(f"[bold red]Dışa aktarma hatası:[/] {escape(str(exc))}")
                self.notify(str(exc), severity="error")

        elif bid in ("btn_open_nexus", "btn_open_nexus_settings"):
            self.bridge_server.open_nexus_tab_if_needed()
            self.log_message("[cyan]Varsayılan tarayıcıda Nexus Mods sekmesi açıldı.[/]")

        elif bid == "btn_autodetect_game":
            detected = detect_game_path()
            if detected:
                self.query_one("#input_game_path", Input).value = str(detected)
                self.log_message(f"[bold green]Oyun dizini otomatik tespit edildi:[/] {escape(str(detected))}")
                self.notify("Oyun dizini bulundu!")
            else:
                self.notify("Varsayılan dizinlerde Stardew Valley bulunamadı.", severity="warning")

        elif bid == "btn_cleanup_pool":
            self.run_worker(self._run_cleanup_pool(), exclusive=False)

        elif bid == "btn_save_settings":
            path_str = self.query_one("#input_game_path", Input).value.strip()
            smapi_ver = self.query_one("#input_smapi_version", Input).value.strip() or "4.1.0"
            game_ver = self.query_one("#input_game_version", Input).value.strip() or "1.6.14"
            gh_token = self.query_one("#input_github_token", Input).value.strip()

            if path_str:
                resolved = Path(path_str).expanduser().resolve()
                self.settings["game_path"] = str(resolved)
                self.game_path = resolved
                self.profile_manager.game_path = resolved
            self.settings["smapi_version"] = smapi_ver
            self.settings["game_version"] = game_ver
            self.settings["github_token"] = gh_token
            save_settings(self.settings)

            self.updater.smapi.api_version = smapi_ver
            self.updater.smapi.game_version = game_ver
            self.modpack_manager.smapi.api_version = smapi_ver
            self.modpack_manager.smapi.game_version = game_ver

            self.log_message(
                f"[bold green]Ayarlar kaydedildi.[/] Oyun yolu: {escape(str(self.game_path))} | SMAPI: {escape(smapi_ver)} | Oyun: {escape(game_ver)}"
            )
            self.notify("Ayarlar kaydedildi.")

    def action_quit(self) -> None:
        self.bridge_server.stop()
        self.exit()


def main() -> None:
    app = StardewTUIApp()
    app.run()


if __name__ == "__main__":
    main()
