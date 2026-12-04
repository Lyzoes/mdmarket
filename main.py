"""Boutique en ligne - backend FastAPI + SQLite (vêtements, électronique, digital)."""
import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

load_dotenv()
BASE = os.path.dirname(os.path.abspath(__file__))  # les données restent à côté de main.py, d'où que le serveur soit lancé
DB = os.path.join(BASE, "boutique.db")
DOSSIER_FICHIERS = os.path.join(BASE, "fichiers_digitaux")
DOSSIER_IMAGES = os.path.join(BASE, "images")
print("Base de données utilisée :", DB)
ADMIN_KEY = os.getenv("ADMIN_API_KEY", "")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
TEST_MODE = os.getenv("TEST_MODE") == "1"
OPERATEURS_MANUEL = [  # numéros de réception des paiements, définis dans .env
    ("orange", "Orange Money", os.getenv("PAIEMENT_ORANGE", "")),
    ("moov", "Moov Money", os.getenv("PAIEMENT_MOOV", "")),
    ("telecel", "Telecel Money", os.getenv("PAIEMENT_TELECEL", "")),
]
BENEFICIAIRE = os.getenv("PAIEMENT_BENEFICIAIRE", "")
NOM_BOUTIQUE = os.getenv("NOM_BOUTIQUE", "M.D Market")
SMS_SECRET = os.getenv("SMS_SECRET", "")  # active la validation automatique par SMS (20 caractères minimum)
SMS_EXPEDITEURS = [e.strip().lower() for e in os.getenv("SMS_EXPEDITEURS", "").split(",") if e.strip()]
AUTO_MAX = int(os.getenv("VALIDATION_AUTO_MAX", "50000") or 50000)  # au-dessus, validation manuelle
COMMISSION_PCT = int(os.getenv("COMMISSION_PCT", "20") or 20)  # commission de M.D Market sur les ventes des vendeurs
VENTES_PAR_VERSEMENT = 5  # le vendeur est payé après chaque lot de 5 ventes
ADMIN_WHATSAPP = os.getenv("ADMIN_WHATSAPP", "")
ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "")
VISIBLE = "(vendeur_id IS NULL OR vendeur_id IN (SELECT id FROM vendeurs WHERE statut='accepte'))"
CATEGORIES = [("mode", "Mode et vêtements", "👗"), ("chaussures", "Chaussures", "👟"), ("electronique", "Électronique et téléphones", "📱"),
              ("informatique", "Informatique", "💻"), ("maison", "Maison et cuisine", "🏠"), ("beaute", "Beauté et santé", "💄"),
              ("alimentation", "Alimentation et boissons", "🍎"), ("enfants", "Bébé et enfants", "🧸"), ("sport", "Sport et loisirs", "⚽"),
              ("auto", "Auto et moto", "🚗"), ("agriculture", "Agriculture et matières premières", "🌾"), ("construction", "Bricolage et matériaux", "🔧"),
              ("bureau", "Bureau et papeterie", "📎"), ("bijoux", "Bijoux et accessoires", "💍"), ("digital", "Produits digitaux et services", "⚡"),
              ("autres", "Autres", "📦")]
CLES_CATEGORIES = {c[0] for c in CATEGORIES}
USSD = {}  # codes de transfert pré-remplis, définis dans .env (voir .env.example)
for _id in ("orange", "moov", "telecel"):
    _code = os.getenv("USSD_" + _id.upper(), "").strip()
    if _code and re.match(r"^[0-9*#{}a-z]+$", _code) and "{montant}" in _code:
        USSD[_id] = _code
    elif _code:
        print(f"Attention : USSD_{_id.upper()} ignoré (il doit contenir {{montant}} et seulement des chiffres, *, # et {{numero}})")
PRODUCTION = os.getenv("PRODUCTION") == "1"
ORIGINES = [o.strip() for o in os.getenv("ORIGINES_AUTORISEES", "").split(",") if o.strip()] or (
    [] if PRODUCTION else ["http://127.0.0.1:5500", "http://localhost:5500"])
if PRODUCTION:  # refuse de démarrer avec une configuration dangereuse
    if len(ADMIN_KEY) < 24:
        raise RuntimeError("PRODUCTION=1 : ADMIN_API_KEY doit faire au moins 24 caractères")
    if TEST_MODE:
        raise RuntimeError("PRODUCTION=1 : mets TEST_MODE=0")
    if not any(num for _, _, num in OPERATEURS_MANUEL):
        raise RuntimeError("PRODUCTION=1 : renseigne au moins un numéro PAIEMENT_... dans .env")
