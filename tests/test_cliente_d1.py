from email.message import Message
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler
from urllib.response import addinfourl

from scripts import aplicar_ficha_d1 as modulo


CUENTA = "9" * 32
BASE = "12345678-9abc-4def-9123-456789abcdef"
TOKEN = "secreto-simulado"


def respuesta(cuerpo, status=200, destino=None):
    cabeceras = Message()
    if destino:
        cabeceras["Location"] = destino
    contenido = cuerpo if isinstance(cuerpo, bytes) else json.dumps(cuerpo).encode()
    resultado = addinfourl(io.BytesIO(contenido), cabeceras, "https://api.cloudflare.com/", status)
    resultado.msg = "respuesta de prueba"
    return resultado


class ClienteD1Test(unittest.TestCase):
    def test_solo_endpoint_oficial_con_sql_y_parametros_en_campos_distintos(self):
        sql = "SELECT ? AS nombre"
        valor = "Cádiz ' OR 1 = 1; --"
        filas = [{"nombre": valor}]
        cliente = modulo.ClienteD1(CUENTA, BASE, TOKEN)
        envuelta = {"success": True, "errors": [], "result": [{"success": True, "results": filas}]}
        with patch.object(HTTPSHandler, "https_open", return_value=respuesta(envuelta)) as abrir:
            self.assertEqual(cliente.consulta(sql, [valor]), filas)
        peticion, = abrir.call_args.args
        destino = f"https://api.cloudflare.com/client/v4/accounts/{CUENTA}/d1/database/{BASE}/query"
        self.assertEqual(peticion.full_url, destino)
        self.assertEqual(peticion.get_method(), "POST")
        self.assertEqual(peticion.get_header("Authorization"), f"Bearer {TOKEN}")
        self.assertEqual(json.loads(peticion.data), {"sql": sql, "params": [valor]})

    def test_redireccion_se_rechaza_sin_segunda_peticion(self):
        cliente = modulo.ClienteD1(CUENTA, BASE, TOKEN)
        redireccion = respuesta(b"", 302, "https://otro.example/no-recibir-el-token")
        with patch.object(HTTPSHandler, "https_open", return_value=redireccion) as abrir:
            with self.assertRaisesRegex(modulo.ErrorD1, "HTTP 302"):
                cliente.consulta("SELECT 1", [])
            abrir.assert_called_once()

    def test_id_invalido_no_puede_cambiar_el_destino(self):
        casos = [
            (CUENTA + "/otras", BASE, TOKEN),
            (CUENTA, BASE + "?x", TOKEN),
            (None, BASE, TOKEN),
            (CUENTA, BASE, "a\r\n" + TOKEN),
        ]
        for cuenta, base, token in casos:
            with self.subTest(cuenta=cuenta, base=base), self.assertRaises(modulo.ErrorD1):
                modulo.ClienteD1(cuenta, base, token)

    def test_respuesta_d1_necesita_exito_en_ambos_niveles_y_una_lista_de_filas(self):
        correcto = {"success": True, "results": []}
        cliente = modulo.ClienteD1(CUENTA, BASE, TOKEN)
        casos = [
            {"success": False, "result": [correcto]},
            {"success": True, "errors": [{"message": TOKEN}], "result": [correcto]},
            {"success": True, "result": []},
            {"success": True, "result": [correcto, correcto]},
            {"success": True, "result": [{"results": []}]},
            {"success": True, "result": [dict(correcto, error=TOKEN)]},
            {"success": True, "result": [dict(correcto, results=[1])]},
            b"<html>secreto-simulado</html>",
        ]
        for datos in casos:
            with self.subTest(datos=datos), patch.object(HTTPSHandler, "https_open", return_value=respuesta(datos)):
                with self.assertRaises(modulo.ErrorD1) as error:
                    cliente.consulta("SELECT ?", [TOKEN])
                self.assertNotIn(TOKEN, str(error.exception))

    def test_fallo_http_o_de_transporte_no_repite_escritura_ni_imprime_su_contenido(self):
        cliente = modulo.ClienteD1(CUENTA, BASE, TOKEN)
        error_http = HTTPError(cliente.url, 429, TOKEN, Message(), io.BytesIO(TOKEN.encode()))
        for fallo in (URLError(TOKEN), error_http):
            with self.subTest(tipo=type(fallo)), patch.object(HTTPSHandler, "https_open", side_effect=fallo) as abrir:
                with self.assertRaises(modulo.ErrorD1) as error:
                    cliente.consulta("UPDATE matches SET estado = ?", [TOKEN])
                self.assertNotIn(TOKEN, str(error.exception))
                self.assertNotIn("UPDATE", str(error.exception))
                abrir.assert_called_once()
