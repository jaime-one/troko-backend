"""
Lectura del catálogo de productos desde Google Sheets.

Autenticación con `google.auth.default()`:
  - En local  → toma la cuenta de servicio vía GOOGLE_APPLICATION_CREDENTIALS (llave JSON).
  - En Cloud Run → toma la cuenta de servicio adjunta (sin llave).
El mismo código corre en ambos entornos.
"""

import os
import time
import logging

import google.auth
import google_auth_httplib2
import httplib2
from googleapiclient.discovery import build

logger = logging.getLogger(__name__)

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets.readonly"]

SHEET_ID = os.getenv("GOOGLE_SHEET_ID", "14yF2rXVaXRG2KKQQNCogHzXck2s3IXPWbx2xeAc9B6Y")
SHEET_RANGE = os.getenv("GOOGLE_SHEET_RANGE", "A:H")
GCS_BUCKET = os.getenv("GCS_BUCKET", "troko-content")

# Timeout (s) de cada llamada HTTP a Google. Sin esto, una conexión colgada
# podía dejar la request esperando 60 s.
HTTP_TIMEOUT = int(os.getenv("SHEETS_HTTP_TIMEOUT", "10"))
# Intentos totales al leer la Sheet y pausas entre ellos (s).
_MAX_INTENTOS = 4
_PAUSAS = [0.5, 1, 2]

_service = None


def _get_service():
    """Crea (una vez) el cliente de la API de Sheets."""
    global _service
    if _service is None:
        creds, _ = google.auth.default(scopes=_SCOPES)
        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=HTTP_TIMEOUT)
        )
        _service = build("sheets", "v4", http=http, cache_discovery=False)
    return _service


def _reset_service():
    """Descarta cliente y credenciales para que el próximo intento parta de cero."""
    global _service
    _service = None


def _leer_filas():
    """
    Lee las filas crudas de la Sheet, reintentando ante fallas transitorias.

    Se observaron en Cloud Run, sobre todo justo al arrancar una instancia nueva:
      - RefreshError "service account info is missing 'email' field" (el
        metadata server aún no entrega la credencial).
      - BrokenPipe / SSLError / timeout por una conexión vieja que se cortó
        mientras la instancia estaba inactiva.
    En cada fallo se recrea el cliente (credencial + conexión nuevas).
    """
    for intento in range(1, _MAX_INTENTOS + 1):
        try:
            resp = (
                _get_service()
                .spreadsheets()
                .values()
                .get(spreadsheetId=SHEET_ID, range=SHEET_RANGE)
                .execute(num_retries=2)  # reintenta 429/5xx de la API de Sheets
            )
            return resp.get("values", [])
        except Exception as e:
            _reset_service()
            if intento == _MAX_INTENTOS:
                raise
            pausa = _PAUSAS[intento - 1]
            logger.warning(
                "Lectura de Sheet falló (intento %d/%d): %s: %s → reintento en %.1fs",
                intento, _MAX_INTENTOS, type(e).__name__, e, pausa,
            )
            time.sleep(pausa)


def _to_int(value, default=0):
    try:
        return int(str(value).strip())
    except (ValueError, AttributeError):
        return default


def _redondear_990(monto):
    """
    Deja los últimos 3 dígitos en 990 dentro del mismo millar.
    Ej: 23543 → 23990, 23995 → 23990, 750 → 990.
    """
    return (monto // 1000) * 1000 + 990


def _normalize_carpeta(imagen_url):
    """
    La hoja guarda 'troko-content/imagenes-pagina-web/<producto>'.
    El frontend lista imágenes con un prefijo relativo al bucket, así que
    le quitamos el nombre del bucket y los slashes sobrantes.
    """
    path = (imagen_url or "").strip().strip("/")
    bucket_prefix = f"{GCS_BUCKET}/"
    if path.startswith(bucket_prefix):
        path = path[len(bucket_prefix):]
    return path


def fetch_products():
    """Devuelve la lista de productos como dicts tipados, leídos de la Sheet."""
    rows = _leer_filas()
    if not rows:
        return []

    headers = [h.strip() for h in rows[0]]
    products = []
    for row in rows[1:]:
        if not row or not row[0].strip():  # salta filas sin id
            continue
        # rellena columnas faltantes para que el zip no se corte
        padded = row + [""] * (len(headers) - len(row))
        data = dict(zip(headers, padded))
        precio = _to_int(data.get("precio"))
        descuento = _to_int(data.get("descuento"))
        stock = _to_int(data.get("stock"))
        products.append(
            {
                "id": data.get("id", "").strip(),
                "nombre": data.get("nombre", "").strip(),
                "precio": precio,
                "descuento": descuento,
                # Precio final calculado en el servidor (regla de negocio): el
                # frontend nunca debe recalcular precio/stock por seguridad.
                # Se aplica el descuento y luego se redondea a X990.
                "precioFinal": _redondear_990(
                    precio - round(precio * descuento / 100)
                ),
                "descripcion": data.get("descripcion", "").strip(),
                "categoria": data.get("categoria", "").strip(),
                "stock": stock,
                "agotado": stock <= 0,
                "carpeta": _normalize_carpeta(data.get("imagenUrl")),
            }
        )
    return products
