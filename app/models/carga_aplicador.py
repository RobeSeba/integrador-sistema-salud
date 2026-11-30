"""Aplica un CSV/XLSX subido a su tabla destino (afiliados, atenciones, capacidad).

Flujo: leer archivo -> normalizar columnas -> validar filas -> insertar en una
sola transaccion. Devuelve (insertadas, rechazadas, mensaje).
"""

import re
import unicodedata

import pandas as pd

from ..database.bd import conexion

# tabla -> (columnas obligatorias, columnas texto, columnas que usan FK)
CONFIG = {
    "FACT_AFILIADOS_SIS": {"tabla": "fact_afiliados_sis", "fk": False},
    "FACT_ATENCIONES": {"tabla": "fact_atenciones", "fk": False},
    "FACT_CAPACIDAD_DIARIA": {"tabla": "fact_capacidad_diaria", "fk": True},
}
OBLIGATORIAS = ["codigo_ipress", "fecha_corte"]
TEXTO = {"ubigeo", "region", "provincia", "distrito", "nivel_eess", "nivel_alerta"}
LOTE = 5000


class ErrorCarga(ValueError):
    """Error de validacion del archivo (se muestra al usuario)."""


def _norm(nombre):
    t = unicodedata.normalize("NFKD", str(nombre)).encode("ascii", "ignore").decode()
    return "_".join(t.strip().lower().replace("-", " ").split())


def _con_encabezado(crudo):
    """Busca (en las primeras 15 filas) la fila que tiene los encabezados."""
    for i in range(min(15, len(crudo))):
        nombres = [_norm(c) for c in crudo.iloc[i].tolist()]
        if all(o in nombres for o in OBLIGATORIAS):
            df = crudo.iloc[i + 1:].copy()
            df.columns = nombres
            return df.reset_index(drop=True)
    # No se encontro: se usa la primera fila para poder informar que columnas hay
    if len(crudo) == 0:
        return crudo
    df = crudo.iloc[1:].copy()
    df.columns = [_norm(c) for c in crudo.iloc[0].tolist()]
    return df.reset_index(drop=True)


def _leer_csv(ruta):
    for enc in ("utf-8-sig", "latin-1"):
        try:
            with open(ruta, encoding=enc) as fh:
                lineas = [l for l in fh.read().splitlines() if l.strip()]
            break
        except UnicodeDecodeError:
            continue
    if not lineas:
        return pd.DataFrame()
    muestra = lineas[: min(15, len(lineas))]
    sep = max([",", ";", "\t", "|"], key=lambda d: sum(l.count(d) for l in muestra))
    import io
    return pd.read_csv(io.StringIO("\n".join(lineas)), header=None, sep=sep,
                       dtype=object, engine="python")


def leer_archivo(ruta):
    ext = ruta.rsplit(".", 1)[-1].lower()
    if ext in ("xlsx", "xls"):
        crudo = pd.read_excel(ruta, header=None, dtype=object)
    else:
        crudo = _leer_csv(ruta)
    crudo = crudo.dropna(how="all").reset_index(drop=True)
    return _con_encabezado(crudo)


def preparar(df, columnas_tabla):
    """Valida y limpia. Devuelve (df_valido, n_rechazadas, columnas_ignoradas)."""
    faltan = [c for c in OBLIGATORIAS if c not in df.columns]
    if faltan:
        raise ErrorCarga(
            "Faltan columnas obligatorias: " + ", ".join(faltan)
            + ". Columnas encontradas en el archivo: "
            + (", ".join(str(c) for c in list(df.columns)[:8]) or "ninguna")
        )
    usables = [c for c in df.columns if c in columnas_tabla]
    ignoradas = [c for c in df.columns if c not in columnas_tabla]
    df = df[usables].copy()
    total = len(df)

    df["codigo_ipress"] = pd.to_numeric(df["codigo_ipress"].map(_limpiar_numero), errors="coerce")
    fechas = pd.to_datetime(df["fecha_corte"], errors="coerce", format="mixed", dayfirst=False)
    df["fecha_corte"] = fechas.dt.date
    df = df[df["codigo_ipress"].notna() & fechas.notna()].copy()
    df["codigo_ipress"] = df["codigo_ipress"].astype("int64")

    for c in df.columns:
        if c in ("codigo_ipress", "fecha_corte"):
            continue
        if c in TEXTO:
            df[c] = df[c].astype("string").str.strip()
        else:
            df[c] = pd.to_numeric(df[c].map(_limpiar_numero), errors="coerce")
    df = df.drop_duplicates(subset=OBLIGATORIAS, keep="last")
    return df, total - len(df), ignoradas


