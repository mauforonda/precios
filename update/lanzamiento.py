#!/usr/bin/env python3
"""Empaqueta cortes trimestrales en Parquet y los publica en Zenodo.

Uso:
    python update/lanzamiento.py empaquetar --version 2026-Q3 --hasta 2026-09-30 --salida dist
    ZENODO_TOKEN=... python update/lanzamiento.py publicar-zenodo --version 2026-Q3 --fecha 2026-09-30 --entrada dist
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from pathlib import Path

import duckdb
import requests

RAIZ = Path(__file__).resolve().parent.parent
TIENDAS_ESTANDAR = ["farmacorp", "multicenter", "fidalga", "icnorte"]
CIUDADES_HIPERMAXI = ["la_paz", "cochabamba", "santa_cruz"]


def sha256_archivo(ruta: Path) -> str:
    h = hashlib.sha256()
    with ruta.open("rb") as f:
        for bloque in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloque)
    return h.hexdigest()


def formato_mb(n_bytes: int) -> str:
    return f"{n_bytes / (1024 * 1024):.1f} MB"


def exportar_parquet(con: duckdb.DuckDBPyConnection, consulta: str, destino: Path) -> dict:
    destino.parent.mkdir(parents=True, exist_ok=True)
    con.execute(
        f"COPY ({consulta}) TO '{destino.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)"
    )
    cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{destino.as_posix()}')").fetchall()]
    col_fecha = "fecha" if "fecha" in cols else "time"
    filas, desde, hasta = con.execute(
        f"SELECT count(*), min({col_fecha})::VARCHAR, max({col_fecha})::VARCHAR "
        f"FROM read_parquet('{destino.as_posix()}')"
    ).fetchone()
    return {
        "archivo": destino.name,
        "filas": int(filas),
        "desde": desde or "",
        "hasta": hasta or "",
        "bytes": destino.stat().st_size,
    }


def cmd_empaquetar(args: argparse.Namespace) -> None:
    salida = Path(args.salida).resolve()
    if salida.exists():
        shutil.rmtree(salida)
    salida.mkdir(parents=True, exist_ok=True)

    hasta = args.hasta
    con = duckdb.connect()
    resumen_parquet: list[dict] = []

    # 1. Hipermaxi (unifica las 3 ciudades en un solo Parquet con columna `ciudad`)
    partes_hiper = []
    for ciudad in CIUDADES_HIPERMAXI:
        patron = (RAIZ / "data" / "hipermaxi" / ciudad / "*.csv").as_posix()
        partes_hiper.append(
            f"""
            SELECT
                '{ciudad}' AS ciudad,
                try_cast(fecha AS TIMESTAMP)::DATE AS fecha,
                id_producto,
                precio,
                oferta
            FROM read_csv('{patron}', auto_detect=true, union_by_name=true, types={{'fecha': 'VARCHAR'}})
            WHERE try_cast(fecha AS TIMESTAMP)::DATE <= DATE '{hasta}'
            """
        )
    sql_hiper = " UNION ALL ".join(partes_hiper) + " ORDER BY ciudad, fecha, id_producto"
    resumen_parquet.append(
        exportar_parquet(con, sql_hiper, salida / "hipermaxi_precios.parquet")
    )

    # 2. Tiendas con esquema estándar (fecha, id_producto, precio)
    for tienda in TIENDAS_ESTANDAR:
        patron = (RAIZ / "data" / tienda / "precios" / "*.csv").as_posix()
        sql = f"""
            SELECT
                try_cast(fecha AS TIMESTAMP)::DATE AS fecha,
                id_producto,
                precio
            FROM read_csv('{patron}', auto_detect=true, union_by_name=true, types={{'fecha': 'VARCHAR'}})
            WHERE try_cast(fecha AS TIMESTAMP)::DATE <= DATE '{hasta}'
            ORDER BY fecha, id_producto
        """
        resumen_parquet.append(
            exportar_parquet(con, sql, salida / f"{tienda}_precios.parquet")
        )

    # 3. Ketal (histórico cerrado con esquema propio)
    patron_ketal = (RAIZ / "data" / "ketal" / "20*.csv").as_posix()
    sql_ketal = f"""
        SELECT
            try_cast(time AS TIMESTAMP)::DATE AS time,
            id,
            price,
            quantity
        FROM read_csv('{patron_ketal}', auto_detect=true, union_by_name=true, types={{'time': 'VARCHAR'}})
        WHERE try_cast(time AS TIMESTAMP)::DATE <= DATE '{hasta}'
        ORDER BY time, id
    """
    resumen_parquet.append(
        exportar_parquet(con, sql_ketal, salida / "ketal_precios.parquet")
    )

    # 4. Catálogos y metadatos por tienda
    copias = [
        ("data/hipermaxi/productos.csv", "hipermaxi_productos.csv"),
        ("data/hipermaxi/sucursales.csv", "hipermaxi_sucursales.csv"),
        ("data/hipermaxi/datapackage.json", "hipermaxi_datapackage.json"),
        ("data/farmacorp/productos.csv", "farmacorp_productos.csv"),
        ("data/farmacorp/datapackage.json", "farmacorp_datapackage.json"),
        ("data/multicenter/productos.csv", "multicenter_productos.csv"),
        ("data/multicenter/datapackage.json", "multicenter_datapackage.json"),
        ("data/fidalga/productos.csv", "fidalga_productos.csv"),
        ("data/fidalga/datapackage.json", "fidalga_datapackage.json"),
        ("data/icnorte/productos.csv", "icnorte_productos.csv"),
        ("data/icnorte/datapackage.json", "icnorte_datapackage.json"),
        ("data/ketal/productos.csv", "ketal_productos.csv"),
        ("data/ketal/datapackage.json", "ketal_datapackage.json"),
        ("cobertura.json", "cobertura.json"),
        ("readme.md", "readme.md"),
        ("LICENSE", "LICENSE"),
        ("CITATION.cff", "CITATION.cff"),
    ]
    for origen_rel, destino_nombre in copias:
        origen = RAIZ / origen_rel
        if origen.exists():
            shutil.copy2(origen, salida / destino_nombre)

    # 5. SHA256SUMS.txt
    archivos_paquete = sorted(p for p in salida.iterdir() if p.is_file())
    lineas_sha = [f"{sha256_archivo(p)}  {p.name}" for p in archivos_paquete]
    (salida / "SHA256SUMS.txt").write_text("\n".join(lineas_sha) + "\n", encoding="utf-8")

    # 6. Resumen y notas del release
    total_bytes = sum(p.stat().st_size for p in salida.iterdir() if p.is_file())
    total_filas = sum(r["filas"] for r in resumen_parquet)

    filas_md = [
        f"| `{r['archivo']}` | {r['filas']:,} | {r['desde']} a {r['hasta']} | {formato_mb(r['bytes'])} |"
        for r in resumen_parquet
    ]
    tabla_md = "\n".join(filas_md)

    notas = f"""Corte trimestral `{args.version}` (datos hasta `{hasta}`) del repositorio **Precios de productos en tiendas de Bolivia**, empaquetado en formato Parquet (compresión ZSTD) junto con catálogos (`*_productos.csv`) y metadatos (`*_datapackage.json`).

