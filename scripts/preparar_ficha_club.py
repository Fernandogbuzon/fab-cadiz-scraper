"""Recorta los resultados de una ficha HTML pública de la FAB a las fechas elegidas."""
import argparse
import json
from pathlib import Path
import re
import sys

from lxml import html

RAIZ = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(RAIZ))
from copia_ficha_club import MAX_BYTES_COPIA, preparar_lote
from marcadores_club import estados_fila, extraer_ficha_club, sin_resultado_definitivo
from scraper_common import es_equipo_del_club, fecha_iso

ID = re.compile(r"calendarios|(?:pestana|capa)_(?:competicion_)?calendario_[0-9]+")
ETIQUETAS = {"html", "body", "div", "article", "header", "h4", "h5", "table", "tbody", "tr", "td", "strong", "span", "i"}
CIERRES = {"finalizado", "partido finalizado", "resultado final"}
CONTACTO = re.compile(r"@|(?:https?://|www\.|tel:|mailto:)|(?<!\d)(?:\+34[ -]?)?[6789](?:[ .-]?\d){8}(?!\d)", re.I)


def preparar_ficha(pagina, fechas, club):
    if not fechas or any(not re.fullmatch(r"\d{2}/\d{2}/\d{4}", f) or not fecha_iso(f) for f in fechas):
        raise ValueError("Indica al menos una fecha válida en formato dd/mm/aaaa.")
    dias = {fecha_iso(f) for f in fechas}
    esperados = {}
    for grupo, filas in extraer_ficha_club(pagina, club).items():
        seleccion = [f for f in filas if fecha_iso(f["fecha"]) in dias and f["es_resultado"] and
                     (f["marcador_local"] or f["marcador_visitante"] or f["finalizado_explicito"])]
        if seleccion:
            esperados[grupo] = seleccion
    if not esperados:
        raise ValueError("No hay resultados confirmados del club en las fechas indicadas.")

    documento = html.fromstring(pagina)
    calendario = documento.get_element_by_id("calendarios")
    fragmento = recortar_filas(documento, calendario.xpath('.//table/tbody/tr'), dias, club)
    if extraer_ficha_club(fragmento.decode("utf-8"), club, copia_manual=True) != esperados:
        raise ValueError("El fragmento no conserva la identidad y los resultados de la ficha original.")
    return fragmento


def recortar_filas(documento, filas, dias, club):
    calendario = documento.get_element_by_id("calendarios")
    conservar, textos, atributos = set(), {}, {}

    def incluir(nodo, texto=None):
        conservar.add(nodo)
        conservar.update(nodo.iterancestors())
        if texto is not None:
            if nodo.xpath(".//script|.//style"):
                raise ValueError("Un campo seleccionado contiene contenido activo; revisa la ficha guardada.")
            textos[nodo] = texto.strip()

    titulo = documento.xpath('//article[contains(concat(" ",normalize-space(@class)," "), " tarjetas_equipos ")]/header/h5')[0]
    incluir(titulo, titulo.text_content())
    atributos[titulo.getparent().getparent()] = {"class": "tarjetas_equipos"}
    for fila in filas:
        celdas = fila.findall("td")
        if len(celdas) != 6:
            continue
        fecha = celdas[4].xpath("string(strong/text()[1])").strip()
        local, ml, mv, visitante = (c.text_content().strip() for c in celdas[:4])
        if (fecha_iso(fecha) not in dias or not any(es_equipo_del_club(e, club) for e in (local, visitante))
                or not all(re.fullmatch(r"[0-9]{1,3}", v) for v in (ml, mv))
                or sin_resultado_definitivo(estados_fila(fila))):
            continue
        cierres = []
        for el in fila.iter():
            if not isinstance(el.tag, str) or el.tag in {"script", "style"}:
                continue
            for attr in ("data-estado", "aria-label", "title"):
                if el.get(attr, "").strip().casefold() in CIERRES:
                    cierres.append((el, attr, el.get(attr)))
            if "estado" in el.classes and el.text_content().strip().casefold() in CIERRES:
                cierres.append((el, "class", "estado"))
        if not (int(ml) or int(mv) or cierres):
            continue
        for celda, texto in zip(celdas[:4], (local, ml, mv, visitante)):
            incluir(celda, texto)
        atributos[celdas[1]] = {"class": "puntos_locales"}
        atributos[celdas[2]] = {"class": "puntos_visitantes"}
        incluir(celdas[4].find("strong"), fecha)
        incluir(celdas[5])  # El parser requiere la sexta celda; el campo y los contactos no se envían.
        for el, attr, valor in cierres:
            incluir(el, el.text_content() if attr == "class" else None)
            atributos.setdefault(el, {})[attr] = valor
        tabla = fila.getparent().getparent()
        jornada = tabla.getprevious().find("h5")
        incluir(jornada, jornada.text_content())
        for capa in tabla.iterancestors("div"):
            identificador = capa.get("id", "")
            if identificador.startswith("capa_") and ID.fullmatch(identificador):
                h4 = calendario.get_element_by_id(identificador.replace("capa_", "pestana_", 1)).find("h4")
                incluir(h4, h4.text_content())

    # Copiar sólo el árbol marcado. De cada nodo salen exclusivamente sus valores permitidos.
    recorte = html.Element("html")
    destinos = {documento: recorte}
    for nodo in documento.iterdescendants():
        if nodo not in conservar:
            continue
        padre = destinos[nodo.getparent()]
        if nodo.tag not in ETIQUETAS and nodo not in atributos:
            destinos[nodo] = padre
            continue
        elemento = html.Element(nodo.tag if nodo.tag in ETIQUETAS else "span")
        padre.append(elemento)
        destinos[nodo] = elemento
        if ID.fullmatch(nodo.get("id", "")):
            elemento.set("id", nodo.get("id"))
        elemento.attrib.update(atributos.get(nodo, {}))
        elemento.text = textos.get(nodo)
        if elemento.text and CONTACTO.search(elemento.text):
            raise ValueError("Una etiqueta seleccionada contiene datos de contacto; revisa la ficha guardada.")
    fragmento = html.tostring(recorte, encoding="utf-8", method="html")
    if len(fragmento) > MAX_BYTES_COPIA:
        raise ValueError(f"El fragmento supera {MAX_BYTES_COPIA} bytes; selecciona menos fechas.")
    return fragmento


