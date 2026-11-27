#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Optimiseur PDF — application autonome pour réduire la taille des PDF
tout en gardant une bonne qualité.

Aucun logiciel extérieur requis : tout est fait en Python avec pikepdf et
Pillow, qui sont intégrés dans l'exécutable généré par PyInstaller
(voir construire_windows.bat / construire_mac_linux.sh).

Lancement direct :  python optimiseur_pdf.py
"""

import io
import math
import os
import shutil
import threading
import zlib
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import pikepdf
from pikepdf import Name
from PIL import Image

Image.MAX_IMAGE_PIXELS = None  # certains scans sont très grands


# --------------------------------------------------------------------------- #
#  Modes d'optimisation
# --------------------------------------------------------------------------- #
MODES = {
    "Sans perte (structure seulement)": {
        "desc": "Aucune image modifiée : nettoie et recompresse la structure du PDF. "
                "Gain modeste, qualité strictement identique. "
                "(L'option niveaux de gris est sans effet dans ce mode.)",
        "dpi": None, "quality": None,
    },
    "Haute qualité (impression)": {
        "desc": "Images limitées à 300 ppp, JPEG qualité 90. Idéal pour imprimer.",
        "dpi": 300, "quality": 90,
    },
    "Équilibré (recommandé)": {
        "desc": "Images limitées à 200 ppp, JPEG qualité 85. Très bon compromis "
                "qualité / taille pour l'écran et l'impression bureautique.",
        "dpi": 200, "quality": 85,
    },
    "Écran / e-mail": {
        "desc": "Images limitées à 150 ppp, JPEG qualité 75. Parfait pour la lecture "
                "à l'écran et l'envoi par e-mail.",
        "dpi": 150, "quality": 75,
    },
    "Compression maximale": {
        "desc": "Images limitées à 96 ppp, JPEG qualité 60. Fichier le plus léger "
                "possible, qualité visiblement réduite.",
        "dpi": 96, "quality": 60,
    },
}
DEFAULT_MODE = "Équilibré (recommandé)"

MIN_PIXELS = 64          # on ne touche pas aux toutes petites images
DOWNSAMPLE_MARGIN = 1.2  # on ne réduit que si l'image dépasse la cible de 20 %


# --------------------------------------------------------------------------- #
#  Analyse : taille d'affichage réelle de chaque image (pour calculer les ppp)
# --------------------------------------------------------------------------- #
def _mul(m, n):
    a, b, c, d, e, f = m
    A, B, C, D, E, F = n
    return (a * A + b * C, a * B + b * D, c * A + d * C, c * B + d * D,
            e * A + f * C + E, e * B + f * D + F)


def _scan(container, ctm, sizes, depth=0):
    """Parcourt un flux de contenu et note la plus grande taille affichée
    (en points) de chaque image, indexée par (objnum, gen)."""
    if depth > 8:
        return
    res = container.get("/Resources") or {}
    xobjs = res.get("/XObject") or {}
    stack, cur = [], ctm
    try:
        ops = pikepdf.parse_content_stream(container)
    except Exception:
        return
    for operands, op in ops:
        op = str(op)
        if op == "q":
            stack.append(cur)
        elif op == "Q":
            cur = stack.pop() if stack else ctm
        elif op == "cm" and len(operands) == 6:
            cur = _mul(tuple(float(x) for x in operands), cur)
        elif op == "Do" and operands:
            xo = xobjs.get(operands[0])
            if xo is None:
                continue
            sub = xo.get("/Subtype")
            if sub == Name.Image:
                w = math.hypot(cur[0], cur[1])
                h = math.hypot(cur[2], cur[3])
                key = xo.objgen
                ow, oh = sizes.get(key, (0, 0))
                sizes[key] = (max(ow, w), max(oh, h))
            elif sub == Name.Form:
                m = tuple(float(x) for x in xo.get("/Matrix", [1, 0, 0, 1, 0, 0]))
                _scan(xo, _mul(m, cur), sizes, depth + 1)


def display_sizes(pdf):
    sizes = {}
    for page in pdf.pages:
        _scan(page.obj, (1, 0, 0, 1, 0, 0), sizes)
    return sizes


# --------------------------------------------------------------------------- #
#  Recompression d'une image
# --------------------------------------------------------------------------- #
def recompress_image(obj, shown, dpi, quality, grayscale):
    """Réduit / recompresse une image si cela fait gagner de la place.
    Retourne le nombre d'octets gagnés (0 si inchangée)."""
    if obj.get("/ImageMask", False) or int(obj.get("/BitsPerComponent", 8)) < 8:
        return 0  # masques et images 1 bit (scans N&B) : déjà optimaux
    filt = obj.get("/Filter")
    filters = list(filt) if isinstance(filt, pikepdf.Array) else ([filt] if filt else [])
    if any(f in (Name.JBIG2Decode, Name.CCITTFaxDecode, Name.JPXDecode) for f in filters):
        return 0
    w, h = int(obj.Width), int(obj.Height)
    if w < MIN_PIXELS or h < MIN_PIXELS:
        return 0

    is_dct = Name.DCTDecode in filters
    has_decode = "/Decode" in obj
    smask = obj.get("/SMask")
    try:
        # On décode l'image seule : son masque de transparence est traité à part.
        if smask is not None:
            del obj["/SMask"]
        try:
            pil = pikepdf.PdfImage(obj).as_pil_image()
        finally:
            if smask is not None:
                obj.SMask = smask
    except Exception:
        return 0  # espace colorimétrique exotique : on laisse tel quel

    if pil.mode in ("P", "LA", "RGBA", "I;16", "I", "1"):
        pil = pil.convert("RGBA" if pil.mode in ("LA", "RGBA") else "RGB")
        if pil.mode == "RGBA":
            return 0  # transparence intégrée : on évite le risque
    if pil.mode not in ("RGB", "L", "CMYK"):
        return 0
    # Un tableau /Decode non standard pourrait inverser les couleurs : on n'y touche pas,
    # sauf le cas classique des JPEG CMJN « Adobe » que Pillow sait relire correctement.
    if has_decode and not (is_dct and pil.mode == "CMYK"):
        return 0
    if grayscale and pil.mode != "L":
        pil = pil.convert("L")

    # Réduction de résolution d'après la taille réellement affichée.
    if shown and shown[0] > 0 and shown[1] > 0:
        tw = shown[0] / 72 * dpi
        th = shown[1] / 72 * dpi
        scale = min(tw / w, th / h)
        if scale * DOWNSAMPLE_MARGIN < 1:
            nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
            pil = pil.resize((nw, nh), Image.LANCZOS)

    buf = io.BytesIO()
    pil.save(buf, "JPEG", quality=quality, optimize=True, progressive=False,
             subsampling=0 if quality >= 85 else 2)
    data = buf.getvalue()

    old = len(obj.read_raw_bytes())
    if len(data) >= old * 0.95 and pil.size == (w, h) and not grayscale:
        return 0  # gain négligeable : on garde l'original

    obj.write(data, filter=Name.DCTDecode)
    obj.Width, obj.Height = pil.size
    obj.BitsPerComponent = 8
    for k in ("/DecodeParms", "/Decode"):
        if k in obj:
            del obj[k]
    if pil.mode == "CMYK":
        # Les couleurs CMJN sont conservées telles quelles (pas de conversion RVB).
        # Pillow écrit le CMJN en convention Adobe (valeurs inversées).
        obj.ColorSpace = Name.DeviceCMYK
        obj.Decode = pikepdf.Array([1, 0, 1, 0, 1, 0, 1, 0])
    elif pil.mode == "L":
        obj.ColorSpace = Name.DeviceGray
    elif not (obj.get("/ColorSpace") == Name.DeviceRGB):
        obj.ColorSpace = Name.DeviceRGB
    if smask is not None:
        resize_mask(smask, pil.size)
    return max(0, old - len(data))