LIEN_VALIDE_HEURES = 48
TELECHARGEMENTS_MAX = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS produits (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  nom TEXT NOT NULL, description TEXT DEFAULT '',
  type TEXT NOT NULL CHECK (type IN ('vetement','electronique','digital')),
  prix INTEGER NOT NULL CHECK (prix > 0),
  stock INTEGER, image_url TEXT DEFAULT '', fichier_digital TEXT,
  actif INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS variantes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  produit_id INTEGER NOT NULL REFERENCES produits(id) ON DELETE CASCADE,
  taille TEXT DEFAULT '', couleur TEXT DEFAULT '', stock INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS commandes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  reference TEXT UNIQUE NOT NULL, nom TEXT NOT NULL, telephone TEXT NOT NULL,
  email TEXT NOT NULL, adresse TEXT DEFAULT '', total INTEGER NOT NULL,
  statut TEXT NOT NULL DEFAULT 'en_attente', cree_le TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS lignes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  commande_id INTEGER NOT NULL REFERENCES commandes(id),
  produit_id INTEGER NOT NULL REFERENCES produits(id),
  variante_id INTEGER, quantite INTEGER NOT NULL, prix_unitaire INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS telechargements (
  token TEXT PRIMARY KEY, ligne_id INTEGER NOT NULL REFERENCES lignes(id),
  expire_le TEXT NOT NULL, nb INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS bannieres (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  titre TEXT NOT NULL, texte TEXT DEFAULT '', image_url TEXT DEFAULT '',
  cible TEXT DEFAULT '', fin TEXT DEFAULT '', actif INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS clients (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  nom TEXT NOT NULL, email TEXT UNIQUE NOT NULL, telephone TEXT NOT NULL,
  mdp_hash TEXT NOT NULL, cree_le TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (
  token_hash TEXT PRIMARY KEY, client_id INTEGER NOT NULL REFERENCES clients(id),
  expire_le TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS activites (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  type TEXT NOT NULL, detail TEXT DEFAULT '', cree_le TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS livreurs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  nom TEXT NOT NULL, telephone TEXT NOT NULL, localites TEXT NOT NULL,
  actif INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS paiements_manuels (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  commande_id INTEGER NOT NULL REFERENCES commandes(id),
  operateur TEXT NOT NULL, telephone_payeur TEXT NOT NULL,
  reference_transaction TEXT NOT NULL, statut TEXT NOT NULL DEFAULT 'a_verifier',
  cree_le TEXT NOT NULL, UNIQUE(operateur, reference_transaction));
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  client_id INTEGER NOT NULL REFERENCES clients(id),
  titre TEXT NOT NULL, message TEXT NOT NULL, lu INTEGER NOT NULL DEFAULT 0, cree_le TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sms_recus (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  expediteur TEXT NOT NULL, texte TEXT NOT NULL, empreinte TEXT UNIQUE NOT NULL,
  utilise INTEGER NOT NULL DEFAULT 0, recu_le TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS vendeurs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, client_id INTEGER UNIQUE NOT NULL REFERENCES clients(id),
  boutique TEXT DEFAULT '', description TEXT DEFAULT '', adresse TEXT DEFAULT '', ville TEXT DEFAULT '',
  telephone TEXT DEFAULT '', whatsapp TEXT DEFAULT '', email_pro TEXT DEFAULT '',
  moyen_paiement TEXT DEFAULT '', numero_compte TEXT DEFAULT '', nom_compte TEXT DEFAULT '',
  statut TEXT NOT NULL DEFAULT 'brouillon', motif TEXT DEFAULT '', cree_le TEXT NOT NULL, valide_le TEXT);
CREATE TABLE IF NOT EXISTS versements (
  id INTEGER PRIMARY KEY AUTOINCREMENT, vendeur_id INTEGER NOT NULL REFERENCES vendeurs(id),
  brut INTEGER NOT NULL, commission INTEGER NOT NULL, net INTEGER NOT NULL,
  moyen TEXT DEFAULT '', numero_compte TEXT DEFAULT '', nom_compte TEXT DEFAULT '',
  statut TEXT NOT NULL DEFAULT 'a_verser', cree_le TEXT NOT NULL, verse_le TEXT);
CREATE TABLE IF NOT EXISTS ventes_vendeur (
  id INTEGER PRIMARY KEY AUTOINCREMENT, vendeur_id INTEGER NOT NULL REFERENCES vendeurs(id),
  commande_id INTEGER NOT NULL REFERENCES commandes(id), montant INTEGER NOT NULL,
  versement_id INTEGER, cree_le TEXT NOT NULL);
"""


@contextmanager
def db():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


with db() as _c:
    _c.executescript(SCHEMA)
    if "client_id" not in [r["name"] for r in _c.execute("PRAGMA table_info(commandes)")]:
        _c.execute("ALTER TABLE commandes ADD COLUMN client_id INTEGER")
    if "conditions_le" not in [r["name"] for r in _c.execute("PRAGMA table_info(clients)")]:
        _c.execute("ALTER TABLE clients ADD COLUMN conditions_le TEXT")
    for col in ("code_retrait", "paye_le"):
        if col not in [r["name"] for r in _c.execute("PRAGMA table_info(commandes)")]:
            _c.execute(f"ALTER TABLE commandes ADD COLUMN {col} TEXT")
    for table, col, defn in (("produits", "vendeur_id", "INTEGER"), ("produits", "categorie", "TEXT DEFAULT 'autres'"), ("livreurs", "vendeur_id", "INTEGER")):
        if col not in [r["name"] for r in _c.execute(f"PRAGMA table_info({table})")]:
            _c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {defn}")
os.makedirs(DOSSIER_FICHIERS, exist_ok=True)
os.makedirs(DOSSIER_IMAGES, exist_ok=True)

app = FastAPI(title="Boutique en ligne", **({"docs_url": None, "redoc_url": None, "openapi_url": None} if PRODUCTION else {}))
app.mount("/images", StaticFiles(directory=DOSSIER_IMAGES), name="images")
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINES,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def entetes_securite(request: Request, call_next):
    rep = await call_next(request)
    rep.headers["X-Content-Type-Options"] = "nosniff"
    rep.headers["X-Frame-Options"] = "DENY"
    rep.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if PRODUCTION:
        rep.headers["Strict-Transport-Security"] = "max-age=31536000"
    return rep


def admin(request: Request, x_api_key: str = Header(default="")):
    cle = f"admin|{ip_client(request)}"
    limiter(cle, 10)  # 10 mauvaises clés en 10 minutes : blocage temporaire
    if not ADMIN_KEY or not secrets.compare_digest(x_api_key.encode(), ADMIN_KEY.encode()):
        ECHECS.setdefault(cle, []).append(time.time())
        raise HTTPException(401, "Clé API invalide")


# ---------- Modèles ----------
class ProduitIn(BaseModel):
    nom: str
    description: str = ""
    type: Literal["vetement", "electronique", "digital"]
    prix: int = Field(gt=0)  # en XOF
    stock: Optional[int] = Field(default=None, ge=0)  # électronique uniquement
    image_url: str = ""
    fichier_digital: Optional[str] = None  # nom du fichier dans fichiers_digitaux/
    actif: bool = True
    categorie: str = "autres"


class VarianteIn(BaseModel):
    taille: str = ""
    couleur: str = ""
    stock: int = Field(ge=0)


class LigneIn(BaseModel):
    produit_id: int
    variante_id: Optional[int] = None
    quantite: int = Field(ge=1, le=20)


class CommandeIn(BaseModel):
    adresse: str = ""
    lignes: list[LigneIn] = Field(min_length=1)


class StatutIn(BaseModel):
    statut: Literal["expedie", "livre", "annule"]


# ---------- Vitrine publique ----------
def produit_public(conn, row):
    p = dict(row)
    p.pop("fichier_digital", None)  # ne jamais exposer le fichier
    p["variantes"] = [dict(v) for v in conn.execute(
        "SELECT id, taille, couleur, stock FROM variantes WHERE produit_id=?", (p["id"],))]
    p["vendeur"] = None
    if p.get("vendeur_id"):
        v = conn.execute("SELECT id, boutique, ville FROM vendeurs WHERE id=?", (p["vendeur_id"],)).fetchone()
        p["vendeur"] = dict(v) if v else None
    return p


@app.get("/produits")
def lister_produits(type: Optional[str] = None):
    with db() as conn:
        sql, args = "SELECT * FROM produits WHERE actif=1 AND " + VISIBLE, []
        if type:
            sql += " AND type=?"
            args.append(type)
        return [produit_public(conn, r) for r in conn.execute(sql, args)]


@app.get("/produits/{pid}")
def voir_produit(pid: int):
    with db() as conn:
        r = conn.execute("SELECT * FROM produits WHERE id=? AND actif=1 AND " + VISIBLE, (pid,)).fetchone()
        if not r:
            raise HTTPException(404, "Produit introuvable")
        return produit_public(conn, r)


# ---------- Comptes clients ----------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ECHECS: dict = {}  # tentatives de connexion échouées (anti force brute)


def hacher(mdp: str, sel: Optional[bytes] = None) -> str:
    sel = sel or os.urandom(16)
    h = hashlib.pbkdf2_hmac("sha256", mdp.encode(), sel, 600_000)
    return sel.hex() + "$" + h.hex()


def verifier(mdp: str, stocke: str) -> bool:
    sel, h = stocke.split("$")
    return hmac.compare_digest(hacher(mdp, bytes.fromhex(sel)).split("$")[1], h)


FAUX_HASH = hacher("mot-de-passe-factice")  # égalise le temps de réponse si l'email est inconnu


def limiter(cle: str, maximum: int = 5):
    maintenant = time.time()
    essais = [t for t in ECHECS.get(cle, []) if maintenant - t < 600]
    ECHECS[cle] = essais
    if len(essais) >= maximum:
        raise HTTPException(429, "Trop de tentatives. Réessaie dans quelques minutes.")


def creer_session(conn, client_id: int) -> str:
    token = secrets.token_urlsafe(32)
    expire = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat()
    conn.execute("INSERT INTO sessions(token_hash, client_id, expire_le) VALUES (?,?,?)",
                 (hashlib.sha256(token.encode()).hexdigest(), client_id, expire))
    return token


def client_courant(authorization: str = Header(default="")):
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Connecte-toi pour continuer")
    h = hashlib.sha256(authorization[7:].encode()).hexdigest()
    with db() as conn:
        r = conn.execute(
            "SELECT c.* FROM sessions s JOIN clients c ON c.id=s.client_id "
            "WHERE s.token_hash=? AND s.expire_le>?",
            (h, datetime.now(timezone.utc).isoformat())).fetchone()
    if not r:
        raise HTTPException(401, "Session expirée, reconnecte-toi")
    return dict(r)


class InscriptionIn(BaseModel):
    nom: str = Field(min_length=2, max_length=80)
    email: str = Field(max_length=120)
    telephone: str = Field(min_length=6, max_length=20)
    mot_de_passe: str = Field(min_length=8, max_length=100)
    conditions: bool = False


class ConnexionIn(BaseModel):
    email: str
    mot_de_passe: str


@app.post("/auth/inscription")
def inscription(i: InscriptionIn, request: Request):
    compter(f"ins|{ip_client(request)}", 5, 3600)  # 5 inscriptions par heure et par adresse
    if not i.conditions:
        raise HTTPException(400, "Tu dois accepter les conditions de vente et la politique de confidentialité")
    email = i.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Adresse email invalide")
    with db() as conn:
        if conn.execute("SELECT 1 FROM clients WHERE email=?", (email,)).fetchone():
            raise HTTPException(409, "Un compte existe déjà avec cet email. Connecte-toi.")
        cur = conn.execute(
            "INSERT INTO clients(nom,email,telephone,mdp_hash,cree_le,conditions_le) VALUES (?,?,?,?,?,?)",
            (i.nom.strip(), email, i.telephone.strip(), hacher(i.mot_de_passe),
             datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()))
        journaliser(conn, cur.lastrowid, "inscription")
        return {"token": creer_session(conn, cur.lastrowid), "nom": i.nom.strip()}


@app.post("/auth/connexion")
def connexion(i: ConnexionIn, request: Request):
    email = i.email.strip().lower()
    cle = f"{request.client.host if request.client else '?'}|{email}"
    limiter(cle)
    with db() as conn:
        c = conn.execute("SELECT * FROM clients WHERE email=?", (email,)).fetchone()
        ok = verifier(i.mot_de_passe, c["mdp_hash"] if c else FAUX_HASH)
        if not c or not ok:
            ECHECS.setdefault(cle, []).append(time.time())
            raise HTTPException(401, "Email ou mot de passe incorrect")
        conn.execute("DELETE FROM sessions WHERE expire_le<?", (datetime.now(timezone.utc).isoformat(),))
        journaliser(conn, c["id"], "connexion")
        return {"token": creer_session(conn, c["id"]), "nom": c["nom"]}


@app.post("/auth/deconnexion")
def deconnexion(authorization: str = Header(default="")):
    if authorization.startswith("Bearer "):
        with db() as conn:
            conn.execute("DELETE FROM sessions WHERE token_hash=?",
                         (hashlib.sha256(authorization[7:].encode()).hexdigest(),))
    return {"ok": True}


@app.get("/mes-commandes")
def mes_commandes(client: dict = Depends(client_courant)):
    with db() as conn:
        res = []
        for o in conn.execute("SELECT * FROM commandes WHERE client_id=? ORDER BY id DESC",
                              (client["id"],)).fetchall():
            articles = articles_commande(conn, o["id"])
            liens = conn.execute(
                "SELECT t.token, p.nom FROM telechargements t JOIN lignes l ON l.id=t.ligne_id "
                "JOIN produits p ON p.id=l.produit_id WHERE l.commande_id=?", (o["id"],)).fetchall()
            res.append({"reference": o["reference"], "statut": o["statut"], "total": o["total"],
                        "articles": articles, "groupes": groupes_commande(conn, o["id"]),
                        "physique": bool(conn.execute(
                            "SELECT 1 FROM lignes l JOIN produits p ON p.id=l.produit_id "
                            "WHERE l.commande_id=? AND p.type!='digital' LIMIT 1", (o["id"],)).fetchone()),
                        "telechargements": [{"produit": r["nom"], "lien": f"/telechargement/{r['token']}"}
                                            for r in liens]})
        return res


# ---------- Paiement (à brancher) ----------
async def creer_paiement(reference: str, montant: int, client: dict) -> str:
    """Retourne l'URL de paiement à ouvrir pour le client.
    À ADAPTER : reprends ici l'appel YengaPay qui fonctionne dans M.A PAY.
    Configure le webhook YengaPay sur : /webhook/yengapay?secret=<WEBHOOK_SECRET>"""
    return f"MANUEL:{reference}"  # paiement manuel, validé par l'administrateur


def marquer_paye(conn, reference: str) -> bool:
    """Idempotent : ne fait rien si la commande n'est plus 'en_attente'."""
    o = conn.execute("SELECT * FROM commandes WHERE reference=?", (reference,)).fetchone()
    if not o or o["statut"] not in ("en_attente", "a_verifier"):
        return False
    conn.execute("UPDATE commandes SET statut='paye', code_retrait=?, paye_le=? WHERE id=?",
                 (secrets.token_hex(3).upper(), datetime.now(timezone.utc).isoformat(), o["id"]))
    journaliser(conn, o["client_id"], "commande_payee", reference)
    physique = conn.execute("SELECT 1 FROM lignes l JOIN produits p ON p.id=l.produit_id "
                            "WHERE l.commande_id=? AND p.type!='digital' LIMIT 1", (o["id"],)).fetchone()
    notifier(conn, o["client_id"], "Paiement validé",
             f"Ta commande {reference} chez {NOM_BOUTIQUE} est payée. " +
             ("Trouve un livreur pour récupérer ton colis et montre-lui ta preuve d'achat." if physique
              else "Tes produits digitaux sont disponibles dans Mon compte."))
    enregistrer_ventes(conn, o["id"], reference)
    expire = (datetime.now(timezone.utc) + timedelta(hours=LIEN_VALIDE_HEURES)).isoformat()
    lignes = conn.execute(
        "SELECT l.*, p.type FROM lignes l JOIN produits p ON p.id=l.produit_id "
        "WHERE l.commande_id=?", (o["id"],)).fetchall()
    for l in lignes:
        if l["type"] == "vetement":
            conn.execute("UPDATE variantes SET stock=MAX(stock-?,0) WHERE id=?",
                         (l["quantite"], l["variante_id"]))
        elif l["type"] == "electronique":
            conn.execute("UPDATE produits SET stock=MAX(stock-?,0) WHERE id=?",
                         (l["quantite"], l["produit_id"]))
        else:  # digital : lien de téléchargement temporaire
            conn.execute("INSERT INTO telechargements(token, ligne_id, expire_le) VALUES (?,?,?)",
                         (secrets.token_urlsafe(32), l["id"], expire))
    return True


# ---------- Commandes ----------
@app.post("/commandes")
async def creer_commande(c: CommandeIn, client: dict = Depends(client_courant)):
    compter(f"cmd|{client['id']}", 15, 3600)
    with db() as conn:
        total, lignes, livraison = 0, [], False
        for l in c.lignes:
            p = conn.execute("SELECT * FROM produits WHERE id=? AND actif=1 AND " + VISIBLE,
                             (l.produit_id,)).fetchone()
            if not p:
                raise HTTPException(404, f"Produit {l.produit_id} introuvable")
            if p["type"] == "vetement":
                v = conn.execute("SELECT * FROM variantes WHERE id=? AND produit_id=?",
                                 (l.variante_id, p["id"])).fetchone()
                if not v:
                    raise HTTPException(400, f"Choisis une taille/couleur pour {p['nom']}")
                if v["stock"] < l.quantite:
                    raise HTTPException(409, f"Stock insuffisant pour {p['nom']}")
                livraison = True
            elif p["type"] == "electronique":
                if p["stock"] is None or p["stock"] < l.quantite:
                    raise HTTPException(409, f"Stock insuffisant pour {p['nom']}")
                livraison = True
            elif l.quantite != 1:
                raise HTTPException(400, "Un produit digital s'achète en 1 exemplaire")
            total += p["prix"] * l.quantite  # prix toujours lu en base, jamais du client
            lignes.append((p["id"], l.variante_id, l.quantite, p["prix"]))
        if livraison and not c.adresse.strip():
            raise HTTPException(400, "Adresse de livraison obligatoire")
        reference = "CMD-" + uuid.uuid4().hex[:10].upper()
        cur = conn.execute(
            "INSERT INTO commandes(reference,nom,telephone,email,adresse,total,cree_le,client_id) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (reference, client["nom"], client["telephone"], client["email"], c.adresse, total,
             datetime.now(timezone.utc).isoformat(), client["id"]))
        for pid, vid, qte, prix in lignes:
            conn.execute("INSERT INTO lignes(commande_id,produit_id,variante_id,quantite,prix_unitaire) "
                         "VALUES (?,?,?,?,?)", (cur.lastrowid, pid, vid, qte, prix))
        journaliser(conn, client["id"], "commande_creee", reference)
    url = await creer_paiement(reference, total, client)
    return {"reference": reference, "total": total, "paiement_url": url}


@app.get("/commandes/{reference}")
def suivi_commande(reference: str, telephone: str):
    with db() as conn:
        o = conn.execute("SELECT * FROM commandes WHERE reference=? AND telephone=?",
                         (reference, telephone)).fetchone()
        if not o:
            raise HTTPException(404, "Commande introuvable")
        liens = conn.execute(
            "SELECT t.token, p.nom FROM telechargements t "
            "JOIN lignes l ON l.id=t.ligne_id JOIN produits p ON p.id=l.produit_id "
            "WHERE l.commande_id=?", (o["id"],)).fetchall()
        return {"reference": o["reference"], "statut": o["statut"], "total": o["total"],
                "telechargements": [{"produit": r["nom"], "lien": f"/telechargement/{r['token']}"}
                                    for r in liens]}


@app.post("/webhook/yengapay")
async def webhook_yengapay(request: Request, secret: str = ""):
    if not WEBHOOK_SECRET or not secrets.compare_digest(secret, WEBHOOK_SECRET):
        raise HTTPException(403, "Refusé")
    data = await request.json()
    # À ADAPTER : lis la référence et le statut selon le format réel envoyé par YengaPay
    reference = data.get("reference")
    statut = str(data.get("status", "")).lower()
    if reference and statut in ("paid", "success", "done"):
        with db() as conn:
            marquer_paye(conn, reference)
    return {"ok": True}


@app.get("/telechargement/{token}")
def telecharger(token: str):
    with db() as conn:
        t = conn.execute(
            "SELECT t.*, p.fichier_digital FROM telechargements t "
            "JOIN lignes l ON l.id=t.ligne_id JOIN produits p ON p.id=l.produit_id "
            "WHERE t.token=?", (token,)).fetchone()
        valide = (t and t["nb"] < TELECHARGEMENTS_MAX
                  and datetime.fromisoformat(t["expire_le"]) > datetime.now(timezone.utc))
        if not valide:
            raise HTTPException(410, "Lien invalide ou expiré")
        conn.execute("UPDATE telechargements SET nb=nb+1 WHERE token=?", (token,))
    nom = os.path.basename(t["fichier_digital"] or "")
    chemin = os.path.join(DOSSIER_FICHIERS, nom)
    if not nom or not os.path.isfile(chemin):
        raise HTTPException(404, "Fichier indisponible")
    return FileResponse(chemin, filename=nom)


# ---------- Admin (en-tête X-API-Key) ----------
@app.post("/admin/produits", dependencies=[Depends(admin)])
def ajouter_produit(p: ProduitIn):
    if p.type == "digital" and not p.fichier_digital:
        raise HTTPException(400, "fichier_digital obligatoire pour un produit digital")
    if p.type == "electronique" and p.stock is None:
        raise HTTPException(400, "stock obligatoire pour un produit électronique")
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO produits(nom,description,type,prix,stock,image_url,fichier_digital,actif,categorie) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (p.nom, p.description, p.type, p.prix, p.stock, p.image_url,
             p.fichier_digital, int(p.actif), p.categorie if p.categorie in CLES_CATEGORIES else "autres"))
        return {"id": cur.lastrowid}


@app.post("/admin/produits/{pid}/variantes", dependencies=[Depends(admin)])
def ajouter_variante(pid: int, v: VarianteIn):
    with db() as conn:
        p = conn.execute("SELECT type FROM produits WHERE id=?", (pid,)).fetchone()
        if not p or p["type"] != "vetement":
            raise HTTPException(400, "Les variantes sont réservées aux vêtements")
        cur = conn.execute("INSERT INTO variantes(produit_id,taille,couleur,stock) VALUES (?,?,?,?)",
                           (pid, v.taille, v.couleur, v.stock))
        return {"id": cur.lastrowid}


@app.get("/admin/commandes", dependencies=[Depends(admin)])
def lister_commandes():
    with db() as conn:
        res = []
        for r in conn.execute("SELECT * FROM commandes ORDER BY id DESC").fetchall():
            c = dict(r)
            c["articles"] = articles_commande(conn, c["id"])
            res.append(c)
        return res


@app.patch("/admin/commandes/{reference}/statut", dependencies=[Depends(admin)])
def changer_statut(reference: str, s: StatutIn):
    with db() as conn:
        cur = conn.execute("UPDATE commandes SET statut=? WHERE reference=?", (s.statut, reference))
        if cur.rowcount == 0:
            raise HTTPException(404, "Commande introuvable")
        c = conn.execute("SELECT client_id FROM commandes WHERE reference=?", (reference,)).fetchone()
        suffixe = {"expedie": "expediee", "livre": "livree", "annule": "annulee"}[s.statut]
        journaliser(conn, c["client_id"], "commande_" + suffixe, reference)
        return {"ok": True}


@app.post("/admin/commandes/{reference}/simuler-paiement", dependencies=[Depends(admin)])
def simuler_paiement(reference: str):
    if not TEST_MODE:
        raise HTTPException(403, "Disponible uniquement avec TEST_MODE=1")
    with db() as conn:
        return {"paye": marquer_paye(conn, reference)}


# ---------- Gestion des produits et des images (admin) ----------
class ProduitMaj(BaseModel):
    nom: Optional[str] = None
    description: Optional[str] = None
    prix: Optional[int] = Field(default=None, gt=0)
    stock: Optional[int] = Field(default=None, ge=0)
    image_url: Optional[str] = None
    actif: Optional[bool] = None
    categorie: Optional[str] = None


class StockIn(BaseModel):
    stock: int = Field(ge=0)


class ImageIn(BaseModel):
    nom: str
    data: str  # image encodée en base64


@app.get("/admin/produits", dependencies=[Depends(admin)])
def admin_produits():
    with db() as conn:
        res = []
        for r in conn.execute("SELECT p.*, x.boutique AS boutique FROM produits p LEFT JOIN vendeurs x ON x.id=p.vendeur_id ORDER BY p.id DESC").fetchall():
            p = dict(r)
            p["variantes"] = [dict(v) for v in conn.execute(
                "SELECT * FROM variantes WHERE produit_id=?", (p["id"],))]
            res.append(p)
        return res


@app.patch("/admin/produits/{pid}", dependencies=[Depends(admin)])
def modifier_produit(pid: int, p: ProduitMaj):
    champs = p.model_dump(exclude_none=True)
    if "categorie" in champs and champs["categorie"] not in CLES_CATEGORIES:
        raise HTTPException(400, "Catégorie inconnue")
    if not champs:
        raise HTTPException(400, "Rien à modifier")
    if "actif" in champs:
        champs["actif"] = int(champs["actif"])
    sql = ", ".join(f"{k}=?" for k in champs)
    with db() as conn:
        cur = conn.execute(f"UPDATE produits SET {sql} WHERE id=?", (*champs.values(), pid))
        if cur.rowcount == 0:
            raise HTTPException(404, "Produit introuvable")
        return {"ok": True}


@app.patch("/admin/variantes/{vid}", dependencies=[Depends(admin)])
def modifier_variante(vid: int, s: StockIn):
    with db() as conn:
        cur = conn.execute("UPDATE variantes SET stock=? WHERE id=?", (s.stock, vid))
        if cur.rowcount == 0:
            raise HTTPException(404, "Variante introuvable")
        return {"ok": True}


@app.post("/admin/images", dependencies=[Depends(admin)])
def envoyer_image(i: ImageIn):
    ext = os.path.splitext(i.nom)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(400, "Formats acceptés : jpg, png, webp")
    try:
        contenu = base64.b64decode(i.data, validate=True)
    except Exception:
        raise HTTPException(400, "Image invalide")
    if len(contenu) > 3_000_000:
        raise HTTPException(413, "Image trop lourde (3 Mo maximum)")
    nom = secrets.token_hex(8) + ext
    with open(os.path.join(DOSSIER_IMAGES, nom), "wb") as f:
        f.write(contenu)
    return {"url": f"/images/{nom}"}


# ---------- Publicités de la boutique (bannières de la page d'accueil) ----------
class BanniereIn(BaseModel):
    titre: str
    texte: str = ""
    image_url: str = ""
    cible: str = ""  # "", "produit:12" ou "type:vetement"
    fin: str = ""    # date AAAA-MM-JJ, facultative
    actif: bool = True


class BanniereMaj(BaseModel):
    titre: Optional[str] = None
    texte: Optional[str] = None
    image_url: Optional[str] = None
    cible: Optional[str] = None
    fin: Optional[str] = None
    actif: Optional[bool] = None


def verifier_banniere(champs: dict):
    if champs.get("fin"):
        try:
            datetime.strptime(champs["fin"], "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, "Date de fin invalide (format AAAA-MM-JJ)")
    cible = champs.get("cible", "")
    if cible and not (cible.startswith("produit:") or cible.startswith("type:")):
        raise HTTPException(400, "Lien invalide")


@app.get("/bannieres")
def bannieres_publiques():
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT id, titre, texte, image_url, cible FROM bannieres "
            "WHERE actif=1 AND (fin='' OR fin>=date('now')) ORDER BY id DESC")]


@app.get("/admin/bannieres", dependencies=[Depends(admin)])
def admin_bannieres():
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM bannieres ORDER BY id DESC")]


@app.post("/admin/bannieres", dependencies=[Depends(admin)])
def ajouter_banniere(b: BanniereIn):
    verifier_banniere(b.model_dump())
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO bannieres(titre,texte,image_url,cible,fin,actif) VALUES (?,?,?,?,?,?)",
            (b.titre, b.texte, b.image_url, b.cible, b.fin, int(b.actif)))
        return {"id": cur.lastrowid}


@app.patch("/admin/bannieres/{bid}", dependencies=[Depends(admin)])
def modifier_banniere(bid: int, b: BanniereMaj):
    champs = b.model_dump(exclude_none=True)
    if not champs:
        raise HTTPException(400, "Rien à modifier")
    verifier_banniere(champs)
    if "actif" in champs:
        champs["actif"] = int(champs["actif"])
    sql = ", ".join(f"{k}=?" for k in champs)
    with db() as conn:
        cur = conn.execute(f"UPDATE bannieres SET {sql} WHERE id=?", (*champs.values(), bid))
        if cur.rowcount == 0:
            raise HTTPException(404, "Publicité introuvable")
        return {"ok": True}


@app.delete("/admin/bannieres/{bid}", dependencies=[Depends(admin)])
def supprimer_banniere(bid: int):
    with db() as conn:
        conn.execute("DELETE FROM bannieres WHERE id=?", (bid,))
        return {"ok": True}


# ---------- Historique des activités des clients ----------
TYPES_ACTIVITE = {"produit_vu", "panier_ajout"}  # types envoyés par la vitrine


def journaliser(conn, client_id, type_: str, detail: str = ""):
    if client_id:
        conn.execute("INSERT INTO activites(client_id,type,detail,cree_le) VALUES (?,?,?,?)",
                     (client_id, type_, detail[:200], datetime.now(timezone.utc).isoformat()))


def articles_commande(conn, commande_id: int) -> list:
    """Chaque article avec sa taille, pointure ou couleur choisie, et le vendeur."""
    res = []
    for l in conn.execute(
            "SELECT l.quantite, p.nom, v.taille, v.couleur, x.boutique FROM lignes l "
            "JOIN produits p ON p.id=l.produit_id LEFT JOIN variantes v ON v.id=l.variante_id "
            "LEFT JOIN vendeurs x ON x.id=p.vendeur_id WHERE l.commande_id=? ORDER BY l.id", (commande_id,)):
        detail = ", ".join(x for x in (l["taille"], l["couleur"]) if x)
        res.append(f"{l['quantite']} x {l['nom']}" + (f" ({detail})" if detail else "") + f", vendu par {l['boutique'] or NOM_BOUTIQUE}")
    return res


def groupes_commande(conn, commande_id: int, avec_contact: bool = True) -> list:
    """Articles regroupés par vendeur : une preuve par vendeur (nom, boutique, ville, articles, sous-total)."""
    groupes = {}
    for l in conn.execute(
            "SELECT l.quantite, l.prix_unitaire, p.nom, p.vendeur_id, v.taille, v.couleur, x.boutique, x.ville, x.whatsapp, x.email_pro, c.nom AS vendeur_nom "
            "FROM lignes l JOIN produits p ON p.id=l.produit_id LEFT JOIN variantes v ON v.id=l.variante_id "
            "LEFT JOIN vendeurs x ON x.id=p.vendeur_id LEFT JOIN clients c ON c.id=x.client_id "
            "WHERE l.commande_id=? ORDER BY l.id", (commande_id,)):
        g = groupes.setdefault(l["vendeur_id"], {"boutique": l["boutique"] or NOM_BOUTIQUE, "vendeur_nom": l["vendeur_nom"] or NOM_BOUTIQUE,
                                                 "ville": l["ville"] or "", "articles": [], "sous_total": 0,
                                                 **({"whatsapp": (l["whatsapp"] if l["vendeur_id"] else ADMIN_WHATSAPP) or "",
                                                     "email": (l["email_pro"] if l["vendeur_id"] else ADMIN_EMAIL) or ""} if avec_contact else {})})
        detail = ", ".join(x for x in (l["taille"], l["couleur"]) if x)
        montant = l["quantite"] * l["prix_unitaire"]
        g["articles"].append({"texte": f"{l['quantite']} x {l['nom']}" + (f" ({detail})" if detail else ""), "montant": montant})
        g["sous_total"] += montant
    return list(groupes.values())


class ActiviteIn(BaseModel):
    type: str
    detail: str = Field(default="", max_length=200)


@app.post("/activite")
def enregistrer_activite(a: ActiviteIn, client: dict = Depends(client_courant)):
    if a.type not in TYPES_ACTIVITE:
        raise HTTPException(400, "Type d'activité inconnu")
    compter(f"act|{client['id']}", 60, 60)
    limite = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    with db() as conn:
        doublon = conn.execute(
            "SELECT 1 FROM activites WHERE client_id=? AND type=? AND detail=? AND cree_le>?",
            (client["id"], a.type, a.detail, limite)).fetchone()
        if not doublon:
            journaliser(conn, client["id"], a.type, a.detail)
    return {"ok": True}


@app.get("/mon-historique")
def mon_historique(client: dict = Depends(client_courant)):
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT type, detail, cree_le FROM activites WHERE client_id=? ORDER BY id DESC LIMIT 100",
            (client["id"],))]


