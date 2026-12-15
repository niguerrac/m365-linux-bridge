import sys, os; sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
import asyncio
import json
from pathlib import Path
from typing import List, Dict, Any, Optional, Union
from mcp.server.fastmcp import FastMCP
from playwright.async_api import async_playwright
from m365_bridge.browser import get_browser_context, navigate_and_handle_prompts
from m365_bridge import config as _config
from m365_bridge.config import get_config, use_account

mcp = FastMCP("m365_linux_bridge")


def _resolve_account(account: Optional[str]) -> str:
    """Resuelve ``account`` (id, alias o email; None = cuenta por defecto) a un id.

    Lanza ``ValueError`` con un mensaje claro si no existe.
    """
    accounts = _config.list_accounts()
    if account is None or not str(account).strip():
        return _config.resolve_account(None)
    key = str(account).strip().lower()
    for field in ("id", "alias", "email"):
        for a in accounts:
            if a.get(field) and str(a[field]).lower() == key:
                return a["id"]
    disponibles = ", ".join(a["id"] for a in accounts)
    raise ValueError(f"Cuenta M365 desconocida: {account!r}. Cuentas disponibles: {disponibles}")


def _has_session(acc: str) -> bool:
    """True si el perfil del navegador de la cuenta tiene una base de cookies."""
    try:
        prof = _config.browser_profile_dir(acc)
    except Exception:
        return False
    return any((prof / sub).is_file() for sub in (
        "Default/Cookies", "Default/Network/Cookies", "Cookies", "Network/Cookies"))


@mcp.tool()
async def m365_list_accounts() -> str:
    """Lista las cuentas M365 configuradas: id, alias, email, si es la cuenta por defecto y si
    tiene sesión (cookies) guardada. Usa el id, alias o email como parámetro `account` en
    las demás tools; si se omite se usa la cuenta por defecto."""
    accounts = _config.list_accounts()
    out = [{
        "id": a["id"],
        "alias": a["alias"],
        "email": a["email"],
        "is_default": a["is_default"],
        "has_session": _has_session(a["id"]),
    } for a in accounts]
    return json.dumps({"accounts": out}, ensure_ascii=False, indent=2)

@mcp.tool()
async def m365_list_emails(count: int = 10, account: Optional[str] = None) -> str:
    """Obtiene los últimos correos recibidos en la bandeja de entrada institucional.

    Args:
        account: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto).
    """
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    async with async_playwright() as p:
        context, should_close = await get_browser_context(p, acc)
        page = None
        try:
            page = await context.new_page()
            await navigate_and_handle_prompts(page, "https://outlook.cloud.microsoft/mail/", timeout=35000)
            await page.wait_for_selector('div[role="listbox"], div[role="option"], div[data-convid]', timeout=25000)
            await page.wait_for_timeout(2000)

            emails = await page.evaluate('''(count) => {
                const items = Array.from(document.querySelectorAll('div[data-convid], div[role="option"]'));
                const results = [];
                for (let item of items.slice(0, count)) {
                    const text = item.innerText.split('\\n').filter(t => t.trim().length > 0);
                    if (text.length >= 2) {
                        results.push({
                            sender: text[0] || 'Desconocido',
                            subject: text[1] || 'Sin asunto',
                            preview: text.slice(2, 4).join(' - ')
                        });
                    }
                }
                return results;
            }''', count)

            if not emails:
                return "No se encontraron correos en la vista actual."

            output = [f"=== Últimos correos M365 ({len(emails)}) ==="]
            for i, email in enumerate(emails, 1):
                output.append(f"{i}. De: {email['sender']}\n   Asunto: {email['subject']}\n   Vista previa: {email['preview']}\n")
            return "\n".join(output)
        finally:
            if page:
                await page.close()
            if should_close:
                await context.close()

_MAIL_URL = "https://outlook.cloud.microsoft/mail/"

_SEARCH_INPUT_SEL = ('input[aria-label*="Buscar"], input[placeholder*="Buscar"], '
                     'input[aria-label*="Search"], input[placeholder*="Search"], #topSearchInput')

# Extrae las filas de la lista de mensajes (bandeja o resultados de búsqueda).
_ROWS_JS = """() => {
    let items = Array.from(document.querySelectorAll('div[data-convid]'));
    if (!items.length) items = Array.from(document.querySelectorAll('div[role="option"]'));
    return items.map(el => ({
        id: el.getAttribute('data-convid') || el.getAttribute('data-item-index') || '',
        lines: (el.innerText || '').split('\\n').map(t => t.trim()).filter(t => t.length > 0),
    }));
}"""

_DATE_RE = None


