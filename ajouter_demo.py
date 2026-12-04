"""Ajoute des produits de démonstration (seulement si la boutique est vide)."""
import os
import sqlite3

conn = sqlite3.connect("boutique.db")
if conn.execute("SELECT COUNT(*) FROM produits").fetchone()[0]:
    print("La boutique contient déjà des produits : rien ajouté.")
    raise SystemExit

os.makedirs("fichiers_digitaux", exist_ok=True)
vetements = [
    ("T-shirt coton unisexe", "Coton épais, coupe droite, très doux.", 6500),
    ("Robe en pagne wax", "Robe évasée en tissu wax, couture soignée.", 18000),
    ("Jean slim homme", "Jean stretch confortable, coupe ajustée.", 15000),
]
for nom, desc, prix in vetements:
    pid = conn.execute("INSERT INTO produits(nom,description,type,prix) VALUES (?,?,?,?)",
                       (nom, desc, "vetement", prix)).lastrowid
    for taille in ("S", "M", "L"):
        for couleur in ("Noir", "Bleu"):
            conn.execute("INSERT INTO variantes(produit_id,taille,couleur,stock) VALUES (?,?,?,?)",
                         (pid, taille, couleur, 5))

for nom, desc, prix, stock in [
    ("Écouteurs Bluetooth", "Autonomie 20 h, étui de charge, micro intégré.", 12000, 25),
    ("Chargeur rapide 20 W", "Compatible téléphones et tablettes, câble USB-C inclus.", 5500, 40),
    ("Batterie externe 10 000 mAh", "Deux ports USB, charge un téléphone 2 à 3 fois.", 14500, 15),
]:
    conn.execute("INSERT INTO produits(nom,description,type,prix,stock) VALUES (?,?,?,?,?)",
                 (nom, desc, "electronique", prix, stock))

for nom, desc, prix, fichier in [
    ("Guide : lancer sa boutique en ligne", "Les étapes pour vendre en ligne, de A à Z.", 3000, "guide-boutique.txt"),
    ("Pack de 50 modèles de CV", "Modèles modifiables pour candidatures.", 2500, "modeles-cv.txt"),
    ("Formation Excel pour débutants", "Les bases d’Excel en vidéos courtes.", 7500, "formation-excel.txt"),
]:
    conn.execute("INSERT INTO produits(nom,description,type,prix,fichier_digital) VALUES (?,?,?,?,?)",
                 (nom, desc, "digital", prix, fichier))
    with open(os.path.join("fichiers_digitaux", fichier), "w", encoding="utf-8") as f:
        f.write("Fichier de démonstration : remplace-le par ton vrai produit.\n")

conn.commit()
print("9 produits de démonstration ajoutés.")