def resize_mask(mask, size):
    """Met le masque de transparence à la taille de l'image, sans perte (Flate)."""
    try:
        if int(mask.Width) <= size[0] and int(mask.Height) <= size[1]:
            return
        m = pikepdf.PdfImage(mask).as_pil_image()
        if m.mode != "L" or "/Decode" in mask or "/Matte" in mask:
            return
        m = m.resize(size, Image.LANCZOS)
        mask.write(zlib.compress(m.tobytes(), 9), filter=Name.FlateDecode)
        mask.Width, mask.Height = size
        mask.BitsPerComponent = 8
        if "/DecodeParms" in mask:
            del mask["/DecodeParms"]
    except Exception:
        pass


# --------------------------------------------------------------------------- #
#  Optimisation d'un fichier
# --------------------------------------------------------------------------- #
def optimize_file(src, dst, mode, grayscale=False, progress=None):
    """Optimise un fichier. Retourne (taille_avant, taille_après, original_conservé)."""
    cfg = MODES[mode]
    before = os.path.getsize(src)
    tmp = dst + ".tmp.pdf"

    with pikepdf.open(src) as pdf:
        if cfg["dpi"]:
            sizes = display_sizes(pdf)
            images = {}
            for page in pdf.pages:
                for _, xo in (page.obj.get("/Resources", {}).get("/XObject", {}) or {}).items():
                    if xo.get("/Subtype") == Name.Image:
                        images[xo.objgen] = xo
            # images placées dans des formulaires ou non trouvées
            for obj in pdf.objects:
                if isinstance(obj, pikepdf.Stream) and obj.get("/Subtype") == Name.Image \
                        and obj.objgen not in images and obj.objgen != (0, 0):
                    images[obj.objgen] = obj
            # Les masques de transparence sont traités avec leur image, jamais seuls.
            masks = {o.SMask.objgen for o in images.values() if "/SMask" in o}
            masks |= {o.Mask.objgen for o in images.values()
                      if isinstance(o.get("/Mask"), pikepdf.Stream)}
            images = {k: v for k, v in images.items() if k not in masks}
            for i, (key, obj) in enumerate(images.items(), 1):
                # Image jamais repérée à l'écran : on suppose au plus une page A4.
                shown = sizes.get(key, (595, 842))
                try:
                    recompress_image(obj, shown, cfg["dpi"], cfg["quality"], grayscale)
                except Exception:
                    pass
                if progress:
                    progress(i / max(1, len(images)))
            # Les vignettes de page ne servent plus à rien aujourd'hui.
            for page in pdf.pages:
                if "/Thumb" in page.obj:
                    del page.obj["/Thumb"]

        pdf.remove_unreferenced_resources()
        pdf.save(tmp,
                 compress_streams=True,
                 recompress_flate=True,
                 object_stream_mode=pikepdf.ObjectStreamMode.generate)

    after = os.path.getsize(tmp)
    if after >= before:
        os.remove(tmp)
        shutil.copyfile(src, dst)
        return before, before, True
    os.replace(tmp, dst)
    return before, after, False


