# Contributing to Stardew-TUI Mod Manager

Contributions are welcome! / Katkılarınız memnuniyetle karşılanır!

## Development Setup

```bash
git clone https://github.com/AlimIcten/Stardew-TUI-Mod-Manager.git
cd Stardew-TUI-Mod-Manager
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

## Running Checks Locally

```bash
python -m compileall -q .
bash -n stardew-tui.sh install_shortcut.sh
python -m unittest discover -s tests -v
```

## Pull Request Guidelines

1. Branch off `main` using a descriptive name (e.g., `feat/...`, `fix/...`, `docs/...`).
2. Keep changes focused and small.
3. Verify local checks pass before opening a Pull Request.
4. Never commit personal paths, API tokens, or local database/cache files.