# ---------- Clients (admin) ----------
@app.get("/admin/clients", dependencies=[Depends(admin)])
def admin_clients():
    with db() as conn:
        return [dict(r) for r in conn.execute("""
            SELECT c.id, c.nom, c.email, c.telephone, c.cree_le,
              (SELECT COUNT(*) FROM commandes o WHERE o.client_id=c.id) AS nb_commandes,
              (SELECT COALESCE(SUM(total),0) FROM commandes o
                 WHERE o.client_id=c.id AND o.statut IN ('paye','expedie','livre')) AS total_depense,
              (SELECT MAX(cree_le) FROM activites a WHERE a.client_id=c.id) AS derniere_activite
            FROM clients c ORDER BY c.id DESC""")]


@app.get("/admin/clients/{cid}", dependencies=[Depends(admin)])
def admin_client(cid: int):
    with db() as conn:
        c = conn.execute("SELECT id, nom, email, telephone, cree_le FROM clients WHERE id=?", (cid,)).fetchone()
        if not c:
            raise HTTPException(404, "Client introuvable")
        commandes = []
        for o in conn.execute("SELECT * FROM commandes WHERE client_id=? ORDER BY id DESC", (cid,)).fetchall():
            commandes.append({"reference": o["reference"], "statut": o["statut"], "total": o["total"],
                              "adresse": o["adresse"], "cree_le": o["cree_le"],
                              "articles": articles_commande(conn, o["id"])})
        activites = [dict(r) for r in conn.execute(
            "SELECT type, detail, cree_le FROM activites WHERE client_id=? ORDER BY id DESC LIMIT 200", (cid,))]
        return {"client": dict(c), "commandes": commandes, "activites": activites}


