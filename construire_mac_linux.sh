#!/usr/bin/env bash
# ------------------------------------------------------------------
#  Génère l'application autonome "Optimiseur PDF" (macOS : .app, Linux : binaire).
#  À lancer UNE SEULE FOIS sur une machine où Python 3.9+ est installé.
#  Le résultat fonctionne ensuite sans Python ni aucun autre logiciel.
# ------------------------------------------------------------------
set -euo pipefail
cd "$(dirname "$0")"

python3 -m venv .build-env
source .build-env/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt pyinstaller

pyinstaller --noconfirm --clean --onefile --windowed \
    --name "Optimiseur PDF" \
    --collect-all pikepdf \
    optimiseur_pdf.py

echo
echo "Terminé ! L'application se trouve dans le dossier : dist/"