def _looks_like_date(line: str) -> bool:
    """True si la línea parece fecha/hora de Outlook (``10:35``, ``mar 12/12``, ``12/12/2025``, ``ayer``...)."""
    import re
    global _DATE_RE
    if _DATE_RE is None:
        _DATE_RE = re.compile(
            r"^(\d{1,2}:\d{2}(\s?[ap]\.?\s?m\.?)?"
            r"|\d{1,2}[/.-]\d{1,2}([/.-]\d{2,4})?"
            r"|(lun|mar|mi[eé]|jue|vie|s[aá]b|dom|mon|tue|wed|thu|fri|sat|sun)[a-z.]*(\s+\d{1,2}[/.-]\d{1,2}([/.-]\d{2,4})?|\s+\d{1,2}:\d{2})?"
            r"|(ayer|hoy|yesterday|today)"
            r"|\d{1,2}\s+de\s+\w+(\s+de\s+\d{4})?"
            r"|\d{1,2}\s+\w{3,4}\.?(\s+\d{4})?)$", re.IGNORECASE)
    return bool(_DATE_RE.match(line.strip()))


_NOISE_LINES = {"sin leer", "unread", "leído", "read", "marcar como leído", "mark as read",
                "eliminar", "delete", "archivar", "archive", "anclar", "pin", "marcar", "flag"}


def parse_mail_row(lines: List[str]) -> Optional[Dict[str, str]]:
    """Convierte las líneas de texto de una fila de Outlook en remitente/asunto/fecha/vista previa."""
    import re
    clean = []
    for l in lines:
        l = re.sub(r"[\ue000-\uf8ff\u200b-\u200f]", "", l or "").strip()  # glifos de iconos
        if l and l.lower() not in _NOISE_LINES:
            clean.append(l)
    if len(clean) < 2:
        return None
    date = ""
    rest = []
    for i, l in enumerate(clean):
        if not date and i >= 2 and _looks_like_date(l):
            date = l
        else:
            rest.append(l)
    preview = " ".join(rest[2:])
    preview = re.sub(r"(\s*-\s*)?Bandeja de entrada\s*$", "", preview).strip()
    if len(preview) > 300:
        preview = preview[:300].rstrip() + "…"
    return {"sender": rest[0], "subject": rest[1] if len(rest) > 1 else "Sin asunto",
            "date": date, "preview": preview}


def format_mail_rows(rows: List[Dict[str, str]]) -> str:
    out = []
    for i, e in enumerate(rows, 1):
        fecha = f"\n   Fecha: {e['date']}" if e.get("date") else ""
        out.append(f"{i}. De: {e['sender']}\n   Asunto: {e['subject']}{fecha}\n   Vista previa: {e['preview']}\n")
    return "\n".join(out)


async def _snapshot_rows(page) -> List[Dict[str, Any]]:
    return await page.evaluate(_ROWS_JS)


async def _wait_rows_stable(page, timeout_ms: int = 8000, interval_ms: int = 500) -> List[Dict[str, Any]]:
    """Espera a que la lista de mensajes deje de cambiar (dos lecturas iguales seguidas)."""
    prev = None
    waited = 0
    rows: List[Dict[str, Any]] = []
    while waited <= timeout_ms:
        rows = await _snapshot_rows(page)
        sig = [(r.get("id"), tuple(r.get("lines", [])[:2])) for r in rows]
        if rows and sig == prev:
            return rows
        prev = sig
        await page.wait_for_timeout(interval_ms)
        waited += interval_ms
    return rows


async def _run_search(page, query: str) -> List[Dict[str, Any]]:
    """Lanza la búsqueda en Outlook Web y devuelve las filas de resultados (ya actualizadas).

    Toma una foto de la bandeja inicial, escribe la consulta y pulsa Enter; después espera a que
    la URL pase a modo búsqueda o a que la lista difiera de la inicial, y a que se estabilice.
    """
    await page.wait_for_selector('div[data-convid], div[role="option"], div[role="listbox"]', timeout=25000)
    initial = await _wait_rows_stable(page, timeout_ms=4000)
    initial_ids = [r.get("id") for r in initial]
    search_input = await page.wait_for_selector(_SEARCH_INPUT_SEL, timeout=20000)
    await search_input.click()
    await search_input.fill("")
    await search_input.type(query, delay=20)
    await page.keyboard.press("Enter")

    changed = False
    for _ in range(40):  # hasta ~20s
        await page.wait_for_timeout(500)
        url = page.url.lower()
        rows = await _snapshot_rows(page)
        ids = [r.get("id") for r in rows]
        if "/search" in url or "searchterm" in url or (ids and ids != initial_ids) or (not ids and initial_ids):
            changed = True
            break
    # tras detectar el cambio, esperar a que los resultados dejen de cambiar
    rows = await _wait_rows_stable(page, timeout_ms=8000)
    if not changed and [r.get("id") for r in rows] == initial_ids:
        # la búsqueda no alteró la lista: no devolver la bandeja como si fueran resultados
        return []
    return rows


