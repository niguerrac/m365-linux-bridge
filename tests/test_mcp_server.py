"""Tests del servidor MCP multi-cuenta. Correr con: python -m unittest tests.test_mcp_server"""
import asyncio
import contextlib
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from m365_bridge import config as C  # noqa: E402
from m365_bridge import mcp_server as M  # noqa: E402
from tests.test_accounts import AccountsTestBase  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class McpServerTestBase(AccountsTestBase):
    def setUp(self):
        super().setUp()
        self.write_legacy()
        self.second = C.add_account("Trabajo", email="Yo@Empresa.com")


class TestListAccounts(McpServerTestBase):
    def test_lista_cuentas(self):
        data = json.loads(run(M.m365_list_accounts()))["accounts"]
        by_id = {a["id"]: a for a in data}
        self.assertEqual(set(by_id), {"default", self.second})
        self.assertTrue(by_id["default"]["is_default"])
        self.assertFalse(by_id[self.second]["is_default"])
        self.assertEqual(by_id[self.second]["alias"], "Trabajo")
        self.assertEqual(by_id[self.second]["email"], "Yo@Empresa.com")
        self.assertFalse(by_id[self.second]["has_session"])

    def test_has_session_con_cookies(self):
        cookies = C.browser_profile_dir(self.second) / "Default" / "Network" / "Cookies"
        cookies.parent.mkdir(parents=True)
        cookies.write_bytes(b"x")
        data = {a["id"]: a for a in json.loads(run(M.m365_list_accounts()))["accounts"]}
        self.assertTrue(data[self.second]["has_session"])
        self.assertFalse(data["default"]["has_session"])

    def test_default_cambiada(self):
        C.set_default_account(self.second)
        data = {a["id"]: a for a in json.loads(run(M.m365_list_accounts()))["accounts"]}
        self.assertTrue(data[self.second]["is_default"])
        self.assertFalse(data["default"]["is_default"])


class TestResolveAccount(McpServerTestBase):
    def test_none_usa_default(self):
        self.assertEqual(M._resolve_account(None), "default")
        self.assertEqual(M._resolve_account(""), "default")

    def test_por_id_alias_y_email(self):
        self.assertEqual(M._resolve_account(self.second), self.second)
        self.assertEqual(M._resolve_account("trabajo"), self.second)
        self.assertEqual(M._resolve_account("yo@empresa.com"), self.second)

    def test_inexistente(self):
        with self.assertRaises(ValueError) as cm:
            M._resolve_account("nope")
        self.assertIn("desconocida", str(cm.exception))
        self.assertIn("default", str(cm.exception))


class FakeContext:
    def __init__(self):
        self.closed = False

    async def new_page(self):
        raise RuntimeError("stop")  # corta el flujo tras resolver la cuenta

    async def close(self):
        self.closed = True


@contextlib.contextmanager
def fake_browser():
    calls = []

    async def fake_get(p, account=None):
        calls.append(account)
        return FakeContext(), True

    class FakePW:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    with mock.patch.object(M, "get_browser_context", fake_get), \
            mock.patch.object(M, "async_playwright", lambda: FakePW()):
        yield calls


class FakeLoc:
    def __init__(self, page, sel):
        self.page, self.sel = page, sel
        self.first = self

    def nth(self, i):
        return self

    async def click(self):
        self.page.log.append(("click", self.sel))

    async def fill(self, v):
        self.page.log.append(("fill", self.sel, v))
        self.page.subject = v

    async def is_visible(self):
        return True

    async def count(self):
        return 1

    async def evaluate(self, js):
        self.page.log.append(("evaluate", self.sel))

    async def input_value(self):
        return self.page.subject


class FakeKB:
    def __init__(self, log):
        self.log = log

    async def insert_text(self, t):
        self.log.append(("text", t))

    async def press(self, k):
        self.log.append(("press", k))


class FakePage:
    def __init__(self):
        self.log, self.subject = [], "Re: original"
        self.keyboard = FakeKB(self.log)

    def locator(self, sel):
        return FakeLoc(self, sel)

    async def wait_for_timeout(self, ms):
        pass

    async def close(self):
        pass


@contextlib.contextmanager
def draft_browser(page):
    class Ctx:
        async def new_page(self):
            return page

        async def close(self):
            pass

    async def fake_get(p, account=None):
        return Ctx(), True

    class FakePW:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *a):
            return False

    async def nav(*a, **k):
        return None

    async def fake_search(pg, q):
        return [{"id": "1", "lines": []}]

    with mock.patch.object(M, "get_browser_context", fake_get), \
            mock.patch.object(M, "async_playwright", lambda: FakePW()), \
            mock.patch.object(M, "navigate_and_handle_prompts", nav), \
            mock.patch.object(M, "_run_search", fake_search):
        yield