## Archivos de precios (Parquet)

| Archivo | Filas | Cobertura | Tamaño |
|---|---:|---|---:|
{tabla_md}

- **Total de filas de precios**: {total_filas:,}
- **Tamaño total del paquete**: {formato_mb(total_bytes)}
- **Verificación de integridad**: véase `SHA256SUMS.txt`.

## Lectura rápida con DuckDB

```sql
SELECT p.fecha, c.producto, p.precio, p.oferta
FROM 'hipermaxi_precios.parquet' p
JOIN 'hipermaxi_productos.csv' c USING (id_producto)
WHERE p.ciudad = 'la_paz'
LIMIT 10;
```

## Licencia y citación

- **Datos y documentación**: CC BY 4.0 (`LICENSE`).
- **Código**: MIT (`LICENSE`).
"""
    (salida / "release_notes.md").write_text(notas, encoding="utf-8")
    (salida / "resumen.json").write_text(
        json.dumps(
            {
                "version": args.version,
                "hasta": hasta,
                "total_filas": total_filas,
                "total_bytes": total_bytes,
                "parquet": resumen_parquet,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"Paquete generado en {salida}: {total_filas:,} filas, {formato_mb(total_bytes)}")
    for r in resumen_parquet:
        print(f"  - {r['archivo']}: {r['filas']:,} filas ({r['desde']}..{r['hasta']}), {formato_mb(r['bytes'])}")


def api_zenodo(
    sesion: requests.Session,
    metodo: str,
    url: str,
    **kwargs,
) -> dict:
    resp = sesion.request(metodo, url, timeout=300, **kwargs)
    if not resp.ok:
        raise RuntimeError(
            f"Zenodo API error {resp.status_code} en {metodo} {url}: {resp.text[:1000]}"
        )
    return resp.json() if resp.content else {}


def cmd_publicar_zenodo(args: argparse.Namespace) -> None:
    token = os.environ.get("ZENODO_TOKEN", "").strip()
    if not token:
        raise SystemExit("Falta la variable de entorno ZENODO_TOKEN")

    base = "https://sandbox.zenodo.org/api" if args.sandbox else "https://zenodo.org/api"
    entrada = Path(args.entrada).resolve()
    resumen = json.loads((entrada / "resumen.json").read_text(encoding="utf-8"))

    sesion = requests.Session()
    sesion.headers.update({"Authorization": f"Bearer {token}"})

    concept_id = (args.concept_id or os.environ.get("ZENODO_CONCEPT_ID") or "").strip()

    if concept_id:
        # Obtener la última versión publicada del Concept ID y crear nueva versión
        registro = api_zenodo(sesion, "GET", f"{base}/records/{concept_id}")
        latest_id = registro["id"]
        print(f"Creando nueva versión a partir del registro {latest_id} (concept {concept_id})...")
        creado = api_zenodo(
            sesion, "POST", f"{base}/deposit/depositions/{latest_id}/actions/newversion"
        )
        draft_url = creado["links"]["latest_draft"]
        deposito = api_zenodo(sesion, "GET", draft_url)
        # Eliminar archivos heredados de la versión anterior
        for archivo in deposito.get("files", []):
            api_zenodo(
                sesion,
                "DELETE",
                f"{base}/deposit/depositions/{deposito['id']}/files/{archivo['id']}",
            )
    else:
        print("Creando primer depósito en Zenodo...")
        deposito = api_zenodo(sesion, "POST", f"{base}/deposit/depositions", json={})

    draft_id = deposito["id"]
    bucket_url = deposito["links"]["bucket"]

    ignorar = {"resumen.json", "release_notes.md", "zenodo_result.json"}
    archivos_subir = sorted(
        p for p in entrada.iterdir() if p.is_file() and p.name not in ignorar
    )
    for ruta in archivos_subir:
        print(f"Subiendo {ruta.name} ({formato_mb(ruta.stat().st_size)})...")
        with ruta.open("rb") as f:
            api_zenodo(sesion, "PUT", f"{bucket_url}/{ruta.name}", data=f)

    lineas_html = "".join(
        f"<li><code>{r['archivo']}</code>: {r['filas']:,} filas ({r['desde']} a {r['hasta']})</li>"
        for r in resumen["parquet"]
    )
    descripcion = (
        f"<p>Corte trimestral <strong>{args.version}</strong> (datos hasta {args.fecha}) de "
        "<strong>Precios de productos en tiendas de Bolivia</strong>: serie histórica diaria de precios "
        "en tiendas en línea de Bolivia (Hipermaxi, Farmacorp, Multicenter, Fidalga, IC Norte y Ketal), "
        "empaquetada en formato Parquet (compresión ZSTD) junto con catálogos de productos y "
        "<code>datapackage.json</code> por tienda.</p>"
        f"<ul>{lineas_html}</ul>"
        "<p>Los archivos CSV mensuales y el código de recolección se mantienen en "
        '<a href="https://github.com/mauforonda/precios">github.com/mauforonda/precios</a>.</p>'
    )

    metadatos = {
        "metadata": {
            "title": "Precios de productos en tiendas de Bolivia",
            "upload_type": "dataset",
            "version": args.version,
            "publication_date": args.fecha,
            "description": descripcion,
            "creators": [{"name": "Foronda, Mauricio"}],
            "license": "cc-by-4.0",
            "language": "spa",
            "access_right": "open",
            "keywords": [
                "Bolivia",
                "precios",
                "inflación",
                "supermercados",
                "nowcasting",
                "IPC",
                "Hipermaxi",
                "Farmacorp",
                "Multicenter",
                "Fidalga",
                "prices",
                "inflation",
            ],
            "related_identifiers": [
                {
                    "identifier": "https://github.com/mauforonda/precios",
                    "relation": "isDerivedFrom",
                    "scheme": "url",
                }
            ],
        }
    }
    api_zenodo(sesion, "PUT", f"{base}/deposit/depositions/{draft_id}", json=metadatos)

    if args.solo_borrador:
        print(f"Borrador creado (sin publicar): id={draft_id}")
        return

    publicado = api_zenodo(
        sesion, "POST", f"{base}/deposit/depositions/{draft_id}/actions/publish"
    )
    resultado = {
        "id": publicado["id"],
        "doi": publicado["doi"],
        "conceptrecid": publicado.get("conceptrecid"),
        "conceptdoi": publicado.get("conceptdoi"),
        "record_url": publicado["links"].get("record_html", ""),
    }
    (entrada / "zenodo_result.json").write_text(
        json.dumps(resultado, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # Agregar el DOI real a release_notes.md para el GitHub Release
    notas_path = entrada / "release_notes.md"
    if notas_path.exists():
        notas = notas_path.read_text(encoding="utf-8")
        notas += (
            f"\n- **DOI de esta versión (`{args.version}`)**: "
            f"[`{resultado['doi']}`](https://doi.org/{resultado['doi']})\n"
            f"- **Concept DOI (todas las versiones)**: "
            f"[`{resultado['conceptdoi']}`](https://doi.org/{resultado['conceptdoi']})\n"
        )
        notas_path.write_text(notas, encoding="utf-8")

    print(json.dumps(resultado, ensure_ascii=False, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="comando", required=True)

    p_emp = sub.add_parser("empaquetar", help="Exporta Parquet por tienda y metadatos")
    p_emp.add_argument("--version", required=True, help="Ej. 2026-Q3")
    p_emp.add_argument("--hasta", required=True, help="Fecha de corte YYYY-MM-DD")
    p_emp.add_argument("--salida", default="dist", help="Directorio de salida")
    p_emp.set_defaults(func=cmd_empaquetar)

    p_zen = sub.add_parser("publicar-zenodo", help="Publica el paquete en Zenodo vía API")
    p_zen.add_argument("--version", required=True, help="Ej. 2026-Q3")
    p_zen.add_argument("--fecha", required=True, help="Fecha de publicación YYYY-MM-DD")
    p_zen.add_argument("--entrada", default="dist", help="Directorio generado por empaquetar")
    p_zen.add_argument("--concept-id", default="", help="Concept record ID de Zenodo para nuevas versiones")
    p_zen.add_argument("--sandbox", action="store_true", help="Usar sandbox.zenodo.org")
    p_zen.add_argument("--solo-borrador", action="store_true", help="Crear borrador sin publicar")
    p_zen.set_defaults(func=cmd_publicar_zenodo)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
