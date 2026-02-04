from flask import Flask, render_template, jsonify, request
import pandas as pd
import unicodedata
import csv
import re

app = Flask(__name__)

INPUT_DEFAULT = "Confianza_Servidores.csv"

# ---------------- Helpers ----------------
def norm_text(s: str) -> str:
    s = str(s).strip()
    s = "".join(
        c for c in unicodedata.normalize("NFD", s)
        if unicodedata.category(c) != "Mn"
    )
    s = re.sub(r"\s+", " ", s)
    return s.upper()

def clean_value(x):
    x = str(x).strip()
    if x.lower() in ["nan", "none", "n/a", ""]:
        return "n/a"
    return x

# ---- Bloqueos ----
def is_blocked_host(host: str) -> bool:
    """Hosts que NO deben mostrarse."""
    if not host:
        return False
    return "kevinmorales" in host.lower()

def is_blocked_user(user: str) -> bool:
    """Usuarios que NO deben mostrarse."""
    if not user:
        return False
    u = str(user).strip().lower()
    return "kevinmorales" in u

# ---- Host normalization + alias ----
def canonical_host_basic(raw: str) -> str:
    """
    Extrae un hostname "usable" desde un texto, SIN aplicar alias.
    - Si encuentra un FQDN, devuelve ese.
    - Si no, toma el primer token host-like.
    - Si no hay nada usable, devuelve n/a.
    """
    s = clean_value(raw)
    if s == "n/a":
        return "n/a"
    s = str(s).strip()

    # 1) Buscar FQDN dentro del texto
    m = re.search(r"\b[a-zA-Z0-9][a-zA-Z0-9.-]*\.[a-zA-Z]{2,}\b", s)
    if m:
        return m.group(0).lower()

    # 2) Tomar primer token host-like
    token = s.split()[0].strip()
    token = re.sub(r"[^\w\.-]", "", token)

    if token and len(token) >= 2 and re.search(r"[a-zA-Z0-9]", token):
        if token.lower() in ["server", "chassis"]:
            return "n/a"
        return token.lower()

    return "n/a"

def build_alias_map_from_inventory(hosts_full: list[str]) -> dict:
    """
    Crea un mapa shortname -> fqdn a partir de hosts de la columna A.
    Solo mapea si el shortname es único (evita ambigüedad).
    """
    candidates = {}
    for h in hosts_full:
        if not h or h == "n/a":
            continue
        if "." in h:
            short = h.split(".")[0].lower()
            candidates.setdefault(short, set()).add(h.lower())

    alias = {}
    for short, fqdn_set in candidates.items():
        if len(fqdn_set) == 1:
            alias[short] = next(iter(fqdn_set))
    return alias

def resolve_host(raw: str, alias_map: dict) -> str:
    """
    Normaliza host y aplica alias:
    - si viene 'sgr-compras' y en inventario existe 'sgr-compras.tia.com.ec'
      lo convierte al FQDN.
    """
    h = canonical_host_basic(raw)
    if h == "n/a":
        return "n/a"

    # si es shortname (sin .) y hay alias -> usar fqdn
    if "." not in h:
        mapped = alias_map.get(h.lower())
        if mapped:
            return mapped

    return h.lower()

# ---- CSV reader ----
def read_csv_smart_noheader(path: str) -> pd.DataFrame:
    """
    Lee CSV de Excel aunque venga con ; o , y distintas codificaciones.
    Tolera saltos de línea dentro de celdas si están entre comillas.
    """
    encodings = ["utf-8-sig", "latin1", "cp1252"]
    seps = [";", ",", "\t"]
    last_err = None

    for enc in encodings:
        for sep in seps:
            try:
                df = pd.read_csv(
                    path,
                    encoding=enc,
                    sep=sep,
                    engine="python",
                    header=None,
                    quotechar='"',
                    quoting=csv.QUOTE_MINIMAL,
                    keep_default_na=False
                )
                if df.shape[1] < 3:
                    continue
                return df
            except Exception as e:
                last_err = e
                continue

    raise RuntimeError(f"No se pudo leer el CSV. Último error: {last_err}")

def detect_header_row(df_raw: pd.DataFrame, max_rows=80) -> int:
    """
    Encuentra la fila donde están los encabezados reales (HOST, IP, CONFIANZA...)
    """
    for i in range(min(max_rows, len(df_raw))):
        row = df_raw.iloc[i].tolist()
        row_norm = [norm_text(c) for c in row]
        has_host = any(c == "HOST" for c in row_norm)
        has_ip = any(c == "IP" for c in row_norm)
        has_conf = any("CONFIANZA" in c for c in row_norm)
        if has_host and has_ip and has_conf:
            return i
    return -1

# ---- Parse conf cell ----
def parse_conf_cell(text: str):
    """
    Línea esperada:
      user_origen | host_origen | ip_origen || user_destino | host_destino | ip_destino | sentido
    """
    if text is None:
        return []
    text = str(text)
    if text.strip() == "":
        return []

    out = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue

        u = norm_text(line)
        # Ignora encabezado interno dentro de la celda
        if ("USER ORIGEN" in u) and ("HOSTS ORIGEN" in u) and ("SENTIDO" in u):
            continue

        # Normaliza separadores
        line = re.sub(r"\s*\|\s*", "|", line)
        line = re.sub(r"\|\|+", "||", line)

        parts = line.split("||")
        if len(parts) != 2:
            continue

        left = [t.strip() for t in parts[0].split("|") if t.strip()]
        right = [t.strip() for t in parts[1].split("|") if t.strip()]

        if len(left) < 3 or len(right) < 4:
            continue

        uo, ho, ipo = left[:3]
        ud, hd, ipd, sentido = right[:4]

        out.append((
            clean_value(uo), clean_value(ho), clean_value(ipo),
            clean_value(ud), clean_value(hd), clean_value(ipd),
            clean_value(sentido).upper()
        ))
    return out