# ---------- Livreurs ----------
class LivreurIn(BaseModel):
    nom: str = Field(min_length=2, max_length=80)
    telephone: str = Field(min_length=6, max_length=25)
    localites: str = Field(min_length=2, max_length=300)  # séparées par des virgules
    actif: bool = True


class LivreurMaj(BaseModel):
    nom: Optional[str] = Field(default=None, min_length=2, max_length=80)
    telephone: Optional[str] = Field(default=None, min_length=6, max_length=25)
    localites: Optional[str] = Field(default=None, min_length=2, max_length=300)
    actif: Optional[bool] = None


def sans_accents(t: str) -> str:
    return unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()


@app.get("/livreurs")
def chercher_livreurs(localite: str = "", quartier: str = "", client: dict = Depends(client_courant)):
    ville, quart = sans_accents(localite.strip()), sans_accents(quartier.strip())
    with db() as conn:
        tous = [dict(r) for r in conn.execute(
            "SELECT l.id, l.nom, l.telephone, l.localites, x.boutique AS boutique FROM livreurs l LEFT JOIN vendeurs x ON x.id=l.vendeur_id "
            "WHERE l.actif=1 AND (l.vendeur_id IS NULL OR x.statut='accepte') ORDER BY l.nom")]
    voulus = bool(ville) + bool(quart)
    res = []
    for l in tous:
        texte = sans_accents(l["localites"])
        score = (1 if ville and ville in texte else 0) + (1 if quart and quart in texte else 0)
        if score or not voulus:
            res.append((score, dict(l, correspondance="exacte" if voulus and score == voulus else "proche")))
    res.sort(key=lambda x: -x[0])
    return [r for _, r in res]