def human_size(n):
    for unit in ("o", "Ko", "Mo", "Go"):
        if n < 1024 or unit == "Go":
            return f"{n:.0f} {unit}" if unit == "o" else f"{n:.1f} {unit}"
        n /= 1024


# --------------------------------------------------------------------------- #
#  Interface graphique
# --------------------------------------------------------------------------- #
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Optimiseur PDF")
        self.geometry("640x540")
        self.minsize(560, 470)
        self.files = []
        self.mode = tk.StringVar(value=DEFAULT_MODE)
        self.gray = tk.BooleanVar(value=False)
        self.outdir = tk.StringVar(value="")
        self._build_menu()
        self._build_ui()
        self._update_desc()

    def _build_menu(self):
        bar = tk.Menu(self)
        fm = tk.Menu(bar, tearoff=0)
        fm.add_command(label="Ajouter des PDF…", command=self.add_files, accelerator="Ctrl+O")
        fm.add_command(label="Vider la liste", command=self.clear_files)
        fm.add_separator()
        fm.add_command(label="Quitter", command=self.destroy)
        bar.add_cascade(label="Fichier", menu=fm)

        mm = tk.Menu(bar, tearoff=0)
        for name in MODES:
            mm.add_radiobutton(label=name, variable=self.mode, value=name,
                               command=self._update_desc)
        mm.add_separator()
        mm.add_checkbutton(label="Images en niveaux de gris", variable=self.gray)
        bar.add_cascade(label="Mode", menu=mm)

        hm = tk.Menu(bar, tearoff=0)
        hm.add_command(label="À propos", command=self.show_help)
        bar.add_cascade(label="Aide", menu=hm)
        self.config(menu=bar)
        self.bind("<Control-o>", lambda e: self.add_files())

    def _build_ui(self):
        pad = {"padx": 12, "pady": 6}
        root = ttk.Frame(self)
        root.pack(fill="both", expand=True)

        box = ttk.LabelFrame(root, text="Fichiers PDF")
        box.pack(fill="both", expand=True, **pad)
        self.listbox = tk.Listbox(box, height=8, selectmode="extended")
        self.listbox.pack(side="left", fill="both", expand=True, padx=(8, 0), pady=8)
        sb = ttk.Scrollbar(box, command=self.listbox.yview)
        sb.pack(side="left", fill="y", pady=8)
        self.listbox.config(yscrollcommand=sb.set)
        btns = ttk.Frame(box)
        btns.pack(side="left", fill="y", padx=8, pady=8)
        ttk.Button(btns, text="Ajouter…", command=self.add_files).pack(fill="x")
        ttk.Button(btns, text="Retirer", command=self.remove_selected).pack(fill="x", pady=4)
        ttk.Button(btns, text="Vider", command=self.clear_files).pack(fill="x")

        mbox = ttk.LabelFrame(root, text="Mode d'optimisation")
        mbox.pack(fill="x", **pad)
        combo = ttk.Combobox(mbox, textvariable=self.mode, values=list(MODES),
                             state="readonly", width=38)
        combo.pack(anchor="w", padx=8, pady=(8, 2))
        combo.bind("<<ComboboxSelected>>", lambda e: self._update_desc())
        self.desc = ttk.Label(mbox, wraplength=580, foreground="#555")
        self.desc.pack(anchor="w", padx=8, pady=2)
        ttk.Checkbutton(mbox, text="Images en niveaux de gris",
                        variable=self.gray).pack(anchor="w", padx=8, pady=(2, 8))

        obox = ttk.LabelFrame(root, text="Dossier de sortie")
        obox.pack(fill="x", **pad)
        ttk.Entry(obox, textvariable=self.outdir).pack(side="left", fill="x", expand=True,
                                                       padx=8, pady=8)
        ttk.Button(obox, text="Choisir…", command=self.choose_outdir).pack(side="left", padx=8)
        ttk.Label(root, text="Vide = même dossier que l'original (suffixe « _optimise »).",
                  foreground="#777").pack(anchor="w", padx=14)

        act = ttk.Frame(root)
        act.pack(fill="x", **pad)
        self.go = ttk.Button(act, text="Optimiser", command=self.start)
        self.go.pack(side="right")
        self.progress = ttk.Progressbar(act, mode="determinate", maximum=1000)
        self.progress.pack(side="left", fill="x", expand=True, padx=(0, 10))

        self.status = ttk.Label(root, text="Prêt.", foreground="#555")
        self.status.pack(anchor="w", padx=14, pady=(0, 10))

    def _update_desc(self):
        self.desc.config(text=MODES[self.mode.get()]["desc"])

    def add_files(self):
        paths = filedialog.askopenfilenames(title="Choisir des PDF",
                                            filetypes=[("PDF", "*.pdf"), ("Tous", "*.*")])
        for p in paths:
            if p not in self.files:
                self.files.append(p)
                self.listbox.insert("end", os.path.basename(p))

    def remove_selected(self):
        for i in reversed(self.listbox.curselection()):
            self.listbox.delete(i)
            del self.files[i]

    def clear_files(self):
        self.files.clear()
        self.listbox.delete(0, "end")

    def choose_outdir(self):
        d = filedialog.askdirectory(title="Dossier de sortie")
        if d:
            self.outdir.set(d)

    def show_help(self):
        messagebox.showinfo("À propos", (
            "Optimiseur PDF — fonctionne sans aucun logiciel extérieur.\n\n"
            "• Les images sont réduites à la résolution du mode choisi, d'après "
            "leur taille réelle sur la page, puis recompressées en JPEG.\n"
            "• Le texte et les dessins vectoriels ne sont jamais dégradés.\n"
            "• Si le résultat est plus lourd que l'original, l'original est copié."))

    def _output_path(self, src):
        base, _ = os.path.splitext(os.path.basename(src))
        folder = self.outdir.get().strip() or os.path.dirname(src)
        return os.path.join(folder, f"{base}_optimise.pdf")

    def start(self):
        if not self.files:
            messagebox.showwarning("Optimiseur PDF", "Ajoutez au moins un fichier PDF.")
            return
        self.go.config(state="disabled")
        self.progress.config(value=0)
        threading.Thread(target=self._run,
                         args=(list(self.files), self.mode.get(), self.gray.get()),
                         daemon=True).start()

    def _run(self, files, mode, gray):
        total_before = total_after = 0
        errors, lines = [], []
        n = len(files)
        for i, src in enumerate(files):
            name = os.path.basename(src)
            self.after(0, self.status.config, {"text": f"Traitement {i + 1}/{n} : {name}"})

            def prog(frac, i=i):
                self.after(0, self.progress.config, {"value": 1000 * (i + frac) / n})
            try:
                b, a, kept = optimize_file(src, self._output_path(src), mode, gray, prog)
                total_before += b
                total_after += a
                gain = 100 * (1 - a / b) if b else 0
                lines.append(f"{name} : {human_size(b)} → {human_size(a)} (−{gain:.0f} %)"
                             + ("  [original conservé]" if kept else ""))
            except Exception as e:
                errors.append(f"{name} : {e}")
            self.after(0, self.progress.config, {"value": 1000 * (i + 1) / n})
        self.after(0, self._done, total_before, total_after, lines, errors)

    def _done(self, before, after, lines, errors):
        self.go.config(state="normal")
        if before:
            gain = 100 * (1 - after / before)
            self.status.config(text=f"Terminé : {human_size(before)} → {human_size(after)} "
                                    f"(−{gain:.0f} %)")
        else:
            self.status.config(text="Terminé.")
        msg = "\n".join(lines)
        if errors:
            msg += "\n\nErreurs :\n" + "\n".join(errors)
        (messagebox.showwarning if errors else messagebox.showinfo)("Résultat",
                                                                    msg or "Rien à faire.")


if __name__ == "__main__":
    App().mainloop()