# ---- Build graph ----
def build_graph(path: str):
    df_raw = read_csv_smart_noheader(path)
    hdr_idx = detect_header_row(df_raw)

    if hdr_idx == -1:
        raise KeyError("No detecté encabezados (HOST/IP/CONFIANZA). Revisa el CSV.")

    header = df_raw.iloc[hdr_idx].tolist()
    df = df_raw.iloc[hdr_idx + 1:].copy()
    df.columns = [str(c).strip() for c in header]
    df = df.loc[:, [c for c in df.columns if str(c).strip() != ""]]

    colmap = {norm_text(c): c for c in df.columns}

    def pick(*options):
        for opt in options:
            if opt in colmap:
                return colmap[opt]
        return None

    # ✅ HOST SIEMPRE desde columna A
    host_col = df.columns[0]

    ip_col = pick("IP")
    entorno_col = pick("ENTORNO")

    conf_col = None
    for k, original in colmap.items():
        if "CONFIANZA" in k:
            conf_col = original
            break
    if not conf_col:
        raise KeyError(f"No encontré columna de CONFIANZAS. Columnas: {list(df.columns)}")

    # 1) hosts inventario desde col A
    inventory_hosts_raw = []
    for _, row in df.iterrows():
        h = canonical_host_basic(row.get(host_col, ""))
        if h != "n/a" and not is_blocked_host(h):
            inventory_hosts_raw.append(h.lower())

    # 2) alias map short->fqdn
    alias_map = build_alias_map_from_inventory(inventory_hosts_raw)

    nodes = {}          # id -> node
    edges = []
    edge_seen = set()   # dedupe

    def add_node(host, ip="n/a", entorno="n/a", inventory=False):
        host = resolve_host(host, alias_map)
        if host == "n/a" or is_blocked_host(host):
            return

        ip = clean_value(ip)
        entorno = clean_value(entorno)

        if host in nodes:
            if nodes[host]["ip"] == "n/a" and ip != "n/a":
                nodes[host]["ip"] = ip
            if nodes[host]["entorno"] == "n/a" and entorno != "n/a":
                nodes[host]["entorno"] = entorno
            if inventory:
                nodes[host]["is_inventory"] = True
        else:
            nodes[host] = {
                "id": host,
                "label": host,
                "ip": ip,
                "entorno": entorno,
                "is_inventory": bool(inventory)
            }

    # 3) Nodos inventario (col A) marcados is_inventory=True
    for _, row in df.iterrows():
        host_row = resolve_host(row.get(host_col, ""), alias_map)
        if host_row == "n/a" or is_blocked_host(host_row):
            continue

        ip_row = clean_value(row.get(ip_col, "n/a")) if ip_col else "n/a"
        entorno = clean_value(row.get(entorno_col, "")) if entorno_col else "n/a"
        add_node(host_row, ip_row, entorno, inventory=True)

    # 4) Relaciones
    for _, row in df.iterrows():
        entorno = clean_value(row.get(entorno_col, "")) if entorno_col else "n/a"
        conf_text = row.get(conf_col, "")
        parsed = parse_conf_cell(conf_text)

        for (uo, ho, ipo, ud, hd, ipd, sentido) in parsed:
            ho2 = resolve_host(ho, alias_map)
            hd2 = resolve_host(hd, alias_map)

            if ho2 == "n/a" or hd2 == "n/a":
                continue
            if is_blocked_host(ho2) or is_blocked_host(hd2):
                continue

            uo2 = clean_value(uo)
            ud2 = clean_value(ud)

            # ✅ Bloquear usuario kevinmorales (entra/sale)
            if is_blocked_user(uo2) or is_blocked_user(ud2):
                continue

            ipo2 = clean_value(ipo)
            ipd2 = clean_value(ipd)
            sentido2 = clean_value(sentido).upper()
            entorno2 = clean_value(entorno)

            # nodos de relaciones (pueden no estar en inventario)
            add_node(ho2, ipo2, entorno2, inventory=nodes.get(ho2, {}).get("is_inventory", False))
            add_node(hd2, ipd2, entorno2, inventory=nodes.get(hd2, {}).get("is_inventory", False))

            key = (ho2, hd2, uo2, ud2, ipo2, ipd2, sentido2, entorno2)
            if key in edge_seen:
                continue
            edge_seen.add(key)

            edges.append({
                "from": ho2,
                "to": hd2,
                "sentido": sentido2,
                "entorno": entorno2,
                "user_origen": uo2,
                "user_destino": ud2,
                "ip_origen": ipo2,
                "ip_destino": ipd2
            })

    return list(nodes.values()), edges

# ---------------- Routes ----------------
@app.route("/")
def index():
    return render_template("index.html")

@app.route("/api/graph")
def api_graph():
    path = request.args.get("path", INPUT_DEFAULT)
    nodes, edges = build_graph(path)
    return jsonify({"nodes": nodes, "edges": edges})

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