@app.get("/admin/livreurs", dependencies=[Depends(admin)])
def admin_livreurs():
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT l.*, x.boutique FROM livreurs l LEFT JOIN vendeurs x ON x.id=l.vendeur_id ORDER BY l.nom")]


@app.post("/admin/livreurs", dependencies=[Depends(admin)])
def ajouter_livreur(l: LivreurIn):
    with db() as conn:
        cur = conn.execute("INSERT INTO livreurs(nom,telephone,localites,actif) VALUES (?,?,?,?)",
                           (l.nom.strip(), l.telephone.strip(), l.localites.strip(), int(l.actif)))
        return {"id": cur.lastrowid}


@app.patch("/admin/livreurs/{lid}", dependencies=[Depends(admin)])
def modifier_livreur(lid: int, l: LivreurMaj):
    champs = l.model_dump(exclude_none=True)
    if not champs:
        raise HTTPException(400, "Rien à modifier")
    if "actif" in champs:
        champs["actif"] = int(champs["actif"])
    sql = ", ".join(f"{k}=?" for k in champs)
    with db() as conn:
        cur = conn.execute(f"UPDATE livreurs SET {sql} WHERE id=?", (*champs.values(), lid))
        if cur.rowcount == 0:
            raise HTTPException(404, "Livreur introuvable")
        return {"ok": True}


@app.delete("/admin/livreurs/{lid}", dependencies=[Depends(admin)])
def supprimer_livreur(lid: int):
    with db() as conn:
        conn.execute("DELETE FROM livreurs WHERE id=?", (lid,))
        return {"ok": True}


# ---------- Paiement manuel par Mobile Money (validé par l'administrateur) ----------
REF_RE = re.compile(r"^[A-Za-z0-9._-]{4,40}$")


class PaiementDeclareIn(BaseModel):
    operateur: str
    telephone_payeur: str = Field(min_length=6, max_length=25)
    reference_transaction: str = Field(min_length=4, max_length=40)


@app.get("/paiement/infos")
def infos_paiement():
    return {"beneficiaire": BENEFICIAIRE,
            "operateurs": [{"id": i, "nom": n, "numero": num, "ussd": USSD.get(i, "")} for i, n, num in OPERATEURS_MANUEL if num]}


@app.post("/commandes/{reference}/paiement")
def declarer_paiement(reference: str, p: PaiementDeclareIn, client: dict = Depends(client_courant)):
    ref_tx = p.reference_transaction.strip().upper()
    if not REF_RE.match(ref_tx):
        raise HTTPException(400, "Référence de transaction invalide")
    if p.operateur not in {i for i, _, num in OPERATEURS_MANUEL if num}:
        raise HTTPException(400, "Opérateur invalide")
    with db() as conn:
        o = conn.execute("SELECT * FROM commandes WHERE reference=? AND client_id=?",
                         (reference, client["id"])).fetchone()
        if not o:
            raise HTTPException(404, "Commande introuvable")
        if o["statut"] == "a_verifier":
            raise HTTPException(409, "Ton paiement est déjà en cours de vérification")
        if o["statut"] != "en_attente":
            raise HTTPException(409, "Cette commande n'attend plus de paiement")
        try:
            conn.execute(
                "INSERT INTO paiements_manuels(commande_id,operateur,telephone_payeur,reference_transaction,cree_le) "
                "VALUES (?,?,?,?,?)",
                (o["id"], p.operateur, p.telephone_payeur.strip(), ref_tx, datetime.now(timezone.utc).isoformat()))
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Cette référence de transaction a déjà été utilisée")
        conn.execute("UPDATE commandes SET statut='a_verifier' WHERE id=?", (o["id"],))
        journaliser(conn, client["id"], "paiement_declare", reference)
        pid = conn.execute("SELECT id FROM paiements_manuels WHERE commande_id=? ORDER BY id DESC LIMIT 1",
                           (o["id"],)).fetchone()["id"]
        essayer_validation_auto(conn, pid)  # le SMS de l'opérateur est peut-être déjà arrivé
        return {"ok": True}


@app.get("/admin/paiements", dependencies=[Depends(admin)])
def admin_paiements():
    with db() as conn:
        return [dict(r) for r in conn.execute("""
            SELECT p.id, p.operateur, p.telephone_payeur, p.reference_transaction, p.statut, p.cree_le,
                   c.reference, c.total, c.nom AS client_nom
            FROM paiements_manuels p JOIN commandes c ON c.id=p.commande_id
            ORDER BY (p.statut='a_verifier') DESC, p.id DESC""")]


def paiement_a_traiter(conn, pid: int):
    p = conn.execute(
        "SELECT p.*, c.reference, c.client_id FROM paiements_manuels p "
        "JOIN commandes c ON c.id=p.commande_id WHERE p.id=?", (pid,)).fetchone()
    if not p:
        raise HTTPException(404, "Paiement introuvable")
    if p["statut"] != "a_verifier":
        raise HTTPException(409, "Ce paiement a déjà été traité")
    return p


@app.post("/admin/paiements/{pid}/valider", dependencies=[Depends(admin)])
def valider_paiement(pid: int):
    with db() as conn:
        p = paiement_a_traiter(conn, pid)
        conn.execute("UPDATE paiements_manuels SET statut='valide' WHERE id=?", (pid,))
        marquer_paye(conn, p["reference"])  # stock, liens de téléchargement, historique
        return {"ok": True}


@app.post("/admin/paiements/{pid}/refuser", dependencies=[Depends(admin)])
def refuser_paiement(pid: int):
    with db() as conn:
        p = paiement_a_traiter(conn, pid)
        conn.execute("UPDATE paiements_manuels SET statut='refuse' WHERE id=?", (pid,))
        conn.execute("UPDATE commandes SET statut='en_attente' WHERE id=? AND statut='a_verifier'", (p["commande_id"],))
        journaliser(conn, p["client_id"], "paiement_refuse", p["reference"])
        notifier(conn, p["client_id"], "Paiement non retrouvé", f"Nous n'avons pas retrouvé ton paiement pour la commande {p['reference']}. Vérifie la référence de transaction et réessaie.")
        return {"ok": True}


# ---------- Pages du site (ouvre http://127.0.0.1:8000/ et http://127.0.0.1:8000/admin) ----------
DOSSIER_SITE = os.path.dirname(os.path.abspath(__file__))  # dossier où se trouve main.py