@mcp.tool()
async def m365_search_emails(query: str, account: Optional[str] = None, count: int = 10) -> str:
    """Busca correos en Outlook institucional por palabra clave, remitente o tema.

    Devuelve remitente, asunto, fecha/hora y vista previa de los resultados reales de la búsqueda.

    Args:
        query: texto a buscar.
        account: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto).
        count: máximo de resultados a devolver (por defecto 10).
    """
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    async with async_playwright() as p:
        context, should_close = await get_browser_context(p, acc)
        page = None
        try:
            page = await context.new_page()
            await navigate_and_handle_prompts(page, _MAIL_URL, timeout=35000)
            raw = await _run_search(page, query)
            emails = [r for r in (parse_mail_row(x["lines"]) for x in raw) if r][:max(1, count)]

            if not emails:
                return f"No se encontraron correos para la búsqueda: '{query}'."

            return f"=== Resultados de búsqueda para '{query}' ({len(emails)}) ===\n" + format_mail_rows(emails)
        finally:
            if page:
                await page.close()
            if should_close:
                await context.close()

_READ_JS = """() => {
    const pane = document.querySelector('div[role="main"] [aria-label*="Panel de lectura"], div[role="main"] [aria-label*="Reading pane"], #ReadingPaneContainerId, div[data-app-section="ConversationContainer"], div[role="main"]');
    if (!pane) return null;
    const body = pane.querySelector('[aria-label="Cuerpo del mensaje"], [aria-label="Message body"], #UniqueMessageBody, div[id^="UniqueMessageBody"]');
    const subj = pane.querySelector('[role="heading"], span[id*="Subject"], div[class*="subject" i]');
    const links = body ? Array.from(body.querySelectorAll('a[href]')).map(a => ({text: (a.innerText||'').trim(), href: a.href})).filter(l => /^https?:/.test(l.href)) : [];
    const atts = Array.from(pane.querySelectorAll('[role="listbox"][aria-label*="djunto"] [role="option"], [role="listbox"][aria-label*="ttachment"] [role="option"], div[id^="attachment"]')).map(a => (a.getAttribute('aria-label') || a.innerText || '').trim()).filter(Boolean);
    return {
        header: (pane.innerText || '').split('\\n').map(t => t.trim()).filter(Boolean).slice(0, 40),
        subject: subj ? (subj.innerText || '').trim() : '',
        body: body ? (body.innerText || '') : '',
        links: links, attachments: atts,
    };
}"""


def clean_body(text: str) -> str:
    """Normaliza el cuerpo: quita espacios finales y colapsa líneas en blanco repetidas."""
    import re
    lines = [l.rstrip() for l in (text or "").replace("\r", "").replace("\xa0", " ").split("\n")]
    out = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


def parse_header(header: List[str]) -> Dict[str, str]:
    """Extrae De / Para / Cc / Fecha del inicio del panel de lectura de Outlook.

    Estructura observada: ``asunto, ..., iniciales, remitente, Para:, dest1;, dest2, [Cc:, ...], fecha, cuerpo``.
    """
    import re
    lines = []
    for l in header:
        l = re.sub(r"[\ue000-\uf8ff\u200b-\u200f]", "", l or "").strip()
        if l:
            lines.append(l)
    info = {"from": "", "to": "", "cc": "", "date": ""}
    labels = {"para:": "to", "to:": "to", "cc:": "cc"}
    try:
        first = next(i for i, l in enumerate(lines) if l.lower() in ("para:", "to:"))
    except StopIteration:
        return info
    if first > 0:
        info["from"] = lines[first - 1]
    cur = None
    parts: Dict[str, List[str]] = {"to": [], "cc": []}
    for l in lines[first:]:
        low = l.lower()
        if low in labels:
            cur = labels[low]
            continue
        if cur is None:
            continue
        if re.search(r"\d{1,2}:\d{2}", l) and _looks_like_date_long(l):
            info["date"] = l
            break
        if low.startswith(("iniciar respuesta", "resumir")):
            break
        parts[cur].append(l)
    info["to"] = " ".join(parts["to"]).strip()
    info["cc"] = " ".join(parts["cc"]).strip()
    return info


def _looks_like_date_long(line: str) -> bool:
    import re
    return bool(re.search(r"(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2}\s+de\s+\w+|\b(lun|mar|mi[eé]|jue|vie|s[aá]b|dom|mon|tue|wed|thu|fri|sat|sun)\w*)", line, re.I))