def _limpiar_numero(v):
    """'1,200' -> 1200 ; '12,5' -> 12.5 ; ' 300 ' -> 300 (Excel/CSV con formato)."""
    if isinstance(v, str):
        t = v.strip().replace(" ", "")
        if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", t):
            t = t.replace(",", "")
        else:
            t = t.replace(",", ".")
        return t
    return v


def _a_python(v):
    if v is None or v is pd.NA or (isinstance(v, float) and v != v):
        return None
    if hasattr(v, "item"):
        v = v.item()
    if isinstance(v, float) and v.is_integer():
        return int(v)  # 500.0 -> 500 (columnas INT/BIGINT)
    return v


def aplicar(clave_tabla, ruta, modo="INCREMENTAL"):
    cfg = CONFIG.get(clave_tabla)
    if not cfg:
        raise ErrorCarga(f"Tabla no soportada: {clave_tabla}")
    tabla = cfg["tabla"]

    df = leer_archivo(ruta)
    if df.empty:
        raise ErrorCarga("El archivo no tiene filas.")

    with conexion() as conn:
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT c.name FROM sys.columns c WHERE c.object_id = OBJECT_ID(?) "
                "AND c.is_identity = 0 AND c.is_computed = 0", f"dbo.{tabla}")
            columnas_tabla = {r[0] for r in cur.fetchall()}
            df, rechazadas, ignoradas = preparar(df, columnas_tabla)

            if cfg["fk"] and not df.empty:  # capacidad: respeta las llaves foraneas
                cur.execute("SELECT codigo_ipress FROM dbo.dim_ipress")
                ok_ip = {r[0] for r in cur.fetchall()}
                cur.execute("SELECT fecha FROM dbo.dim_tiempo")
                ok_fe = {r[0] for r in cur.fetchall()}
                valido = df["codigo_ipress"].isin(ok_ip) & df["fecha_corte"].isin(ok_fe)
                rechazadas += int((~valido).sum())
                df = df[valido]

            if df.empty:
                raise ErrorCarga("Ninguna fila paso la validacion.")

            # Claves ya existentes
            cur.execute(f"SELECT codigo_ipress, fecha_corte FROM dbo.{tabla}")
            existentes = {(r[0], r[1]) for r in cur.fetchall()}
            claves = list(zip(df["codigo_ipress"], df["fecha_corte"]))
            if modo == "SOBRESCRIBIR":
                borrar = [k for k in claves if k in existentes]
                cur.fast_executemany = True
                if borrar:
                    cur.executemany(
                        f"DELETE FROM dbo.{tabla} WHERE codigo_ipress = ? AND fecha_corte = ?",
                        [(int(a), b) for a, b in borrar])
            else:  # INCREMENTAL: no duplica lo que ya esta
                nuevo = [k not in existentes for k in claves]
                rechazadas += nuevo.count(False)
                df = df[nuevo]
                if df.empty:
                    raise ErrorCarga("Todas las filas ya existian en la tabla.")

            cols = list(df.columns)
            sql = (f"INSERT INTO dbo.{tabla} (" + ", ".join(cols) + ") VALUES ("
                   + ", ".join("?" * len(cols)) + ")")
            filas = [tuple(_a_python(v) for v in fila) for fila in df.itertuples(index=False, name=None)]
            cur.fast_executemany = True
            for i in range(0, len(filas), LOTE):
                cur.executemany(sql, filas[i:i + LOTE])
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    msg = f"{len(filas)} filas cargadas en {tabla}; {rechazadas} rechazadas."
    if ignoradas:
        msg += " Columnas ignoradas: " + ", ".join(ignoradas[:10]) + "."
    return len(filas), rechazadas, msg