def servir_page(nom: str):
    chemin = os.path.join(DOSSIER_SITE, nom)
    if not os.path.isfile(chemin):
        raise HTTPException(404, f"Fichier {nom} introuvable. Place-le dans le même dossier que main.py : {DOSSIER_SITE}")
    return FileResponse(chemin)


@app.get("/", include_in_schema=False)
def page_vitrine():
    return servir_page("index.html")


@app.get("/admin", include_in_schema=False)
def page_admin():
    return servir_page("admin.html")


# ---------- Sécurité : limites, mots de passe ----------
def ip_client(request: Request) -> str:
    return request.client.host if request.client else "?"


def compter(cle: str, maximum: int, fenetre: int):
    """Limite le nombre de demandes d'une même clé sur une période (en secondes)."""
    maintenant = time.time()
    recentes = [t for t in ECHECS.get(cle, []) if maintenant - t < fenetre]
    if len(recentes) >= maximum:
        raise HTTPException(429, "Trop de demandes. Réessaie un peu plus tard.")
    recentes.append(maintenant)
    ECHECS[cle] = recentes


class ChangerMdpIn(BaseModel):
    ancien: str
    nouveau: str = Field(min_length=8, max_length=100)


@app.post("/auth/changer-mot-de-passe")
def changer_mot_de_passe(m: ChangerMdpIn, client: dict = Depends(client_courant)):
    compter(f"mdp|{client['id']}", 5, 600)
    if not verifier(m.ancien, client["mdp_hash"]):
        raise HTTPException(401, "Mot de passe actuel incorrect")
    with db() as conn:
        conn.execute("UPDATE clients SET mdp_hash=? WHERE id=?", (hacher(m.nouveau), client["id"]))
        conn.execute("DELETE FROM sessions WHERE client_id=?", (client["id"],))  # déconnecte les autres appareils
        journaliser(conn, client["id"], "mot_de_passe_change")
        return {"token": creer_session(conn, client["id"])}


@app.post("/admin/clients/{cid}/reinitialiser-mot-de-passe", dependencies=[Depends(admin)])
def reinitialiser_mot_de_passe(cid: int):
    temporaire = secrets.token_urlsafe(8)
    with db() as conn:
        cur = conn.execute("UPDATE clients SET mdp_hash=? WHERE id=?", (hacher(temporaire), cid))
        if cur.rowcount == 0:
            raise HTTPException(404, "Client introuvable")
        conn.execute("DELETE FROM sessions WHERE client_id=?", (cid,))
        journaliser(conn, cid, "mot_de_passe_reinitialise")
        return {"mot_de_passe_temporaire": temporaire}


@app.get("/legal.html", include_in_schema=False)
def page_legale():
    return servir_page("legal.html")


# ---------- Notifications, preuve d'achat, vérification par le livreur ----------
def notifier(conn, client_id, titre: str, message: str):
    if client_id:
        conn.execute("INSERT INTO notifications(client_id,titre,message,cree_le) VALUES (?,?,?,?)",
                     (client_id, titre, message, datetime.now(timezone.utc).isoformat()))


@app.get("/mes-notifications")
def mes_notifications(client: dict = Depends(client_courant)):
    with db() as conn:
        liste = [dict(r) for r in conn.execute(
            "SELECT id, titre, message, lu, cree_le FROM notifications WHERE client_id=? ORDER BY id DESC LIMIT 30",
            (client["id"],))]
    return {"non_lues": sum(1 for n in liste if not n["lu"]), "notifications": liste}


@app.post("/mes-notifications/lues")
def notifications_lues(client: dict = Depends(client_courant)):
    with db() as conn:
        conn.execute("UPDATE notifications SET lu=1 WHERE client_id=?", (client["id"],))
    return {"ok": True}


@app.get("/ma-preuve/{reference}")
def ma_preuve(reference: str, client: dict = Depends(client_courant)):
    with db() as conn:
        o = conn.execute("SELECT * FROM commandes WHERE reference=? AND client_id=? "
                         "AND statut IN ('paye','expedie','livre')", (reference, client["id"])).fetchone()
        if not o:
            raise HTTPException(404, "Preuve indisponible : la commande n'est pas encore payée")
        code = o["code_retrait"]
        if not code:  # commande payée avant l'ajout de cette fonction
            code = secrets.token_hex(3).upper()
            conn.execute("UPDATE commandes SET code_retrait=? WHERE id=?", (code, o["id"]))
        return {"boutique": NOM_BOUTIQUE, "reference": o["reference"], "code": code, "client": o["nom"],
                "total": o["total"], "paye_le": o["paye_le"], "statut": o["statut"], "cree_le": o["cree_le"],
                "articles": articles_commande(conn, o["id"]), "groupes": groupes_commande(conn, o["id"])}


@app.get("/verifier-commande")
def verifier_commande(reference: str, code: str, request: Request):
    compter(f"verif|{ip_client(request)}", 20, 600)
    with db() as conn:
        o = conn.execute("SELECT * FROM commandes WHERE reference=? AND code_retrait=? "
                         "AND statut IN ('paye','expedie','livre')",
                         (reference.strip().upper(), code.strip().upper())).fetchone()
        if not o:
            raise HTTPException(404, "Aucune commande payée ne correspond à ces informations")
        return {"boutique": NOM_BOUTIQUE, "reference": o["reference"], "statut": o["statut"],
                "client": o["nom"].split(" ")[0], "paye_le": o["paye_le"], "cree_le": o["cree_le"],
                "articles": articles_commande(conn, o["id"]), "groupes": groupes_commande(conn, o["id"], False)}


# ---------- Tailles et couleurs en lot (admin) ----------
class LotVariantesIn(BaseModel):
    tailles: list[str] = Field(default_factory=list, max_length=80)
    couleurs: list[str] = Field(default_factory=list, max_length=20)
    stock: int = Field(ge=0)


@app.post("/admin/produits/{pid}/variantes/lot", dependencies=[Depends(admin)])
def ajouter_lot_variantes(pid: int, l: LotVariantesIn):
    with db() as conn:
        p = conn.execute("SELECT type FROM produits WHERE id=?", (pid,)).fetchone()
        if not p or p["type"] != "vetement":
            raise HTTPException(400, "Les tailles sont réservées aux vêtements et chaussures")
        existantes = {(v["taille"], v["couleur"]) for v in conn.execute(
            "SELECT taille, couleur FROM variantes WHERE produit_id=?", (pid,))}
        couleurs = list(dict.fromkeys(c.strip() for c in l.couleurs if c.strip())) or [""]
        if not any(x.strip() for x in l.tailles + l.couleurs):
            raise HTTPException(400, "Indique au moins une taille, une pointure ou une couleur")
        ajoutees = 0
        for t in (list(dict.fromkeys(x.strip() for x in l.tailles if x.strip())) or [""]):
            for c in couleurs:
                if (t, c) not in existantes:
                    conn.execute("INSERT INTO variantes(produit_id,taille,couleur,stock) VALUES (?,?,?,?)",
                                 (pid, t, c, l.stock))
                    ajoutees += 1
        return {"ajoutees": ajoutees}


# ---------- Validation automatique par SMS (l'iPhone transmet les SMS de l'opérateur) ----------
def normaliser(t: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", t.upper())


def montants_du_sms(texte: str) -> set:
    res = set()
    for m in re.findall(r"\d[\d .,\u202f\u00a0]*\d|\d", texte):
        chiffres = re.sub(r"\D", "", m)
        if chiffres:
            res.add(int(chiffres))
    return res


def essayer_validation_auto(conn, pid: int) -> bool:
    """Valide le paiement seulement si un SMS d'opérateur contient la référence, le montant exact
    et le numéro du payeur. Sinon il reste à vérifier à la main."""
    if len(SMS_SECRET) < 20:
        return False
    p = conn.execute("SELECT p.*, c.reference, c.total FROM paiements_manuels p "
                     "JOIN commandes c ON c.id=p.commande_id WHERE p.id=?", (pid,)).fetchone()
    if not p or p["statut"] != "a_verifier" or p["total"] > AUTO_MAX:
        return False
    ref = normaliser(p["reference_transaction"])
    tel = re.sub(r"\D", "", p["telephone_payeur"])[-8:]
    if len(ref) < 6 or len(tel) < 8:
        return False
    for s in conn.execute("SELECT * FROM sms_recus WHERE utilise=0 ORDER BY id DESC LIMIT 200").fetchall():
        if (ref in normaliser(s["texte"]) and p["total"] in montants_du_sms(s["texte"])
                and tel in re.sub(r"\D", "", s["texte"])):
            conn.execute("UPDATE sms_recus SET utilise=1 WHERE id=?", (s["id"],))
            conn.execute("UPDATE paiements_manuels SET statut='valide_auto' WHERE id=?", (pid,))
            marquer_paye(conn, p["reference"])
            return True
    return False


@app.post("/webhook/sms")
async def webhook_sms(request: Request, secret: str = "", x_webhook_secret: str = Header(default="")):
    compter(f"sms|{ip_client(request)}", 120, 60)
    fourni = (x_webhook_secret or secret).encode()
    if len(SMS_SECRET) < 20 or not SMS_EXPEDITEURS or not secrets.compare_digest(fourni, SMS_SECRET.encode()):
        raise HTTPException(403, "Refusé")
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "Corps JSON attendu")
    texte = str(data.get("message") or data.get("texte") or data.get("body") or "").strip()
    exped = str(data.get("expediteur") or data.get("sender") or data.get("from") or "").strip()
    if not texte or len(texte) > 1000:
        raise HTTPException(400, "Message vide ou trop long")
    if not any(e in exped.lower() for e in SMS_EXPEDITEURS):
        return {"ok": True, "ignore": "expéditeur non autorisé"}
    empreinte = hashlib.sha256(texte.encode()).hexdigest()
    with db() as conn:
        if conn.execute("SELECT 1 FROM sms_recus WHERE empreinte=?", (empreinte,)).fetchone():
            return {"ok": True, "doublon": True}
        conn.execute("INSERT INTO sms_recus(expediteur,texte,empreinte,recu_le) VALUES (?,?,?,?)",
                     (exped[:60], texte, empreinte, datetime.now(timezone.utc).isoformat()))
        valides = 0
        for r in conn.execute("SELECT id FROM paiements_manuels WHERE statut='a_verifier'").fetchall():
            valides += essayer_validation_auto(conn, r["id"])
        return {"ok": True, "valides": valides}