@mcp.tool()
async def m365_read_email(query: Optional[str] = None, subject: Optional[str] = None,
                          sender: Optional[str] = None, index: int = 1,
                          account: Optional[str] = None) -> str:
    """Abre un correo de Outlook institucional y devuelve su contenido completo.

    Si se da `query`, `subject` o `sender` se busca primero y se abre el resultado número `index`
    (1 = primero). Sin ninguno de ellos se abre el correo número `index` de la bandeja de entrada.
    Devuelve remitente, destinatarios, asunto, fecha, cuerpo en texto limpio, enlaces y adjuntos.

    Args:
        query: texto libre a buscar (opcional).
        subject: asunto a buscar (opcional; se combina con query y sender).
        sender: remitente a buscar (opcional).
        index: posición (desde 1) del correo a abrir dentro de la lista/resultados.
        account: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto).
    """
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    if index < 1:
        return "Error: index debe ser >= 1."
    terms = []
    if query and query.strip():
        terms.append(query.strip())
    if subject and subject.strip():
        terms.append(f'subject:"{subject.strip()}"')
    if sender and sender.strip():
        terms.append(f'from:"{sender.strip()}"')
    search = " ".join(terms)
    async with async_playwright() as p:
        context, should_close = await get_browser_context(p, acc)
        page = None
        try:
            page = await context.new_page()
            await navigate_and_handle_prompts(page, _MAIL_URL, timeout=35000)
            if search:
                rows = await _run_search(page, search)
            else:
                await page.wait_for_selector('div[data-convid], div[role="option"]', timeout=25000)
                rows = await _wait_rows_stable(page, timeout_ms=6000)
            if not rows:
                return f"No se encontraron correos para: '{search or 'bandeja de entrada'}'."
            if index > len(rows):
                return f"Solo hay {len(rows)} correo(s); index={index} está fuera de rango."
            items = page.locator('div[data-convid]' if await page.locator('div[data-convid]').count() else 'div[role="option"]')
            await items.nth(index - 1).click()
            data = None
            for _ in range(30):  # hasta ~15s a que cargue el panel de lectura
                await page.wait_for_timeout(500)
                data = await page.evaluate(_READ_JS)
                if data and data.get("body", "").strip():
                    break
            if not data or not data.get("body", "").strip():
                return "Error: no se pudo cargar el cuerpo del correo en el panel de lectura."
            await page.wait_for_timeout(500)
            data = await page.evaluate(_READ_JS) or data
            hdr = parse_header(data.get("header", []))
            row = parse_mail_row(rows[index - 1]["lines"]) or {}
            out = [
                f"De: {hdr['from'] or row.get('sender', '')}",
                f"Para: {hdr['to']}",
            ]
            if hdr["cc"]:
                out.append(f"Cc: {hdr['cc']}")
            out.append(f"Asunto: {data.get('subject') or row.get('subject', '')}")
            out.append(f"Fecha: {hdr['date'] or row.get('date', '')}")
            out.append("\n--- Cuerpo ---\n" + clean_body(data["body"]))
            links = data.get("links") or []
            if links:
                out.append("\n--- Enlaces ---\n" + "\n".join(f"- {l['text'] or l['href']}: {l['href']}" for l in links[:30]))
            atts = data.get("attachments") or []
            if atts:
                out.append("\n--- Adjuntos ---\n" + "\n".join(f"- {a}" for a in atts))
            return "\n".join(out)
        finally:
            if page:
                await page.close()
            if should_close:
                await context.close()

