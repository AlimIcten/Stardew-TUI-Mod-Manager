import argparse
from pathlib import Path
from config import load_settings, save_settings
from database import ModDatabase
from profile_manager import ProfileManager


def main() -> None:
    parser = argparse.ArgumentParser(description="Stardew-TUI Faz 1 Çekirdek Motor Test Aracı")
    subparsers = parser.add_subparsers(dest="command", required=True)

    # set-game-path
    p_path = subparsers.add_parser("set-game-path", help="Stardew Valley kurulum dizinini ayarlar")
    p_path.add_argument("path", type=Path, help="Oyun ana dizini")

    # install
    p_install = subparsers.add_parser("install", help="ZIP arşivinden mod kurar")
    p_install.add_argument("zip_path", type=Path, help="Mod ZIP dosyasının yolu")
    p_install.add_argument("--profile", default="default", help="Hedef profil adı")

    # list
    p_list = subparsers.add_parser("list", help="Profildeki modları listeler")
    p_list.add_argument("--profile", default="default", help="Profil adı")

    # deploy
    p_deploy = subparsers.add_parser("deploy", help="Profildeki modları oyun klasörüne Symlink ile bağlar")
    p_deploy.add_argument("--profile", default="default", help="Dağıtılacak profil adı")

    # validate
    p_val = subparsers.add_parser("validate", help="Profildeki modların bağımlılıklarını kontrol eder")
    p_val.add_argument("--profile", default="default", help="Kontrol edilecek profil adı")

    # collection
    p_col = subparsers.add_parser("collection", help="Nexus Collection URL/slug bilgisinden modpack.json üretir")
    p_col.add_argument("url_or_slug", help="Nexus Collection URL veya slug")

    args = parser.parse_args()
    settings = load_settings()
    db = ModDatabase()
    game_path = Path(settings["game_path"]) if settings.get("game_path") else None
    manager = ProfileManager(db=db, game_path=game_path)

    if args.command == "set-game-path":
        resolved = args.path.expanduser().resolve()
        settings["game_path"] = str(resolved)
        save_settings(settings)
        print(f"[OK] Oyun dizini kaydedildi: {resolved}")

    elif args.command == "install":
        db.create_profile(args.profile)
        manifests = manager.install_from_archive(args.zip_path.expanduser().resolve(), profile_name=args.profile)
        for m in manifests:
            print(f"[KURULDU] {m.name} ({m.unique_id}) v{m.version} -> Profil: {args.profile}")

    elif args.command == "list":
        mods = db.get_profile_mods(args.profile)
        if not mods:
            print(f"'{args.profile}' profilinde henüz mod yok.")
            return
        print(f"=== Profil: {args.profile} ({len(mods)} mod) ===")
        for m in mods:
            status = "AKTİF" if m["enabled"] else "PASİF"
            nexus = f"Nexus:{m['nexus_id']}" if m["nexus_id"] else "-"
            gh = f"GitHub:{m['github_repo']}" if m["github_repo"] else "-"
            print(f"[{status}] {m['name']} v{m['version']} ({m['unique_id']}) | {nexus} | {gh}")

    elif args.command == "deploy":
        result = manager.deploy_profile(args.profile)
        settings["active_profile"] = args.profile
        save_settings(settings)
        print(
            f"[DAĞITILDI] Profil: {args.profile} | "
            f"Temizlenen eski link: {result['removed']} | "
            f"Oluşturulan yeni Symlink: {result['deployed']}"
        )

    elif args.command == "validate":
        warnings = manager.validate_profile_dependencies(args.profile)
        if not warnings:
            print(f"[OK] '{args.profile}' profilindeki tüm etkin modların bağımlılıkları eksiksiz.")
        else:
            print(f"[UYARI] '{args.profile}' profilinde {len(warnings)} eksik/pasif bağımlılık bulundu:")
            for w in warnings:
                print(f"  - {w}")

    elif args.command == "collection":
        from collection_import import fetch_collection_as_modpack

        fetch_collection_as_modpack(args.url_or_slug)


if __name__ == "__main__":
    main()