def guardar_confirmados_d1(confirmados, config, carpeta):
    """Conservar sólo filas oficiales que CLUB confirmó, revalidando el fragmento como en el modo manual."""
    carpeta.mkdir(mode=0o700, exist_ok=False)
    pendientes = [confirmados[i:i + 64] for i in range(0, len(confirmados), 64)]
    archivos = 0
    incompletos = 0
    while pendientes:
        lote = pendientes.pop()
        try:
            nodos = [fila["fila_html"] for _, fila, _ in lote]
            dias = {fecha_iso(p["fecha"]) for p, _, _ in lote}
            fragmento = recortar_filas(nodos[0].getroottree().getroot(), nodos, dias, config["team_name"])
            recibos, omitidos = preparar_lote(fragmento.decode("utf-8"), [p for p, _, _ in lote], config, incluir_cierre=True)
            esperados = {r["id"]: dict(r, finalizado_explicito=f["finalizado_explicito"]) for _, f, r in lote}
            if omitidos or len(recibos) != len(lote) or {r["id"]: r for r in recibos} != esperados:
                raise ValueError("El fragmento no conserva las confirmaciones de CLUB.")
        except ValueError:
            # Un lote demasiado grande se puede despachar por partes con el mismo límite de 40.000 bytes.
            if len(lote) == 1:
                incompletos += 1
                print(f"{lote[0][0]['id']}: D1 necesita una ficha válida para este marcador.")
            else:
                mitad = len(lote) // 2
                pendientes.extend((lote[mitad:], lote[:mitad]))
            continue
        archivos += 1
        temporal = carpeta / "preparando.tmp"
        temporal.write_bytes(fragmento)
        temporal.replace(carpeta / f"ficha-{archivos:03}.html")
    if incompletos:
        raise ValueError("Quedan confirmaciones que requieren revisar la ficha oficial.")


def main():
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("ficha", type=Path, help="HTML público guardado en UTF-8")
    args.add_argument("fechas", nargs="+", metavar="dd/mm/aaaa", help="Fechas de los partidos")
    opciones = args.parse_args()
    try:
        config = json.loads((RAIZ / "team_config.json").read_text(encoding="utf-8"))
        fragmento = preparar_ficha(opciones.ficha.read_text(encoding="utf-8-sig"), opciones.fechas, config["team_name"])
    except (OSError, ValueError, KeyError) as error:
        args.exit(1, f"No se pudo preparar la ficha: {error}\n")
    sys.stdout.buffer.write(fragmento)


if __name__ == "__main__":
    main()