@mcp.tool()
async def m365_send_email(
    to: Union[str, List[str]],
    subject: str,
    body: str,
    cc: Optional[Union[str, List[str]]] = None,
    attachments: Optional[List[str]] = None,
    clear_signature: bool = True,
    account: Optional[str] = None
) -> str:
    """Envía un correo electrónico desde la cuenta institucional de Outlook.
    
    Args:
        to: Dirección de correo del destinatario (ej. alumno@inacapmail.cl o correo@gmail.com)
        subject: Asunto del correo
        body: Contenido del mensaje de texto
        attachments: Lista opcional de rutas absolutas de archivos locales a adjuntar (ej. ['/home/nilson/documento.pdf'])
        account: id, alias o email de la cuenta M365 desde la que enviar (opcional; por defecto la cuenta por defecto).
        clear_signature: Si es True (por defecto), elimina la firma automática por defecto de Outlook para evitar firmas duplicadas cuando el mensaje ya incluye una firma o despedida. Si es False, preserva la firma automática y redacta el texto arriba de ella.
    """
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"

    to_list: List[str] = []
    if isinstance(to, list):
        to_list = [t.strip() for t in to if t and t.strip()]
    else:
        to_list = [t.strip() for t in to.replace(";", ",").split(",") if t.strip()]

    if not to_list:
        return "Error: No se especificó ningún destinatario en 'to'."

    cc_list: List[str] = []
    if cc:
        if isinstance(cc, list):
            cc_list = [c.strip() for c in cc if c and c.strip()]
        else:
            cc_list = [c.strip() for c in cc.replace(";", ",").split(",") if c.strip()]

    valid_attachments: List[Path] = []
    if attachments:
        for att in attachments:
            p = Path(att).expanduser().resolve()
            if not p.exists() or not p.is_file():
                return f"Error: El archivo adjunto no existe: {att}"
            valid_attachments.append(p)

    async with async_playwright() as p:
        context, should_close = await get_browser_context(p, acc)
        page = None
        try:
            page = await context.new_page()
            await navigate_and_handle_prompts(page, "https://outlook.cloud.microsoft/mail/", timeout=35000)
            await page.wait_for_timeout(2000)

            new_btn = page.locator("button:has-text(\"Nuevo\")").first
            await new_btn.click()
            await page.wait_for_timeout(2500)

            # Escribir destinatarios principales de forma instantánea y resolver tags
            to_input = page.locator('div[aria-label="Para"] input, div[aria-label="Para"]').first
            await to_input.click()
            for rec in to_list:
                await page.keyboard.insert_text(rec)
                await page.keyboard.press(";")
                await page.wait_for_timeout(100)

            # Escribir destinatarios en CC si existen
            if cc_list:
                cc_input = page.locator('div[aria-label="CC"] input, div[aria-label="CC"]').first
                if not await cc_input.is_visible():
                    cc_btn = page.locator('button:has-text("CC")').first
                    if await cc_btn.is_visible():
                        await cc_btn.click()
                        await page.wait_for_timeout(500)
                await cc_input.click()
                for rec in cc_list:
                    await page.keyboard.insert_text(rec)
                    await page.keyboard.press(";")
                    await page.wait_for_timeout(100)

            # Asunto
            subject_input = page.locator("input[aria-label=\"Asunto\"], input[placeholder*=\"asunto\"]").first
            await subject_input.fill(subject)
            await page.wait_for_timeout(500)

            # Adjuntar archivos si se proporcionaron
            if valid_attachments:
                attach_input = page.locator('input[type="file"]:not([accept*="image"])').first
                if await attach_input.count() > 0:
                    await attach_input.set_input_files([str(f) for f in valid_attachments])
                    await page.wait_for_timeout(2500 + 1000 * len(valid_attachments))

            # Redactar cuerpo con control de firma
            body_input = page.locator("div[aria-label=\"Cuerpo del mensaje\"], div[role=\"textbox\"]").first
            await body_input.click()

            if clear_signature:
                # Limpiar completamente cualquier contenido preexistente / firma por defecto
                await body_input.evaluate('el => { el.innerHTML = "<p><br></p>"; }')
                await body_input.click()
                await page.wait_for_timeout(200)
                await page.keyboard.insert_text(body)
            else:
                # Escribir antes de la firma existente
                await page.keyboard.press("Control+Home")
                await page.keyboard.insert_text(body + "\n\n")

            await page.wait_for_timeout(1500)

            # Enviar: verificar botón Enviar o usar Ctrl+Enter
            send_btn = page.locator('button[aria-label="Enviar"], button:has-text("Enviar")').first
            if await send_btn.is_visible():
                for _ in range(15):
                    disabled = await send_btn.get_attribute("aria-disabled")
                    if disabled != "true":
                        break
                    await page.wait_for_timeout(300)
                await send_btn.click()
            else:
                await page.keyboard.press("Control+Enter")
            await page.wait_for_timeout(4000)

            att_info = f" con {len(valid_attachments)} archivo(s) adjunto(s)" if valid_attachments else ""
            to_summary = f"{len(to_list)} destinatarios" if len(to_list) > 1 else to_list[0]
            cc_summary = f" | CC: {', '.join(cc_list)}" if cc_list else ""
            return f"✓ Correo enviado exitosamente a: {to_summary}{cc_summary} | Asunto: {subject}{att_info}"
        except Exception as e:
            return f"Error al enviar correo: {str(e)}"
        finally:
            if page:
                await page.close()
            if should_close:
                await context.close()