@app.get("/admin/sms", dependencies=[Depends(admin)])
def admin_sms():
    with db() as conn:
        return [dict(r) for r in conn.execute(
            "SELECT expediteur, texte, utilise, recu_le FROM sms_recus ORDER BY id DESC LIMIT 20")]


@app.get("/stickers", include_in_schema=False)
def page_stickers():
    return servir_page("index-stickers.html")


@app.get("/theme.css", include_in_schema=False)
def feuille_de_style():
    return servir_page("theme.css")


# =====================================================================
# M.D Market : catégories, espace vendeur, ventes, versements
# =====================================================================
def fc(n) -> str:
    return f"{int(n):,}".replace(",", " ")


@app.get("/categories")
def liste_categories():
    return [{"cle": c, "nom": n, "icone": i} for c, n, i in CATEGORIES]


class ProfilVendeurIn(BaseModel):
    boutique: str = Field(min_length=2, max_length=80)
    description: str = Field(default="", max_length=500)
    adresse: str = Field(default="", max_length=200)
    ville: str = Field(min_length=2, max_length=80)
    telephone: str = Field(min_length=6, max_length=25)
    whatsapp: str = Field(min_length=6, max_length=25)  # numéro de discussion avec les clients
    email_pro: str = Field(default="", max_length=120)
    moyen_paiement: Literal["orange", "moov", "telecel", "autre"]
    numero_compte: str = Field(min_length=4, max_length=40)
    nom_compte: str = Field(min_length=2, max_length=80)


def vendeur_de(conn, client: dict):
    return conn.execute("SELECT * FROM vendeurs WHERE client_id=?", (client["id"],)).fetchone()


def vendeur_actif(client: dict = Depends(client_courant)):
    with db() as conn:
        v = vendeur_de(conn, client)
    if not v or v["statut"] != "accepte":
        raise HTTPException(403, "Ton espace vendeur n'est pas encore activé par M.D Market")
    return dict(v)


@app.get("/vendeur/profil")
def vendeur_profil(client: dict = Depends(client_courant)):
    with db() as conn:
        v = vendeur_de(conn, client)
    return {"profil": dict(v) if v else None, "commission": COMMISSION_PCT, "ventes_par_versement": VENTES_PAR_VERSEMENT,
            "contact_admin": {"whatsapp": ADMIN_WHATSAPP, "email": ADMIN_EMAIL}}


@app.put("/vendeur/profil")
def vendeur_maj_profil(p: ProfilVendeurIn, client: dict = Depends(client_courant)):
    if ADMIN_WHATSAPP and re.sub(r"\D", "", p.whatsapp)[-8:] == re.sub(r"\D", "", ADMIN_WHATSAPP)[-8:]:
        raise HTTPException(400, "Ce numéro est celui de M.D Market : indique le numéro de discussion de ta boutique")
    d = (p.boutique.strip(), p.description.strip(), p.adresse.strip(), p.ville.strip(), p.telephone.strip(),
         p.whatsapp.strip(), p.email_pro.strip(), p.moyen_paiement, p.numero_compte.strip(), p.nom_compte.strip())
    with db() as conn:
        v = vendeur_de(conn, client)
        if v and v["statut"] == "suspendu":
            raise HTTPException(403, "Ton espace vendeur est suspendu")
        if v:
            conn.execute("UPDATE vendeurs SET boutique=?,description=?,adresse=?,ville=?,telephone=?,whatsapp=?,email_pro=?,"
                         "moyen_paiement=?,numero_compte=?,nom_compte=? WHERE id=?", (*d, v["id"]))
        else:
            conn.execute("INSERT INTO vendeurs(client_id,boutique,description,adresse,ville,telephone,whatsapp,email_pro,"
                         "moyen_paiement,numero_compte,nom_compte,cree_le) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                         (client["id"], *d, datetime.now(timezone.utc).isoformat()))
        return {"ok": True}


@app.post("/vendeur/demande")
def vendeur_demande(client: dict = Depends(client_courant)):
    with db() as conn:
        v = vendeur_de(conn, client)
        if not v:
            raise HTTPException(400, "Remplis d'abord ton profil vendeur")
        if v["statut"] not in ("brouillon", "refuse"):
            raise HTTPException(409, "Ta demande est déjà envoyée ou traitée")
        conn.execute("UPDATE vendeurs SET statut='en_attente', motif='' WHERE id=?", (v["id"],))
        journaliser(conn, client["id"], "demande_vendeur")
        return {"ok": True}


@app.get("/vendeur/resume")
def vendeur_resume(v: dict = Depends(vendeur_actif)):
    with db() as conn:
        libres = conn.execute("SELECT COUNT(*), COALESCE(SUM(montant),0) FROM ventes_vendeur WHERE vendeur_id=? AND versement_id IS NULL", (v["id"],)).fetchone()
        total = conn.execute("SELECT COUNT(*), COALESCE(SUM(montant),0) FROM ventes_vendeur WHERE vendeur_id=?", (v["id"],)).fetchone()
        versements = [dict(r) for r in conn.execute("SELECT * FROM versements WHERE vendeur_id=? ORDER BY id DESC LIMIT 20", (v["id"],))]
    return {"ventes": total[0], "montant_ventes": total[1], "en_cours": libres[0], "montant_en_cours": libres[1],
            "objectif": VENTES_PAR_VERSEMENT, "commission": COMMISSION_PCT, "versements": versements}


def produit_du_vendeur(conn, pid: int, v: dict):
    if not conn.execute("SELECT 1 FROM produits WHERE id=? AND vendeur_id=?", (pid, v["id"])).fetchone():
        raise HTTPException(404, "Produit introuvable")


@app.get("/vendeur/produits")
def vendeur_produits(v: dict = Depends(vendeur_actif)):
    with db() as conn:
        res = []
        for r in conn.execute("SELECT * FROM produits WHERE vendeur_id=? ORDER BY id DESC", (v["id"],)).fetchall():
            p = dict(r)
            p.pop("fichier_digital", None)
            p["variantes"] = [dict(x) for x in conn.execute("SELECT * FROM variantes WHERE produit_id=?", (p["id"],))]
            res.append(p)
        return res


@app.post("/vendeur/produits")
def vendeur_ajouter_produit(p: ProduitIn, v: dict = Depends(vendeur_actif)):
    if p.type == "digital":
        raise HTTPException(400, "Les produits digitaux ne sont pas encore ouverts aux vendeurs")
    if p.type == "electronique" and p.stock is None:
        raise HTTPException(400, "Indique le stock du produit")
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO produits(nom,description,type,prix,stock,image_url,actif,vendeur_id,categorie) VALUES (?,?,?,?,?,?,?,?,?)",
            (p.nom, p.description, p.type, p.prix, p.stock, p.image_url, int(p.actif), v["id"],
             p.categorie if p.categorie in CLES_CATEGORIES else "autres"))
        return {"id": cur.lastrowid}


@app.patch("/vendeur/produits/{pid}")
def vendeur_modifier_produit(pid: int, p: ProduitMaj, v: dict = Depends(vendeur_actif)):
    with db() as conn:
        produit_du_vendeur(conn, pid, v)
    return modifier_produit(pid, p)


@app.post("/vendeur/produits/{pid}/variantes/lot")
def vendeur_lot_variantes(pid: int, l: LotVariantesIn, v: dict = Depends(vendeur_actif)):
    with db() as conn:
        produit_du_vendeur(conn, pid, v)
    return ajouter_lot_variantes(pid, l)


@app.patch("/vendeur/variantes/{vid}")
def vendeur_modifier_variante(vid: int, s: StockIn, v: dict = Depends(vendeur_actif)):
    with db() as conn:
        if not conn.execute("SELECT 1 FROM variantes x JOIN produits p ON p.id=x.produit_id WHERE x.id=? AND p.vendeur_id=?",
                            (vid, v["id"])).fetchone():
            raise HTTPException(404, "Variante introuvable")
    return modifier_variante(vid, s)


@app.post("/vendeur/images")
def vendeur_image(i: ImageIn, v: dict = Depends(vendeur_actif)):
    return envoyer_image(i)


