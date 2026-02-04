import pandas as pd
import unicodedata
import csv
import re

INPUT = "Confianza_Servidores.csv"   # <-- pon aquí el nombre exacto de tu archivo

def norm_col(s: str) -> str:
    """Normaliza nombres de columnas (quita tildes, espacios raros, mayúsculas)."""
    s = str(s).strip().upper()
    s = "".join(
        c for c in unicodedata.normalize("NFD", s)
        if unicodedata.category(c) != "Mn"
    )
    s = re.sub(r"\s+", " ", s)
    return s

def read_csv_smart(path: str) -> pd.DataFrame:
    """
    Lee CSV de Excel aunque venga con ; o , y distintas codificaciones.
    También tolera celdas con saltos de línea (entre comillas).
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
                    quotechar='"',
                    quoting=csv.QUOTE_MINIMAL,
                    keep_default_na=False
                )

                # Si salió 1 sola columna rara tipo ';;;;;;;' no sirve
                if len(df.columns) == 1 and ((";" in str(df.columns[0])) or ("," in str(df.columns[0]))):
                    continue

                return df
            except Exception as e:
                last_err = e
                continue

    raise RuntimeError(f"No se pudo leer el CSV. Último error: {last_err}")

df = read_csv_smart(INPUT)

# Limpia nombres de columnas
df.columns = [c.strip() for c in df.columns]
colmap = {norm_col(c): c for c in df.columns}

def pick(*options):
    for opt in options:
        if opt in colmap:
            return colmap[opt]
    return None

host_col = pick("HOST")
ip_col = pick("IP")
entorno_col = pick("ENTORNO")

# Encuentra la columna de confianzas (tenga el nombre que tenga, mientras contenga "CONFIANZA")
conf_col = None
for k, original in colmap.items():
    if "CONFIANZA" in k:
        conf_col = original
        break

if not host_col or not ip_col or not conf_col:
    print("Columnas detectadas:", list(df.columns))
    raise KeyError("No encontré HOST / IP / CONFIANZAS. Revisa cómo quedaron en el CSV.")

# ---------------------------
# Construir NODES y EDGES para Gephi
# ---------------------------
nodes = {}
edges_rows = []

def add_node(host, ip="", entorno=""):
    host = str(host).strip()
    if not host or host.lower() == "n/a":
        return
    if host not in nodes:
        nodes[host] = {"Id": host, "Label": host, "IP": ip, "Entorno": entorno}

def clean_value(x):
    x = str(x).strip()
    if x.lower() in ["nan", "none", "n/a", ""]:
        return "n/a"
    return x

def parse_conf_cell(text: str):
    """
    Convierte una celda multilínea de confianzas en registros.
    Formato esperado por línea (según tu archivo):
      user_origen | host_origen | ip_origen || user_destino | host_destino | ip_destino | sentido
    """
    if text is None:
        return []

    text = str(text)
    if text.strip() == "":
        return []

    lines = text.splitlines()
    out = []

    for line in lines:
        line = line.strip()
        if not line:
            continue

        # Ignora la línea de encabezado dentro de la celda
        u = line.upper()
        if ("USER ORIGEN" in u) and ("HOSTS ORIGEN" in u) and ("SENTIDO" in u):
            continue

        # Normaliza separador doble: " | | " etc
        line = re.sub(r"\s*\|\s*", "|", line)       # quita espacios alrededor de |
        line = re.sub(r"\|\|+", "||", line)         # deja exactamente ||

        # Separa ORIGEN y DESTINO por "||"
        parts = line.split("||")
        if len(parts) != 2:
            # si alguna línea viene rara, la saltamos
            continue

        left = [t.strip() for t in parts[0].split("|") if t.strip() != ""]
        right = [t.strip() for t in parts[1].split("|") if t.strip() != ""]

        if len(left) < 3 or len(right) < 4:
            continue

        uo, ho, ipo = left[:3]
        ud, hd, ipd, sentido = right[:4]

        out.append((
            clean_value(uo),
            clean_value(ho),
            clean_value(ipo),
            clean_value(ud),
            clean_value(hd),
            clean_value(ipd),
            clean_value(sentido).upper()
        ))

    return out

for _, row in df.iterrows():
    host_row = clean_value(row[host_col])
    ip_row = clean_value(row[ip_col])
    entorno = clean_value(row[entorno_col]) if entorno_col else ""

    # Nodo del host principal de esa fila
    add_node(host_row, ip_row, entorno)

    conf_text = row[conf_col]
    parsed = parse_conf_cell(conf_text)

    for (uo, ho, ipo, ud, hd, ipd, sentido) in parsed:
        # Asegura nodos
        add_node(ho, ipo, entorno)
        add_node(hd, ipd, entorno)

        # Arista real: HOST_ORIGEN -> HOST_DESTINO
        edges_rows.append({
            "Source": ho,
            "Target": hd,
            "UserOrigen": uo,
            "UserDestino": ud,
            "Sentido": sentido,
            "Entorno": entorno
        })

nodes_df = pd.DataFrame(nodes.values())
edges_df = pd.DataFrame(edges_rows)

nodes_df.to_csv("nodes.csv", index=False, encoding="utf-8-sig")
edges_df.to_csv("edges.csv", index=False, encoding="utf-8-sig")

print("OK ✅ Generados: nodes.csv y edges.csv")
print(f"Nodos: {len(nodes_df)} | Relaciones: {len(edges_df)}")
print("Siguiente paso: importar edges.csv y nodes.csv en Gephi.")