def _split_addrs(value: Optional[Union[str, List[str]]]) -> List[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [v.strip() for v in value if v and v.strip()]
    return [v.strip() for v in value.replace(";", ",").split(",") if v.strip()]


@mcp.tool()
async def m365_draft_email(
    body: str,
    to: Optional[Union[str, List[str]]] = None,
    cc: Optional[Union[str, List[str]]] = None,
    subject: Optional[str] = None,
    reply_to_query: Optional[str] = None,
    reply_all: bool = False,
    account: Optional[str] = None,
    clear_signature: bool = True,
) -> str:
    """Crea un BORRADOR en Outlook Web sin enviarlo (nunca pulsa Enviar).

    Sin `reply_to_query` crea un correo nuevo (requiere `to`). Con `reply_to_query` busca y abre
    ese correo y pulsa Responder (o Responder a todos si `reply_all`); `to`, `cc` y `subject`
    son entonces opcionales y se añaden/ajustan solo si se indican.

    Args:
        body: texto del mensaje (se preservan los saltos de línea).
        to: destinatario(s); obligatorio salvo que sea una respuesta.
        cc: destinatario(s) en copia (opcional).
        subject: asunto (obligatorio en correo nuevo; en respuesta solo si se quiere cambiar).
        reply_to_query: búsqueda del correo al que responder (opcional).
        reply_all: si es True responde a todos en vez de solo al remitente.
        account: id, alias o email de la cuenta M365 (opcional).
        clear_signature: si es True (por defecto) elimina la firma automática en correos nuevos.
            En respuestas se conserva el texto citado y el cuerpo se escribe encima.
    """
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    to_list = _split_addrs(to)
    cc_list = _split_addrs(cc)
    is_reply = bool(reply_to_query and reply_to_query.strip())
    if not is_reply and not to_list:
        return "Error: No se especificó ningún destinatario en 'to'."
    if not body:
        return "Error: 'body' está vacío."

    async with async_playwright() as p:
        context, should_close = await get_browser_context(p, acc)
        page = None
        try:
            page = await context.new_page()
            await navigate_and_handle_prompts(page, _MAIL_URL, timeout=35000)
            await page.wait_for_timeout(2000)

            if is_reply:
                rows = await _run_search(page, reply_to_query.strip())
                if not rows:
                    return f"Error: no se encontró ningún correo para responder: '{reply_to_query}'."
                items = page.locator('div[data-convid]' if await page.locator('div[data-convid]').count() else 'div[role="option"]')
                await items.nth(0).click()
                await page.wait_for_timeout(2500)
                label = "Responder a todos" if reply_all else "Responder"
                reply_btn = page.locator(f'button[aria-label="{label}"], button:has-text("{label}")').first
                await reply_btn.click()
                await page.wait_for_timeout(2500)
            else:
                await page.locator('button:has-text("Nuevo")').first.click()
                await page.wait_for_timeout(2500)

            if to_list:
                to_input = page.locator('div[aria-label="Para"] input, div[aria-label="Para"]').first
                await to_input.click()
                for rec in to_list:
                    await page.keyboard.insert_text(rec)
                    await page.keyboard.press(";")
                    await page.wait_for_timeout(100)

            if cc_list:
                cc_input = page.locator('div[aria-label="CC"] input, div[aria-label="CC"]').first
                if not await cc_input.is_visible():
                    cc_btn = page.locator('button:has-text("CC")').first
                    if await cc_btn.is_visible():
                        await cc_btn.click()
                        await page.wait_for_timeout(500)
                await cc_input.click()
                for rec in cc_list:
                    await page.keyboard.insert_text(rec)
                    await page.keyboard.press(";")
                    await page.wait_for_timeout(100)

            subject_input = page.locator('input[aria-label="Asunto"], input[placeholder*="asunto"]').first
            if subject is not None:
                await subject_input.fill(subject)
                await page.wait_for_timeout(500)

            body_input = page.locator('div[aria-label="Cuerpo del mensaje"], div[role="textbox"]').first
            await body_input.click()
            if clear_signature and not is_reply:
                await body_input.evaluate('el => { el.innerHTML = "<p><br></p>"; }')
                await body_input.click()
                await page.wait_for_timeout(200)
                await page.keyboard.insert_text(body)
            else:
                await page.keyboard.press("Control+Home")
                await page.keyboard.insert_text(body + "\n\n")
            await page.wait_for_timeout(1000)

            # Guardar borrador (nunca Enviar): Ctrl+S y esperar indicador "Guardado" o 3s
            await page.keyboard.press("Control+S")
            for _ in range(6):  # máx. ~3s si no aparece el indicador
                await page.wait_for_timeout(500)
                if await page.locator('text=/Guardado|Saved/').count() > 0:
                    break

            final_subject = subject
            if final_subject is None:
                try:
                    final_subject = await subject_input.input_value()
                except Exception:
                    final_subject = ""
            dest = ", ".join(to_list) if to_list else ("(destinatarios de la respuesta)" if is_reply else "")
            cc_summary = f" | CC: {', '.join(cc_list)}" if cc_list else ""
            kind = " (respuesta a todos)" if is_reply and reply_all else (" (respuesta)" if is_reply else "")
            return (f"✓ Borrador guardado (sin enviar){kind} | Para: {dest}{cc_summary} | "
                    f"Asunto: {final_subject or '(sin asunto)'}")
        except Exception as e:
            return f"Error al crear borrador: {str(e)}"
        finally:
            if page:
                await page.close()
            if should_close:
                await context.close()


@mcp.tool()
async def m365_list_files(account: Optional[str] = None) -> str:
    """Lista los archivos y documentos disponibles en el OneDrive institucional.

    Args:
        account: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto).
    """
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    async with async_playwright() as p:
        context, should_close = await get_browser_context(p, acc)
        page = None
        try:
            page = await context.new_page()
            await navigate_and_handle_prompts(page, "https://outlook.cloud.microsoft/mail/", timeout=35000)
            await page.wait_for_timeout(2000)
            
            selectors = [
                'button[aria-label="OneDrive"]',
                '#377c982d-9686-450e-9a7c-22aeaf1bc162',
                'button[title*="OneDrive"]',
                'button:has-text("OneDrive")',
                'a[aria-label="OneDrive"]'
            ]
            btn = None
            for sel in selectors:
                try:
                    btn = await page.wait_for_selector(sel, timeout=4000)
                    if btn:
                        break
                except Exception:
                    pass

            if not btn:
                return "No se pudo acceder a la pestaña de OneDrive."
            await btn.click()
            await page.wait_for_timeout(6000)

            sp_frame = None
            for f in page.frames:
                if "sharepoint.com" in f.url:
                    sp_frame = f
                    break
            
            if not sp_frame:
                return "No se pudo conectar con el explorador de archivos de SharePoint."

            base_url = sp_frame.url.split("/_layouts/")[0].rstrip("/")
            api_endpoint = f"{base_url}/_api/v2.0/me/drive/root/children"

            items = await sp_frame.evaluate("""async (url) => {
                const res = await fetch(url, {
                    headers: { "Accept": "application/json" }
                });
                if (!res.ok) return [];
                const data = await res.json();
                return data.value ? data.value.map(i => ({ name: i.name, is_folder: !!i.folder, size: i.size })) : [];
            }""", api_endpoint)

            output = [f"=== Archivos en OneDrive ({len(items)}) ==="]
            for item in items[:30]:
                t = "[Carpeta]" if item["is_folder"] else "[Archivo]"
                output.append(f"{t} {item['name']}")
            return "\n".join(output)
        finally:
            if page:
                await page.close()
            if should_close:
                await context.close()

@mcp.tool()
async def m365_sync_folders_list(path: str = "", account: Optional[str] = None) -> str:
    """Lista las subcarpetas de OneDrive dentro de `path` ("" = raíz) con su estado de
    sincronización en este equipo: [on] se sincroniza, [off] desmarcada, [partial] tiene
    subcarpetas con el estado contrario. Incluye tamaño en la nube y si existe localmente.
    `account`: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto)."""
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    with use_account(acc):
        return await _sync_folders_list(path, acc)


async def _sync_folders_list(path: str, acc: str) -> str:
    from m365_bridge.cloud import open_sharepoint_session
    from m365_bridge.selection import get_rules
    from m365_bridge.selective_dialog import human_size
    from m365_bridge.sync import list_remote_children

    cfg = get_config(acc)
    rules = get_rules(cfg)
    local = Path(cfg["sync_folder"])
    path = path.strip("/")
    async with open_sharepoint_session(acc) as s:
        items = await list_remote_children(s.client, s.drive_endpoint, path)
    folders = sorted((i for i in items if i.get("folder")), key=lambda i: i["name"].lower())
    out = [f"=== Carpetas en /{path} ({len(folders)}) ==="]
    for i in folders:
        rel = f"{path}/{i['name']}" if path else i["name"]
        local_mark = "local" if (local / rel).is_dir() else "solo nube"
        out.append(f"[{rules.state(rel)}] {rel} — {human_size(i.get('size', 0))} — {local_mark}")
    return "\n".join(out)


@mcp.tool()
async def m365_sync_folder_set(path: str, sync: bool, confirmar_borrado: bool = False,
                               account: Optional[str] = None) -> str:
    """Marca (sync=True) o desmarca (sync=False) una carpeta de OneDrive para sincronizar en
    este equipo. Desmarcar BORRA la copia local (sigue en la nube): sin
    confirmar_borrado=True solo devuelve qué se borraría. Pregúntale al usuario antes de
    confirmar. Marcar encola la descarga completa para el próximo ciclo de sync.
    `account`: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto)."""
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    with use_account(acc):
        return _sync_folder_set(path, sync, confirmar_borrado, acc)


def _sync_folder_set(path: str, sync: bool, confirmar_borrado: bool, acc: str) -> str:
    from m365_bridge.selection import (
        apply_selection, diff_selection, folder_local_size, get_rules,
    )
    from m365_bridge.selective_dialog import human_size

    cfg = get_config(acc)
    local = Path(cfg["sync_folder"])
    old = get_rules(cfg)
    new = old.copy()
    try:
        new.set_selected(path, sync)
    except ValueError as e:
        return f"Error: {e}"
    to_delete, to_fetch = diff_selection(old, new, local)
    if to_delete and not confirmar_borrado:
        lines = []
        for rel in to_delete:
            if rel.endswith("/*"):
                lines.append(f"- {rel[:-2]} (solo sus archivos sueltos)")
            else:
                size, count = folder_local_size(local / rel)
                lines.append(f"- {rel}: {count} archivos, {human_size(size)}")
        return ("NO APLICADO. Desmarcar borraría de este equipo (sigue en la nube):\n"
                + "\n".join(lines) + "\nConfirma con el usuario y repite con confirmar_borrado=True.")
    try:
        res = apply_selection(new)
    except RuntimeError as e:
        return f"No se aplicó: {e} Reintenta cuando termine el ciclo."
    msg = [f"Listo: '{path}' {'se sincroniza' if sync else 'ya no se sincroniza'}."]
    if res["deleted_local"]:
        msg.append("Borrado de este equipo: " + ", ".join(res["deleted_local"]))
    if res["queued_download"]:
        msg.append("Se descargará en el próximo ciclo: " + ", ".join(res["queued_download"]))
    return "\n".join(msg)


def _sp_item_url(drive_endpoint: str, path: str, suffix: str) -> str:
    """URL de SharePoint para un ítem por ruta (`root:/ruta:/suffix`) o la raíz."""
    from urllib.parse import quote
    path = path.strip().strip("/")
    if not path:
        return f"{drive_endpoint}/root{('/' + suffix) if suffix else ''}"
    return f"{drive_endpoint}/root:/{quote(path)}:{('/' + suffix) if suffix else ''}"


@mcp.tool()
async def m365_sharepoint_list(site_url: str, path: str = "", account: Optional[str] = None) -> str:
    """Lista archivos y carpetas de la biblioteca de documentos de un sitio SharePoint
    (p. ej. https://tenant.sharepoint.com/sites/MiSitio) dentro de `path` ("" = raíz).
    `account`: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto)."""
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    from m365_bridge.cloud import open_sharepoint_site_session
    try:
        async with open_sharepoint_site_session(site_url, acc) as s:
            url = _sp_item_url(s.drive_endpoint, path, "children")
            items: List[Dict[str, Any]] = []
            while url:
                r = await s.client.get(url)
                if r.status_code != 200:
                    return f"Error: HTTP {r.status_code} al listar '/{path.strip('/')}'."
                data = r.json()
                items.extend(data.get("value", []))
                url = data.get("@odata.nextLink")
    except (RuntimeError, ValueError) as e:
        return f"Error: {e}"
    out = [f"=== {site_url.rstrip('/')} /{path.strip('/')} ({len(items)}) ==="]
    for i in items:
        if i.get("folder") is not None:
            out.append(f"[Carpeta] {i['name']}")
        else:
            out.append(f"[Archivo] {i['name']} ({i.get('size', 0)} bytes)")
    return "\n".join(out)


@mcp.tool()
async def m365_sharepoint_download(site_url: str, remote_path: str, local_path: str,
                                   account: Optional[str] = None) -> str:
    """Descarga un archivo de la biblioteca de un sitio SharePoint a `local_path`
    (crea las carpetas padre si faltan).
    `account`: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto)."""
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    if not remote_path.strip().strip("/"):
        return "Error: remote_path vacío."
    from m365_bridge.cloud import open_sharepoint_site_session
    try:
        async with open_sharepoint_site_session(site_url, acc) as s:
            r = await s.client.get(_sp_item_url(s.drive_endpoint, remote_path, "content"))
            if r.status_code != 200:
                return f"Error: HTTP {r.status_code} al descargar '{remote_path}'."
            content = r.content
    except (RuntimeError, ValueError) as e:
        return f"Error: {e}"
    dest = Path(local_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(content)
    return f"Descargado '{remote_path}' -> {dest} ({len(content)} bytes)"


@mcp.tool()
async def m365_sharepoint_upload(site_url: str, local_path: str, remote_path: str,
                                 account: Optional[str] = None) -> str:
    """Sube (o actualiza) `local_path` en `remote_path` de la biblioteca de un sitio SharePoint
    (PUT simple, pensado para archivos de hasta ~250 MB).
    `account`: id, alias o email de la cuenta M365 (opcional; por defecto la cuenta por defecto)."""
    try:
        acc = _resolve_account(account)
    except ValueError as e:
        return f"Error: {e}"
    src = Path(local_path)
    if not src.is_file():
        return f"Error: no existe el archivo local {local_path!r}."
    if not remote_path.strip().strip("/"):
        return "Error: remote_path vacío."
    from urllib.parse import quote, urlparse
    from m365_bridge.cloud import open_sharepoint_site_session
    data = src.read_bytes()
    try:
        async with open_sharepoint_site_session(site_url, acc) as s:
            digest = None
            try:
                r_ctx = await s.client.post(
                    f"{s.site_url}/_api/contextinfo",
                    headers={"Accept": "application/json;odata=verbose"},
                )
                if r_ctx.status_code == 200:
                    digest = (
                        r_ctx.json()
                        .get("d", {})
                        .get("GetContextWebInformation", {})
                        .get("FormDigestValue")
                    )
            except Exception:
                pass
            # Intentar primero vía SharePoint REST v1 (_api/web/.../Files/add), que acepta cookies + X-RequestDigest
            # donde _api/v2.0 PUT suele devolver 401/403 en bibliotecas de sitios SharePoint.
            uploaded = False
            if digest:
                try:
                    r_root = await s.client.get(f"{s.drive_endpoint}/root?$select=webUrl")
                    if r_root.status_code == 200 and r_root.json().get("webUrl"):
                        root_path = urlparse(r_root.json()["webUrl"]).path.rstrip("/")
                        clean_rel = remote_path.strip("/")
                        parent_rel, _, fname = clean_rel.rpartition("/")
                        folder_srv = f"{root_path}/{parent_rel}" if parent_rel else root_path
                        v1_url = (
                            f"{s.site_url}/_api/web/GetFolderByServerRelativeUrl("
                            f"'{quote(folder_srv)}')/Files/add(url='{quote(fname)}',overwrite=true)"
                        )
                        r_v1 = await s.client.post(
                            v1_url,
                            content=data,
                            headers={
                                "Accept": "application/json;odata=verbose",
                                "Content-Type": "application/octet-stream",
                                "X-RequestDigest": digest,
                            },
                        )
                        if r_v1.status_code in (200, 201):
                            uploaded = True
                except Exception:
                    pass
            if not uploaded:
                headers = {"Content-Type": "application/octet-stream"}
                if digest:
                    headers["X-RequestDigest"] = digest
                r = await s.client.put(
                    _sp_item_url(s.drive_endpoint, remote_path, "content"),
                    content=data,
                    headers=headers,
                )
                if r.status_code not in (200, 201):
                    return f"Error: HTTP {r.status_code} al subir '{remote_path}'."
    except (RuntimeError, ValueError) as e:
        return f"Error: {e}"
    return f"Subido {src} -> '{remote_path}' ({len(data)} bytes)"


if __name__ == "__main__":
    mcp.run()
