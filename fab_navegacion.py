"""Navegación ordinaria de los formularios públicos de la FAB."""
import asyncio
from contextlib import contextmanager
import re
from urllib.parse import urlsplit

from diagnostico_fab import diagnosticar


class FuenteRestringida(RuntimeError):
    def __init__(self, mensaje, retry_after=None, *, diagnostico=None):
        super().__init__(mensaje)
        self.retry_after = retry_after
        self.diagnostico = diagnostico


def _restriccion(mensaje, respuesta, cabeceras, *, verificacion_html=False):
    # Un error de diagnóstico nunca debe convertir el rechazo en un fallo recuperable.
    try:
        datos = diagnosticar(respuesta, cabeceras, verificacion_html=verificacion_html)
    except Exception:
        datos = None
    return FuenteRestringida(mensaje, cabeceras.get("retry-after"), diagnostico=datos)


def comprobar_acceso(respuesta):
    if respuesta is None:
        raise RuntimeError("La FAB no devolvió respuesta a la navegación")
    estado = respuesta.status
    headers = {clave.lower(): valor for clave, valor in respuesta.headers.items()}
    retry_after = headers.get("retry-after")
    if (estado in (401, 403, 429) or (estado == 503 and retry_after is not None)
            or headers.get("cf-mitigated", "").strip().lower() == "challenge"):
        raise _restriccion(f"Acceso restringido en la FAB (HTTP {estado})", respuesta, headers)


@contextmanager
def observar_navegacion(page, url):
    # Chromium puede rechazar un documento HTTP vacío antes de que goto o el
    # postback entreguen su Response. El evento sigue conteniendo estado y cabeceras.
    restriccion = None
    origen = urlsplit(url)

    def recibir(respuesta):
        nonlocal restriccion
        destino = urlsplit(respuesta.url)
        if (restriccion or (destino.scheme, destino.netloc) != (origen.scheme, origen.netloc)
                or not respuesta.request.is_navigation_request() or respuesta.frame != page.main_frame):
            return
        try:
            comprobar_acceso(respuesta)
        except FuenteRestringida as error:
            restriccion = error

    page.on("response", recibir)
    try:
        yield
    finally:
        page.remove_listener("response", recibir)
        if restriccion is not None:
            raise restriccion


async def comprobar_documento(page, respuesta, url):
    if respuesta is None:
        raise RuntimeError("La FAB no devolvió respuesta a la navegación")
    origen, destino = urlsplit(url), urlsplit(respuesta.url)
    if (origen.scheme, origen.netloc) != (destino.scheme, destino.netloc):
        raise RuntimeError("La navegación salió del origen de la FAB")
    comprobar_acceso(respuesta)
    if respuesta.status != 200:
        raise RuntimeError(f"No se pudo leer la página de la FAB (HTTP {respuesta.status})")
    await page.wait_for_load_state("domcontentloaded", timeout=60000)
    comprobar_verificacion(await page.title(), await page.locator("form#challenge-form, #challenge-running").count(),
                           respuesta=respuesta)


def comprobar_verificacion(titulo, hay_formulario, *, respuesta=None):
    if hay_formulario or re.fullmatch(
        r"(?:just a moment|un momento|attention required!?\s*\|\s*cloudflare|access denied|acceso denegado)[\s.…!]*",
        titulo.strip(), re.IGNORECASE,
    ):
        mensaje = "La FAB presentó una página de verificación"
        if respuesta is None:
            raise FuenteRestringida(mensaje)
        cabeceras = {clave.lower(): valor for clave, valor in respuesta.headers.items()}
        raise _restriccion(mensaje, respuesta, cabeceras, verificacion_html=True)


async def pausa(segundos):
    await asyncio.sleep(segundos)


async def abrir_pagina(page, url):
    with observar_navegacion(page, url):
        respuesta = await page.goto(url, wait_until="commit", timeout=60000)
        await comprobar_documento(page, respuesta, url)
        return respuesta


async def crear_browser(headless=False):
    from playwright.async_api import async_playwright

    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.launch(headless=headless)
        contexto = await browser.new_context(locale="es-ES", timezone_id="Europe/Madrid")
        return pw, browser, contexto, await contexto.new_page()
    except Exception:
        await pw.stop()
        raise


async def seleccionar_dropdown(page, selector, ddl_name, value):
    """El valor sólo se acepta tras recibir el postback oficial o si ya estaba seleccionado."""
    await page.wait_for_selector(selector, timeout=10000, state="visible")
    control = page.locator(selector)
    if await control.input_value() == value:
        return True
    await enviar_postback(page, control, value, page.url)
    await control.wait_for(state="visible", timeout=60000)
    if await control.input_value() != value:
        raise RuntimeError(f"La FAB no confirmó el filtro {ddl_name}")
    return True

async def enviar_postback(page, control, valor, url):
    with observar_navegacion(page, url):
        async with page.expect_navigation(wait_until="commit", timeout=90000) as carga:
            await control.select_option(valor)
        respuesta = await carga.value
        await comprobar_documento(page, respuesta, url)
        return respuesta