class TestDraftEmail(McpServerTestBase):
    def _clicks(self, page):
        return [e[1] for e in page.log if e[0] == "click"]

    def test_validaciones_sin_navegador(self):
        with fake_browser() as calls:
            self.assertIn("desconocida", run(M.m365_draft_email("b", to="a@b.c", account="nope")))
            self.assertIn("destinatario", run(M.m365_draft_email("b", subject="s")))
            self.assertIn("vacío", run(M.m365_draft_email("", to="a@b.c")))
        self.assertEqual(calls, [])

    def test_borrador_nuevo(self):
        page = FakePage()
        with draft_browser(page):
            res = run(M.m365_draft_email("hola\nmundo", to="a@b.c; d@e.f", cc=["c@d.e"], subject="Asunto X"))
        self.assertIn("Borrador guardado (sin enviar)", res)
        self.assertIn("a@b.c, d@e.f", res)
        self.assertIn("CC: c@d.e", res)
        self.assertIn("Asunto X", res)
        self.assertIn(("fill", 'input[aria-label="Asunto"], input[placeholder*="asunto"]', "Asunto X"), page.log)
        self.assertIn(("text", "hola\nmundo"), page.log)
        self.assertIn(("evaluate", 'div[aria-label="Cuerpo del mensaje"], div[role="textbox"]'), page.log)
        self.assertIn(("press", "Control+S"), page.log)
        self.assertTrue(any("Nuevo" in c for c in self._clicks(page)))
        self.assertFalse(any("Enviar" in c for c in self._clicks(page)))
        self.assertNotIn(("press", "Control+Enter"), page.log)

    def test_respuesta_como_borrador(self):
        page = FakePage()
        with draft_browser(page):
            res = run(M.m365_draft_email("gracias", reply_to_query="factura", reply_all=True))
        self.assertIn("Borrador guardado (sin enviar)", res)
        self.assertIn("respuesta a todos", res)
        self.assertIn("Re: original", res)
        clicks = self._clicks(page)
        self.assertTrue(any("Responder a todos" in c for c in clicks))
        self.assertFalse(any("Nuevo" in c for c in clicks))
        self.assertFalse(any("Enviar" in c for c in clicks))
        # en respuestas no se borra el texto citado
        self.assertFalse(any(e[0] == "evaluate" for e in page.log))
        self.assertIn(("press", "Control+Home"), page.log)

    def test_respuesta_simple(self):
        page = FakePage()
        with draft_browser(page):
            run(M.m365_draft_email("ok", reply_to_query="x"))
        clicks = self._clicks(page)
        self.assertFalse(any("Responder a todos" in c and c.startswith('button[aria-label="Responder a todos"]') for c in clicks))
        self.assertTrue(any(c.startswith('button[aria-label="Responder"]') for c in clicks))


class TestRouting(McpServerTestBase):
    def _assert_routes(self, make_call):
        with fake_browser() as calls:
            with self.assertRaises(RuntimeError):
                run(make_call(None))
            with self.assertRaises(RuntimeError):
                run(make_call("Trabajo"))
            with self.assertRaises(RuntimeError):
                run(make_call("yo@empresa.com"))
        self.assertEqual(calls, ["default", self.second, self.second])

    def test_list_emails(self):
        self._assert_routes(lambda a: M.m365_list_emails(account=a) if a else M.m365_list_emails())

    def test_search_emails(self):
        self._assert_routes(lambda a: M.m365_search_emails("x", account=a) if a else M.m365_search_emails("x"))

    def test_list_files(self):
        self._assert_routes(lambda a: M.m365_list_files(account=a) if a else M.m365_list_files())

    def test_default_cambiada_afecta_fallback(self):
        C.set_default_account(self.second)
        with fake_browser() as calls:
            with self.assertRaises(RuntimeError):
                run(M.m365_list_emails())
        self.assertEqual(calls, [self.second])

    def test_send_email_enruta_y_valida_antes(self):
        with fake_browser() as calls:
            # el error de cuenta se devuelve sin abrir navegador
            self.assertIn("desconocida", run(M.m365_send_email("a@b.c", "s", "b", account="nope")))
            # sin destinatario: falla por validación, no por cuenta
            self.assertIn("destinatario", run(M.m365_send_email("", "s", "b", account=self.second)))
            self.assertEqual(calls, [])
            res = run(M.m365_send_email("a@b.c", "s", "b", account=self.second))
        self.assertEqual(calls, [self.second])
        self.assertIn("Error al enviar correo", res)

    def test_cuenta_invalida_devuelve_error_sin_navegador(self):
        with fake_browser() as calls:
            for coro in (M.m365_list_emails(account="nope"),
                         M.m365_search_emails("x", account="nope"),
                         M.m365_list_files(account="nope"),
                         M.m365_sync_folders_list(account="nope"),
                         M.m365_sync_folder_set("a", True, account="nope")):
                res = run(coro)
                self.assertTrue(res.startswith("Error:"), res)
                self.assertIn("nope", res)
        self.assertEqual(calls, [])