def enregistrer_ventes(conn, commande_id: int, reference: str):
    """À chaque commande payée : une vente par vendeur concerné. Après 5 ventes, un versement est préparé."""
    maintenant = datetime.now(timezone.utc).isoformat()
    for r in conn.execute(
            "SELECT p.vendeur_id, SUM(l.prix_unitaire*l.quantite) AS montant FROM lignes l JOIN produits p ON p.id=l.produit_id "
            "WHERE l.commande_id=? AND p.vendeur_id IS NOT NULL GROUP BY p.vendeur_id", (commande_id,)).fetchall():
        v = conn.execute("SELECT * FROM vendeurs WHERE id=?", (r["vendeur_id"],)).fetchone()
        conn.execute("INSERT INTO ventes_vendeur(vendeur_id,commande_id,montant,cree_le) VALUES (?,?,?,?)",
                     (v["id"], commande_id, r["montant"], maintenant))
        notifier(conn, v["client_id"], "Nouvelle vente", f"Commande {reference} payée : {fc(r['montant'])} FCFA.")
        libres = conn.execute("SELECT id, montant FROM ventes_vendeur WHERE vendeur_id=? AND versement_id IS NULL ORDER BY id",
                              (v["id"],)).fetchall()
        while len(libres) >= VENTES_PAR_VERSEMENT:
            lot, libres = libres[:VENTES_PAR_VERSEMENT], libres[VENTES_PAR_VERSEMENT:]
            brut = sum(x["montant"] for x in lot)
            commission = round(brut * COMMISSION_PCT / 100)
            net = brut - commission
            cur = conn.execute(
                "INSERT INTO versements(vendeur_id,brut,commission,net,moyen,numero_compte,nom_compte,cree_le) VALUES (?,?,?,?,?,?,?,?)",
                (v["id"], brut, commission, net, v["moyen_paiement"], v["numero_compte"], v["nom_compte"], maintenant))
            conn.execute(f"UPDATE ventes_vendeur SET versement_id=? WHERE id IN ({','.join('?' * len(lot))})",
                         (cur.lastrowid, *[x["id"] for x in lot]))
            notifier(conn, v["client_id"], "Versement en préparation",
                     f"Tes {VENTES_PAR_VERSEMENT} dernières ventes totalisent {fc(brut)} FCFA. Après la commission de "
                     f"{COMMISSION_PCT} %, {fc(net)} FCFA te seront versés.")


# ---------- Vendeurs (admin) ----------
@app.get("/admin/vendeurs", dependencies=[Depends(admin)])
def admin_vendeurs():
    with db() as conn:
        res = []
        for v in conn.execute(
                "SELECT v.*, c.nom AS compte_nom, c.email AS compte_email, c.telephone AS compte_tel FROM vendeurs v "
                "JOIN clients c ON c.id=v.client_id ORDER BY (v.statut='en_attente') DESC, v.id DESC").fetchall():
            d = dict(v)
            d["nb_produits"], d["valeur_catalogue"] = tuple(conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(prix),0) FROM produits WHERE vendeur_id=? AND actif=1", (v["id"],)).fetchone())
            d["nb_ventes"], d["total_ventes"] = tuple(conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(montant),0) FROM ventes_vendeur WHERE vendeur_id=?", (v["id"],)).fetchone())
            d["nb_clients"] = conn.execute(
                "SELECT COUNT(DISTINCT c.client_id) FROM ventes_vendeur s JOIN commandes c ON c.id=s.commande_id WHERE s.vendeur_id=?",
                (v["id"],)).fetchone()[0]
            d["a_verser"] = conn.execute(
                "SELECT COALESCE(SUM(net),0) FROM versements WHERE vendeur_id=? AND statut='a_verser'", (v["id"],)).fetchone()[0]
            res.append(d)
        return res


@app.get("/admin/vendeurs/{vid}", dependencies=[Depends(admin)])
def admin_vendeur(vid: int):
    with db() as conn:
        v = conn.execute("SELECT v.*, c.nom AS compte_nom, c.email AS compte_email, c.telephone AS compte_tel FROM vendeurs v "
                         "JOIN clients c ON c.id=v.client_id WHERE v.id=?", (vid,)).fetchone()
        if not v:
            raise HTTPException(404, "Vendeur introuvable")
        produits = [dict(r) for r in conn.execute(
            "SELECT id, nom, categorie, prix, stock, actif, type FROM produits WHERE vendeur_id=? ORDER BY id DESC", (vid,))]
        versements = [dict(r) for r in conn.execute("SELECT * FROM versements WHERE vendeur_id=? ORDER BY id DESC", (vid,))]
        return {"vendeur": dict(v), "produits": produits, "versements": versements}


def changer_statut_vendeur(vid: int, statut: str, titre: str, message: str, motif: str = ""):
    with db() as conn:
        v = conn.execute("SELECT * FROM vendeurs WHERE id=?", (vid,)).fetchone()
        if not v:
            raise HTTPException(404, "Vendeur introuvable")
        conn.execute("UPDATE vendeurs SET statut=?, motif=?, valide_le=? WHERE id=?",
                     (statut, motif, datetime.now(timezone.utc).isoformat() if statut == "accepte" else v["valide_le"], vid))
        notifier(conn, v["client_id"], titre, message)
        return {"ok": True}


class MotifIn(BaseModel):
    motif: str = Field(default="", max_length=300)


@app.post("/admin/vendeurs/{vid}/accepter", dependencies=[Depends(admin)])
def accepter_vendeur(vid: int):
    return changer_statut_vendeur(vid, "accepte", "Espace vendeur activé", f"Bienvenue sur {NOM_BOUTIQUE} ! Tu peux maintenant publier tes produits.")


@app.post("/admin/vendeurs/{vid}/refuser", dependencies=[Depends(admin)])
def refuser_vendeur(vid: int, m: MotifIn):
    return changer_statut_vendeur(vid, "refuse", "Demande vendeur refusée", m.motif or "Ta demande n'a pas été acceptée. Contacte-nous pour plus d'informations.", m.motif)


@app.post("/admin/vendeurs/{vid}/suspendre", dependencies=[Depends(admin)])
def suspendre_vendeur(vid: int):
    return changer_statut_vendeur(vid, "suspendu", "Espace vendeur suspendu", "Ton espace vendeur est suspendu. Contacte l'administrateur.")


@app.post("/admin/vendeurs/{vid}/reactiver", dependencies=[Depends(admin)])
def reactiver_vendeur(vid: int):
    return changer_statut_vendeur(vid, "accepte", "Espace vendeur réactivé", "Ton espace vendeur est de nouveau actif.")


@app.post("/admin/versements/{vid}/verse", dependencies=[Depends(admin)])
def marquer_verse(vid: int):
    with db() as conn:
        r = conn.execute("SELECT v.*, x.client_id FROM versements v JOIN vendeurs x ON x.id=v.vendeur_id WHERE v.id=?", (vid,)).fetchone()
        if not r:
            raise HTTPException(404, "Versement introuvable")
        if r["statut"] != "a_verser":
            raise HTTPException(409, "Ce versement est déjà marqué comme versé")
        conn.execute("UPDATE versements SET statut='verse', verse_le=? WHERE id=?", (datetime.now(timezone.utc).isoformat(), vid))
        notifier(conn, r["client_id"], "Versement effectué", f"{fc(r['net'])} FCFA t'ont été versés ({r['moyen']} {r['numero_compte']}).")
        return {"ok": True}


@app.get("/vendeur", include_in_schema=False)
@app.get("/vendeur.html", include_in_schema=False)
def page_vendeur():
    return servir_page("vendeur.html")


@app.get("/vendeurs")
def chercher_vendeurs(q: str = ""):
    t = sans_accents(q.strip())
    with db() as conn:
        lignes = conn.execute(
            "SELECT v.id, v.boutique, v.ville, (SELECT COUNT(*) FROM produits p WHERE p.vendeur_id=v.id AND p.actif=1) AS nb_produits "
            "FROM vendeurs v WHERE v.statut='accepte' ORDER BY v.boutique").fetchall()
    return [dict(r) for r in lignes if t in sans_accents(f"{r['boutique']} {r['ville']}")][:20]


# ---------- Livreurs des vendeurs ----------
def livreur_du_vendeur(conn, lid: int, v: dict):
    if not conn.execute("SELECT 1 FROM livreurs WHERE id=? AND vendeur_id=?", (lid, v["id"])).fetchone():
        raise HTTPException(404, "Livreur introuvable")


@app.get("/vendeur/livreurs")
def vendeur_livreurs(v: dict = Depends(vendeur_actif)):
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM livreurs WHERE vendeur_id=? ORDER BY nom", (v["id"],))]


@app.post("/vendeur/livreurs")
def vendeur_ajouter_livreur(l: LivreurIn, v: dict = Depends(vendeur_actif)):
    with db() as conn:
        cur = conn.execute("INSERT INTO livreurs(nom,telephone,localites,actif,vendeur_id) VALUES (?,?,?,?,?)",
                           (l.nom.strip(), l.telephone.strip(), l.localites.strip(), int(l.actif), v["id"]))
        return {"id": cur.lastrowid}


@app.patch("/vendeur/livreurs/{lid}")
def vendeur_modifier_livreur(lid: int, l: LivreurMaj, v: dict = Depends(vendeur_actif)):
    with db() as conn:
        livreur_du_vendeur(conn, lid, v)
    return modifier_livreur(lid, l)


@app.delete("/vendeur/livreurs/{lid}")
def vendeur_supprimer_livreur(lid: int, v: dict = Depends(vendeur_actif)):
    with db() as conn:
        livreur_du_vendeur(conn, lid, v)
        conn.execute("DELETE FROM livreurs WHERE id=?", (lid,))
        return {"ok": True}


# ---------- Contacter un vendeur (WhatsApp, email) ----------
@app.get("/vendeurs/{vid}/contact")
def contact_vendeur(vid: int, client: dict = Depends(client_courant)):
    if vid == 0:  # produits de M.D Market : contact de l'administrateur
        return {"boutique": NOM_BOUTIQUE, "whatsapp": ADMIN_WHATSAPP, "email": ADMIN_EMAIL}
    with db() as conn:
        v = conn.execute("SELECT boutique, whatsapp, email_pro FROM vendeurs WHERE id=? AND statut='accepte'", (vid,)).fetchone()
    if not v:
        raise HTTPException(404, "Vendeur introuvable")
    return {"boutique": v["boutique"], "whatsapp": v["whatsapp"], "email": v["email_pro"]}
