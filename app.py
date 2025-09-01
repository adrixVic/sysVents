# app.py
from flask import Flask, render_template, request, jsonify
# from flask_cors import CORS
import threading, uuid, json, os, traceback
from datetime import datetime

# --- [NUEVO] Integraciones opcionales ---
import requests
import gspread
from google.oauth2.service_account import Credentials

app = Flask(__name__, static_folder="static", template_folder="templates")
# Si todo lo sirves desde el mismo dominio (Flask), no necesitas CORS.
# CORS(app)

DATA_FILE = "pending.json"   # archivo opcional para persistir la cola
_lock = threading.Lock()
_pending = []

# ------------------------------
#  Configuración Integraciones
# ------------------------------
# ID de tu Google Sheet (del enlace que pasaste)
GOOGLE_SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "1XNF36UoOkq8f7RLE638qkE_j8Ubw7qbYwcfLw4XzjxE")
# Nombre de la pestaña (worksheet). Usa "Sheet1" o el nombre que tengas en tu archivo.
GOOGLE_SHEET_WORKSHEET = os.getenv("GOOGLE_SHEET_WORKSHEET", "Sheet1")

# Ruta a credenciales del Service Account (JSON)
GOOGLE_CREDENTIALS_FILE = os.getenv("GOOGLE_CREDENTIALS_FILE", "credentials.json")

# (Opcional) URL desplegada de tu Apps Script (Web App: "Deploy" -> "New deployment" -> type: Web app)
# Nota: El link que compartiste es del editor, no el URL de despliegue. Pon aquí el URL de despliegue cuando lo tengas.
GAS_WEBAPP_URL = os.getenv("GAS_WEBAPP_URL", "").strip()

# Scopes para Sheets y Drive
_GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]

_gs_client = None
_gs_sheet = None

def _init_gs_client():
    """
    Inicializa el cliente de Google Sheets si hay credenciales disponibles.
    No lanza excepción hacia fuera; si falla, deja todo en None y tu app sigue normal.
    """
    global _gs_client, _gs_sheet
    if _gs_client is not None and _gs_sheet is not None:
        return

    try:
        if not os.path.exists(GOOGLE_CREDENTIALS_FILE):
            print(f"[Sheets] No se encontró {GOOGLE_CREDENTIALS_FILE}. Integración desactivada.")
            return

        creds = Credentials.from_service_account_file(GOOGLE_CREDENTIALS_FILE, scopes=_GOOGLE_SCOPES)
        _gs_client = gspread.authorize(creds)
        # Abre por ID para ser exactos
        ss = _gs_client.open_by_key(GOOGLE_SHEET_ID)
        try:
            _gs_sheet = ss.worksheet(GOOGLE_SHEET_WORKSHEET)
        except gspread.exceptions.WorksheetNotFound:
            # Si no existe la pestaña, usa la primera
            _gs_sheet = ss.sheet1
            print(f"[Sheets] Worksheet '{GOOGLE_SHEET_WORKSHEET}' no existe. Usando '{_gs_sheet.title}'.")
        print("[Sheets] Integración lista.")
    except Exception as e:
        print("[Sheets] No se pudo inicializar:", e)
        traceback.print_exc()

def _append_to_sheet(order: dict):
    """
    Inserta una fila en el Google Sheet con los campos del pedido.
    No levanta excepciones hacia arriba.
    """
    try:
        _init_gs_client()
        if _gs_sheet is None:
            return
        # Define el orden/encabezados que quieras
        # Puedes preparar headers en la fila 1 del Sheet: TS | ID | ITEM | QTY | NOTES | PRICE
        row = [
            order.get("ts", ""),
            order.get("id", ""),
            order.get("item", ""),
            order.get("quantity", ""),
            order.get("notes", ""),
            order.get("price", ""),
        ]
        _gs_sheet.append_row(row, value_input_option="USER_ENTERED")
        print("[Sheets] Fila añadida:", row)
    except Exception as e:
        print("[Sheets] Error al escribir:", e)
        traceback.print_exc()

def _post_to_gas(order: dict):
    """
    Envía el pedido como JSON a tu Apps Script (si configuraste GAS_WEBAPP_URL).
    No levanta excepciones hacia arriba.
    """
    try:
        if not GAS_WEBAPP_URL:
            return
        resp = requests.post(GAS_WEBAPP_URL, json=order, timeout=10)
        print("[GAS] Status:", resp.status_code, "Body:", resp.text[:200])
    except Exception as e:
        print("[GAS] Error al enviar:", e)
        traceback.print_exc()

def _fanout_integrations(order: dict):
    """
    Ejecuta integraciones en segundo plano para no bloquear la respuesta HTTP.
    """
    _append_to_sheet(order)
    _post_to_gas(order)

# ------------------------------
#  Persistencia local existente
# ------------------------------
def _load():
    global _pending
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                _pending = json.load(f)
        except Exception as e:
            print("No se pudo cargar pending.json:", e)
            _pending = []
    else:
        _pending = []

def _save():
    try:
        with open(DATA_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(_pending, f, ensure_ascii=False, indent=2, default=str)
        os.replace(DATA_FILE + ".tmp", DATA_FILE)
    except Exception as e:
        print("Error guardando pending.json:", e)

# carga inicial (si quieres sin persistencia, comenta _load())
_load()

# ------------------------------
#  Rutas existentes (sin cambios)
# ------------------------------
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/meseros")
def meseros():
    return render_template("meseros.html")

# Obtener la cola de pedidos (FIFO)
@app.route("/api/pending", methods=["GET"])
def get_pending():
    with _lock:
        return jsonify({"ok": True, "orders": _pending})

# Crear nuevo pedido (desde index)
@app.route("/api/pending", methods=["POST"])
def create_pending():
    data = request.get_json(force=True)
    item = (data.get("item") or "").strip()
    try:
        quantity = int(data.get("quantity") or 1)
    except Exception:
        quantity = 1
    notes = (data.get("notes") or "").strip()
    price = data.get("price") or ""
    if not item:
        return jsonify({"ok": False, "error": "Falta item"}), 400
    if quantity <= 0:
        return jsonify({"ok": False, "error": "Cantidad inválida"}), 400

    order = {
        "id": uuid.uuid4().hex[:8],
        "ts": datetime.now().isoformat(sep=" "),
        "item": item,
        "quantity": quantity,
        "notes": notes,
        "price": price
    }
    with _lock:
        _pending.append(order)
        _save()

    # ---- [NUEVO] Disparar integraciones en background (no bloquea la API) ----
    threading.Thread(target=_fanout_integrations, args=(order,), daemon=True).start()

    return jsonify({"ok": True, "order": order}), 201

# Marcar entregado (elimina de la cola)
@app.route("/api/pending/<order_id>/delivered", methods=["POST"])
def deliver(order_id):
    with _lock:
        idx = next((i for i,o in enumerate(_pending) if o["id"]==order_id), None)
        if idx is None:
            return jsonify({"ok": False, "error": "ID no encontrado"}), 404
        _pending.pop(idx)
        _save()
    return jsonify({"ok": True, "id": order_id})

if __name__ == "__main__":
    # Inicializa cliente de Sheets de forma perezosa (intentará al primer insert también)
    # _init_gs_client()
    app.run(host="0.0.0.0", port=5000, debug=True)