class TestSyncTools(McpServerTestBase):
    def setUp(self):
        super().setUp()
        # sync.py usa fcntl (solo Linux) y selective_dialog necesita PyQt6: se stubean solo aquí
        stubs = {"m365_bridge.selective_dialog": mock.Mock(human_size=lambda n: f"{n}B")}
        try:
            import fcntl  # noqa: F401
        except ImportError:
            stubs["fcntl"] = mock.MagicMock()
        p = mock.patch.dict(sys.modules, stubs)
        p.start()
        self.addCleanup(p.stop)
        sys.modules.pop("m365_bridge.sync", None)

    def test_sync_folders_list_enruta_sesion_y_config(self):
        seen = {}

        @contextlib.asynccontextmanager
        async def fake_session(account=None):
            seen["account"] = account
            seen["ctx"] = C.get_active_account_id()
            yield mock.Mock(client=None, drive_endpoint="")

        async def fake_children(client, endpoint, path):
            return [{"name": "Docs", "folder": {"childCount": 0}, "size": 10}]

        with mock.patch("m365_bridge.cloud.open_sharepoint_session", fake_session), \
                mock.patch("m365_bridge.sync.list_remote_children", fake_children):
            out = run(M.m365_sync_folders_list(account="trabajo"))
            self.assertEqual(seen, {"account": self.second, "ctx": self.second})
            self.assertIn("Docs", out)
            run(M.m365_sync_folders_list())
            self.assertEqual(seen, {"account": "default", "ctx": "default"})

    def test_sync_folder_set_usa_contexto_de_cuenta(self):
        seen = {}

        def fake_apply(new):
            seen["ctx"] = C.get_active_account_id()
            return {"deleted_local": [], "queued_download": ["Docs"]}

        with mock.patch("m365_bridge.selection.apply_selection", fake_apply):
            out = run(M.m365_sync_folder_set("Docs", True, account=self.second))
            self.assertEqual(seen["ctx"], self.second)
            self.assertIn("se sincroniza", out)
            run(M.m365_sync_folder_set("Docs", True))
            self.assertEqual(seen["ctx"], "default")


if __name__ == "__main__":
    unittest.main()


class TestMailParsing(unittest.TestCase):
    def test_parse_mail_row_limpia_iconos_y_fecha(self):
        r = M.parse_mail_row(["", "Ana Perez", "", "Hola PETVisión", "Lun 16:44", "Texto previo", "Bandeja de entrada"])
        self.assertEqual(r["sender"], "Ana Perez")
        self.assertEqual(r["subject"], "Hola PETVisión")
        self.assertEqual(r["date"], "Lun 16:44")
        self.assertEqual(r["preview"], "Texto previo")

    def test_parse_mail_row_corta_si_pocas_lineas(self):
        self.assertIsNone(M.parse_mail_row(["solo"]))

    def test_parse_header(self):
        h = ["Asunto X", "", "JT", "Jorge V", "Para:", "", "Ana;", "Beto", "Cc:", "Carla",
             "Lun 20/07/2026 13:22", "Cuerpo"]
        i = M.parse_header(h)
        self.assertEqual(i["from"], "Jorge V")
        self.assertEqual(i["to"], "Ana; Beto")
        self.assertEqual(i["cc"], "Carla")
        self.assertEqual(i["date"], "Lun 20/07/2026 13:22")

    def test_clean_body(self):
        self.assertEqual(M.clean_body("a  \n\n\n\nb\xa0\n"), "a\n\nb")


class TestReadEmailRouting(McpServerTestBase):
    def test_cuenta_invalida_sin_navegador(self):
        with fake_browser() as calls:
            res = run(M.m365_read_email(query="x", account="nope"))
            self.assertTrue(res.startswith("Error:"))
            self.assertTrue(run(M.m365_read_email(index=0)).startswith("Error:"))
        self.assertEqual(calls, [])

    def test_enruta_cuenta(self):
        with fake_browser() as calls:
            with self.assertRaises(RuntimeError):
                run(M.m365_read_email(query="x", account="Trabajo"))
        self.assertEqual(calls, [self.second])
