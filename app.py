#!/usr/bin/env python3
"""
IdeiaPronta Studio — Sistema Completo de Captação, CRM, Micro-Teste, Pagamento Pix
e Prospecção B2B Legal com Disparos Automáticos Controlados (100% Grátis + LGPD).
"""

import csv
import hashlib
import io
import json
import os
import secrets
import smtplib
import sqlite3
import threading
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import requests

from pix_brcode import generate_pix_brcode

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "ideias.db")
PORT = int(os.environ.get("PORT", "8800"))

DEFAULT_SETTINGS = {
    "brand_name": "IdeiaPronta Studio",
    "brand_tagline": "Tenha seu site ou sistema profissional por uma assinatura mensal acessível — teste grátis antes de assinar!",
    "owner_whatsapp": "",
    "public_url": f"http://localhost:{PORT}",
    "admin_password_hash": hashlib.sha256("admin123".encode()).hexdigest(),
    "pix_key": "",
    "pix_name": "IDEIAPRONTA STUDIO",
    "pix_city": "SAO PAULO",
    "smtp_host": "smtp.gmail.com",
    "smtp_port": "587",
    "smtp_user": "",
    "smtp_pass": "",
    "smtp_from_name": "IdeiaPronta Studio",
    "campaign_subject": "Site profissional para a {empresa} sem entrada (teste grátis antes de assinar)",
    "campaign_body": (
        "Olá, {nome}!\n\n"
        "Vi o perfil comercial da {empresa} e trabalho criando sites, cardápios e sistemas no modelo de assinatura mensal — sem precisar pagar caro de entrada.\n\n"
        "Funciona assim: você envia sua ideia grátis, eu crio um micro-teste real para você testar no celular, e se gostar, você ativa sua assinatura mensal com hospedagem e suporte inclusos.\n\n"
        "Envie sua ideia em menos de 1 minuto aqui:\n{link_oferta}\n\n"
        "Abraço,\n{marca}"
    ),
    "campaign_delay_sec": "25",
    "campaign_daily_limit": "40",
}

SESSIONS = {}  # token -> expiry_ts
CAMPAIGN_LOCK = threading.Lock()
CAMPAIGN_STATE = {
    "running": False,
    "sent_today": 0,
    "last_status": "Parada",
    "last_sent_at": "",
}


def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.executescript("""
    CREATE TABLE IF NOT EXISTS settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS projects (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token TEXT UNIQUE NOT NULL,
        client_name TEXT NOT NULL,
        company TEXT DEFAULT '',
        email TEXT NOT NULL,
        phone TEXT NOT NULL,
        category TEXT DEFAULT 'Site Profissional',
        idea TEXT NOT NULL,
        status TEXT DEFAULT 'nova',
        price REAL DEFAULT 0,
        preview_url TEXT DEFAULT '',
        preview_html TEXT DEFAULT '',
        payment_link TEXT DEFAULT '',
        client_feedback TEXT DEFAULT '',
        pix_reported INTEGER DEFAULT 0,
        lgpd_consent INTEGER DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS leads (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT DEFAULT '',
        company TEXT DEFAULT '',
        email TEXT UNIQUE NOT NULL,
        phone TEXT DEFAULT '',
        source TEXT DEFAULT 'manual',
        status TEXT DEFAULT 'pendente',
        unsub_token TEXT UNIQUE NOT NULL,
        last_error TEXT DEFAULT '',
        sent_at TEXT DEFAULT '',
        created_at TEXT NOT NULL
    );
    """)
    for k, v in DEFAULT_SETTINGS.items():
        cur.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
    # Migração segura para colunas de assinatura recorrente
    cols = {r[1] for r in cur.execute("PRAGMA table_info(projects)").fetchall()}
    for col_name, col_def in [
        ("billing_cycle", "TEXT DEFAULT 'mensal'"),
        ("sub_status", "TEXT DEFAULT 'trial'"),
        ("next_due_date", "TEXT DEFAULT ''"),
        ("months_paid", "INTEGER DEFAULT 0"),
    ]:
        if col_name not in cols:
            cur.execute(f"ALTER TABLE projects ADD COLUMN {col_name} {col_def}")
    conn.commit()
    conn.close()


def refresh_expired_subscriptions():
    """Marca automaticamente assinaturas vencidas quando passa da data next_due_date."""
    today = time.strftime("%Y-%m-%d")
    conn = get_db()
    conn.execute(
        "UPDATE projects SET sub_status = 'vencida', status = 'vencida' WHERE sub_status = 'ativa' AND next_due_date != '' AND next_due_date < ?",
        (today,),
    )
    conn.commit()
    conn.close()


def get_settings():
    conn = get_db()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    s = dict(DEFAULT_SETTINGS)
    for r in rows:
        s[r["key"]] = r["value"]
    return s


def save_settings(updates: dict):
    conn = get_db()
    for k, v in updates.items():
        if k == "admin_new_password" and str(v).strip():
            h = hashlib.sha256(str(v).strip().encode()).hexdigest()
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", ("admin_password_hash", h))
        elif k in DEFAULT_SETTINGS and k != "admin_password_hash":
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (k, str(v)))
    conn.commit()
    conn.close()


def send_email_smtp(to_email: str, subject: str, text_body: str, html_body: str = ""):
    s = get_settings()
    host = s.get("smtp_host", "").strip()
    port = int(s.get("smtp_port", "587") or 587)
    user = s.get("smtp_user", "").strip()
    pwd = s.get("smtp_pass", "").strip()
    from_name = s.get("smtp_from_name", s.get("brand_name", "IdeiaPronta Studio")).strip()

    if not host or not user or not pwd:
        return False, "SMTP não configurado (preencha em Configurações com seu Gmail App Password ou Brevo grátis)."

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"{from_name} <{user}>"
    msg["To"] = to_email
    msg.attach(MIMEText(text_body, "plain", "utf-8"))
    if html_body:
        msg.attach(MIMEText(html_body, "html", "utf-8"))

    try:
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=15)
        else:
            server = smtplib.SMTP(host, port, timeout=15)
            server.ehlo()
            server.starttls()
        server.login(user, pwd)
        server.sendmail(user, [to_email], msg.as_string())
        server.quit()
        return True, "Enviado com sucesso"
    except Exception as e:
        return False, f"Erro SMTP: {str(e)[:180]}"


def search_public_businesses_osm(city: str, niche: str, limit: int = 30):
    """
    Busca 100% GRATUITA e LEGAL de empresas públicas cadastradas no OpenStreetMap (Overpass API)
    que divulgaram e-mail comercial público!
    """
    niche_map = {
        "barbearia": '["shop"~"hairdresser|beauty"]',
        "salao": '["shop"~"hairdresser|beauty"]',
        "restaurante": '["amenity"~"restaurant|fast_food|cafe"]',
        "pizzaria": '["amenity"~"restaurant|fast_food"]',
        "dentista": '["amenity"~"dentist|clinic"]',
        "clinica": '["amenity"~"clinic|doctors|dentist|veterinary"]',
        "oficina": '["shop"~"car_repair|tyres|car"]',
        "academia": '["leisure"~"fitness_centre|sports_centre"]',
        "loja": '["shop"]',
        "hotel": '["tourism"~"hotel|guest_house|hostel"]',
    }
    key = niche.strip().lower()
    tag_filter = niche_map.get(key, '["name"]')

    # 1. Geocodifica a cidade via Nominatim (público e grátis)
    geo = requests.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": f"{city}, Brasil", "format": "json", "limit": 1},
        headers={"User-Agent": "IdeiaProntaStudio/1.0 (local B2B directory)"},
        timeout=12,
    )
    if geo.status_code != 200 or not geo.json():
        return [], f"Cidade '{city}' não encontrada no OpenStreetMap."
    box = geo.json()[0]["boundingbox"]  # [south, north, west, east]
    south, north, west, east = box[0], box[1], box[2], box[3]

    # 2. Busca estabelecimentos com e-mail comercial público dentro do bounding box
    query = f"""
    [out:json][timeout:20];
    (
      node{tag_filter}["email"]({south},{west},{north},{east});
      node{tag_filter}["contact:email"]({south},{west},{north},{east});
      way{tag_filter}["email"]({south},{west},{north},{east});
      way{tag_filter}["contact:email"]({south},{west},{north},{east});
    );
    out center {limit};
    """
    ov = requests.post(
        "https://overpass-api.de/api/interpreter",
        data={"data": query},
        headers={"User-Agent": "IdeiaProntaStudio/1.0"},
        timeout=25,
    )
    if ov.status_code != 200:
        return [], f"Overpass API ocupada (HTTP {ov.status_code}). Tente novamente em alguns segundos."

    results = []
    seen = set()
    for el in ov.json().get("elements", []):
        tags = el.get("tags", {})
        em = (tags.get("email") or tags.get("contact:email") or "").strip().lower()
        if not em or "@" not in em or em in seen:
            continue
        seen.add(em)
        company = tags.get("name") or f"Empresa ({niche})"
        phone = tags.get("phone") or tags.get("contact:phone") or tags.get("contact:whatsapp") or ""
        results.append({
            "name": company,
            "company": company,
            "email": em,
            "phone": phone,
            "source": f"OSM ({city}/{niche})",
        })
    return results, ""


def build_campaign_email_html(nome: str, empresa: str, marca: str, body: str, offer_url: str, unsub_url: str) -> str:
    paragraphs = "".join(
        f"<p style='margin:0 0 12px 0;font-size:15px;line-height:1.6;color:#334155'>{line}</p>"
        for line in body.split("\n") if line.strip()
    )
    return f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#0f172a;font-family:'Segoe UI',Arial,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#0f172a;padding:24px 12px;">
<tr><td align="center">
<table width="600" cellpadding="0" cellspacing="0" style="max-width:600px;width:100%;background:#ffffff;border-radius:18px;overflow:hidden;box-shadow:0 20px 50px rgba(0,0,0,0.35);">
  <!-- BANNER TOPO -->
  <tr>
    <td style="background:linear-gradient(135deg,#1d4ed8 0%,#7c3aed 100%);padding:34px 28px;text-align:center;color:#ffffff;">
      <div style="display:inline-block;background:rgba(255,255,255,0.18);padding:5px 14px;border-radius:999px;font-size:12px;font-weight:700;letter-spacing:0.5px;margin-bottom:12px;">
        ✨ {marca} · SEM RISCO
      </div>
      <h1 style="margin:0;font-size:26px;line-height:1.2;font-weight:800;color:#ffffff;">
        Site profissional para a {empresa} — teste grátis antes de assinar!
      </h1>
      <p style="margin:10px 0 0 0;font-size:14.5px;color:#e0e7ff;">
        Sem custo alto de entrada. Teste seu micro-teste real e, se gostar, mantenha no ar por assinatura mensal.
      </p>
    </td>
  </tr>
  <!-- CORPO -->
  <tr>
    <td style="padding:28px 28px 18px 28px;">
      {paragraphs}
      <!-- 3 PASSOS VISUAIS -->
      <table width="100%" cellpadding="0" cellspacing="0" style="margin:18px 0;background:#f8fafc;border:1px solid #e2e8f0;border-radius:12px;">
        <tr>
          <td style="padding:14px 16px;font-size:13.5px;color:#1e293b;">
            <div style="margin-bottom:8px;"><strong>1️⃣ Envie sua ideia grátis</strong> — em menos de 1 minuto.</div>
            <div style="margin-bottom:8px;"><strong>2️⃣ Receba seu Micro-Teste</strong> — link exclusivo para testar de verdade.</div>
            <div><strong>3️⃣ Assine só se gostar</strong> — mensalidade acessível via Pix ou cartão com suporte incluso.</div>
          </td>
        </tr>
      </table>
      <!-- BOTÃO CTA -->
      <div style="text-align:center;margin:24px 0 10px 0;">
        <a href="{offer_url}" style="display:inline-block;background:linear-gradient(135deg,#16a34a,#22c55e);color:#ffffff;padding:15px 30px;border-radius:12px;text-decoration:none;font-weight:800;font-size:16px;box-shadow:0 8px 20px rgba(22,163,74,0.35);">
          🚀 Enviar Minha Ideia Grátis
        </a>
      </div>
    </td>
  </tr>
  <!-- RODAPÉ LGPD -->
  <tr>
    <td style="background:#f1f5f9;padding:16px 24px;text-align:center;font-size:11.5px;color:#64748b;border-top:1px solid #e2e8f0;">
      Enviado por <strong>{marca}</strong> · Contato comercial B2B (LGPD).<br/>
      Não quer mais receber nossos e-mails? <a href="{unsub_url}" style="color:#475569;">Descadastrar em 1 clique</a>.
    </td>
  </tr>
</table>
</td></tr></table>
</body></html>"""


def build_microtest_email_html(client_name: str, marca: str, pid: int, price: float, test_link: str, mode: str = "teste", due_date: str = "") -> str:
    if mode == "ativa":
        banner_bg = "linear-gradient(135deg,#15803d,#22c55e)"
        title = f"Assinatura ativa! Projeto #{pid}"
        sub = f"Obrigado, {client_name}! Próximo vencimento: {due_date}"
        cta = "✅ Acessar Meu Projeto"
    elif mode == "renovacao":
        banner_bg = "linear-gradient(135deg,#d97706,#f59e0b)"
        title = f"Renovação da sua assinatura — Projeto #{pid}"
        sub = f"Valor da mensalidade: R$ {price:.2f}".replace(".", ",") + (f" · Vencimento: {due_date}" if due_date else "")
        cta = "💚 Renovar Assinatura via Pix"
    else:
        banner_bg = "linear-gradient(135deg,#2563eb,#7c3aed)"
        title = f"Seu Micro-Teste está pronto, {client_name}!"
        sub = f"Projeto #{pid} · Assinatura mensal: R$ {price:.2f}/mês".replace(".", ",")
        cta = "🧪 Abrir Meu Micro-Teste Agora"
    return f"""<!DOCTYPE html>
<html><body style="margin:0;padding:0;background:#0f172a;font-family:'Segoe UI',Arial,sans-serif;">
<table width="100%" cellpadding="0" cellspacing="0" style="background:#0f172a;padding:24px 12px;">
<tr><td align="center">
<table width="580" cellpadding="0" cellspacing="0" style="max-width:580px;width:100%;background:#ffffff;border-radius:18px;overflow:hidden;">
  <tr><td style="background:{banner_bg};padding:32px 24px;text-align:center;color:#fff;">
    <div style="font-size:12px;font-weight:700;opacity:0.9;margin-bottom:8px;">🚀 {marca}</div>
    <h1 style="margin:0;font-size:24px;font-weight:800;">{title}</h1>
    <p style="margin:8px 0 0 0;font-size:14px;opacity:0.95;">{sub}</p>
  </td></tr>
  <tr><td style="padding:26px;text-align:center;color:#334155;font-size:15px;line-height:1.6;">
    <p style="margin:0 0 20px 0;">Clique no botão abaixo para visualizar no seu celular ou computador.</p>
    <a href="{test_link}" style="display:inline-block;background:#16a34a;color:#fff;padding:14px 28px;border-radius:12px;text-decoration:none;font-weight:800;font-size:15.5px;">{cta}</a>
  </td></tr>
</table>
</td></tr></table>
</body></html>"""


def campaign_worker():
    """Disparador automático controlado (respeita intervalo anti-spam, limite diário e LGPD)."""
    while True:
        with CAMPAIGN_LOCK:
            running = CAMPAIGN_STATE["running"]
        if not running:
            time.sleep(1.0)
            continue

        s = get_settings()
        daily_limit = int(s.get("campaign_daily_limit", "40") or 40)
        delay_sec = max(10, int(s.get("campaign_delay_sec", "25") or 25))

        with CAMPAIGN_LOCK:
            if CAMPAIGN_STATE["sent_today"] >= daily_limit:
                CAMPAIGN_STATE["running"] = False
                CAMPAIGN_STATE["last_status"] = f"Limite diário ({daily_limit}) atingido — pausada automaticamente."
                continue

        conn = get_db()
        lead = conn.execute("SELECT * FROM leads WHERE status = 'pendente' ORDER BY id ASC LIMIT 1").fetchone()
        if not lead:
            conn.close()
            with CAMPAIGN_LOCK:
                CAMPAIGN_STATE["running"] = False
                CAMPAIGN_STATE["last_status"] = "Todos os leads pendentes foram enviados!"
            continue

        pub = s.get("public_url", f"http://localhost:{PORT}").rstrip("/")
        unsub_url = f"{pub}/descadastrar/{lead['unsub_token']}"
        offer_url = f"{pub}/"
        nome = lead["name"] or lead["company"] or "tudo bem"
        empresa = lead["company"] or lead["name"] or "sua empresa"
        marca = s.get("brand_name", "IdeiaPronta Studio")

        subj = s["campaign_subject"].replace("{nome}", nome).replace("{empresa}", empresa).replace("{marca}", marca)
        body = (
            s["campaign_body"]
            .replace("{nome}", nome)
            .replace("{empresa}", empresa)
            .replace("{link_oferta}", offer_url)
            .replace("{marca}", marca)
        )
        body_full = body + f"\n\n---\nCaso não queira mais receber este contato comercial, descadastre-se em 1 clique: {unsub_url}"
        html_body = build_campaign_email_html(nome, empresa, marca, body, offer_url, unsub_url)

        ok, msg = send_email_smtp(lead["email"], subj, body_full, html_body)
        now_str = time.strftime("%d/%m/%Y %H:%M")
        if ok:
            conn.execute("UPDATE leads SET status = 'enviado', sent_at = ?, last_error = '' WHERE id = ?", (now_str, lead["id"]))
            with CAMPAIGN_LOCK:
                CAMPAIGN_STATE["sent_today"] += 1
                CAMPAIGN_STATE["last_sent_at"] = now_str
                CAMPAIGN_STATE["last_status"] = f"Enviado para {lead['email']}"
        else:
            conn.execute("UPDATE leads SET status = 'erro', last_error = ? WHERE id = ?", (msg, lead["id"]))
            with CAMPAIGN_LOCK:
                CAMPAIGN_STATE["last_status"] = msg
                if "não configurado" in msg.lower():
                    CAMPAIGN_STATE["running"] = False
        conn.commit()
        conn.close()

        end = time.time() + delay_sec
        while time.time() < end:
            with CAMPAIGN_LOCK:
                if not CAMPAIGN_STATE["running"]:
                    break
            time.sleep(0.5)


class AppHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return

    def _send_json(self, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, html_str, status=200):
        raw = html_str.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_file(self, filename):
        path = os.path.join(BASE_DIR, "templates", filename)
        if not os.path.isfile(path):
            path = os.path.join(BASE_DIR, filename)
        if not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as f:
            raw = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _is_admin(self):
        token = self.headers.get("X-Admin-Token", "")
        exp = SESSIONS.get(token, 0)
        return exp > time.time()

    def do_GET(self):
        p = urlparse(self.path).path

        if p in ("/", "/index.html"):
            self._send_file("landing.html")
        elif p in ("/admin", "/admin/"):
            self._send_file("admin.html")
        elif p.startswith("/teste/"):
            self._send_file("teste.html")
        elif p.startswith("/preview/"):
            tok = p.split("/preview/", 1)[1].strip("/")
            conn = get_db()
            row = conn.execute("SELECT preview_html, client_name FROM projects WHERE token = ?", (tok,)).fetchone()
            conn.close()
            if not row or not row["preview_html"].strip():
                self._send_html("<html><body style='font-family:sans-serif;padding:40px;text-align:center'><h2>Micro-teste ainda não publicado</h2><p>Aguarde o criador enviar a prévia do seu projeto.</p></body></html>", 404)
            else:
                self._send_html(row["preview_html"])
        elif p.startswith("/descadastrar/"):
            tok = p.split("/descadastrar/", 1)[1].strip("/")
            conn = get_db()
            conn.execute("UPDATE leads SET status = 'descadastrado' WHERE unsub_token = ?", (tok,))
            conn.commit()
            conn.close()
            self._send_html(
                "<html><body style='font-family:Segoe UI,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;height:100vh'>"
                "<div style='background:#1e293b;padding:32px;border-radius:16px;text-align:center;max-width:420px'>"
                "<h2>✅ Descadastro confirmado</h2><p>Seu e-mail foi removido da nossa lista e você não receberá mais mensagens.</p></div></body></html>"
            )
        elif p == "/api/public/brand":
            s = get_settings()
            self._send_json({
                "brand_name": s["brand_name"],
                "brand_tagline": s["brand_tagline"],
                "owner_whatsapp": s["owner_whatsapp"],
            })
        elif p.startswith("/api/public/project/"):
            refresh_expired_subscriptions()
            tok = p.split("/api/public/project/", 1)[1].strip("/")
            conn = get_db()
            row = conn.execute("SELECT * FROM projects WHERE token = ?", (tok,)).fetchone()
            conn.close()
            if not row:
                self._send_json({"error": "Projeto não encontrado"}, 404)
                return
            s = get_settings()
            proj = dict(row)
            pub = s.get("public_url", f"http://localhost:{PORT}").rstrip("/")
            effective_preview = proj["preview_url"] or (f"{pub}/preview/{tok}" if proj["preview_html"].strip() else "")
            pix_code = ""
            if s.get("pix_key") and proj["price"] > 0:
                pix_code = generate_pix_brcode(
                    s["pix_key"], s.get("pix_name", s["brand_name"]), s.get("pix_city", "SAO PAULO"),
                    amount=proj["price"], txid=f"PROJ{proj['id']}"
                )
            self._send_json({
                "brand_name": s["brand_name"],
                "owner_whatsapp": s["owner_whatsapp"],
                "project": {
                    "id": proj["id"],
                    "token": proj["token"],
                    "client_name": proj["client_name"],
                    "company": proj["company"],
                    "category": proj["category"],
                    "idea": proj["idea"],
                    "status": proj["status"],
                    "sub_status": proj.get("sub_status") or "trial",
                    "billing_cycle": proj.get("billing_cycle") or "mensal",
                    "next_due_date": proj.get("next_due_date") or "",
                    "months_paid": int(proj.get("months_paid") or 0),
                    "price": proj["price"],
                    "effective_preview": effective_preview,
                    "has_inline_html": bool(proj["preview_html"].strip()),
                    "payment_link": proj["payment_link"],
                    "pix_code": pix_code,
                    "pix_key": s.get("pix_key", ""),
                    "pix_reported": bool(proj["pix_reported"]),
                    "client_feedback": proj["client_feedback"],
                    "created_at": proj["created_at"],
                },
            })
        elif p == "/api/admin/campaign-preview":
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            s = get_settings()
            pub = s.get("public_url", f"http://localhost:{PORT}").rstrip("/")
            marca = s.get("brand_name", "IdeiaPronta Studio")
            body = (
                s["campaign_body"]
                .replace("{nome}", "Carlos")
                .replace("{empresa}", "Barbearia Corte Fino")
                .replace("{link_oferta}", f"{pub}/")
                .replace("{marca}", marca)
            )
            html = build_campaign_email_html("Carlos", "Barbearia Corte Fino", marca, body, f"{pub}/", f"{pub}/descadastrar/exemplo")
            self._send_html(html)
        elif p == "/api/admin/dashboard":
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            refresh_expired_subscriptions()
            conn = get_db()
            projects = [dict(r) for r in conn.execute("SELECT * FROM projects ORDER BY id DESC").fetchall()]
            leads = [dict(r) for r in conn.execute("SELECT * FROM leads ORDER BY id DESC LIMIT 200").fetchall()]
            conn.close()
            s = get_settings()
            safe_settings = {k: v for k, v in s.items() if k != "admin_password_hash"}
            with CAMPAIGN_LOCK:
                camp = dict(CAMPAIGN_STATE)
            active_subs = [pr for pr in projects if pr.get("sub_status") == "ativa"]
            mrr = sum(float(pr["price"] or 0) for pr in active_subs)
            self._send_json({
                "stats": {
                    "total_projects": len(projects),
                    "new_projects": sum(1 for pr in projects if pr["status"] == "nova"),
                    "testing": sum(1 for pr in projects if pr["status"] in ("teste_enviado", "aguardando_pix", "vencida")),
                    "active_subs": len(active_subs),
                    "mrr": mrr,
                    "leads_total": len(leads),
                    "leads_pending": sum(1 for l in leads if l["status"] == "pendente"),
                    "leads_sent": sum(1 for l in leads if l["status"] == "enviado"),
                },
                "projects": projects,
                "leads": leads,
                "settings": safe_settings,
                "campaign": camp,
            })
        else:
            self.send_error(404)

    def do_POST(self):
        p = urlparse(self.path).path
        data = self._read_json()

        # 1. Cliente envia nova ideia (PÚBLICO)
        if p == "/api/public/ideas":
            name = (data.get("client_name") or "").strip()
            company = (data.get("company") or "").strip()
            email = (data.get("email") or "").strip().lower()
            phone = (data.get("phone") or "").strip()
            category = (data.get("category") or "Site Profissional").strip()
            idea = (data.get("idea") or "").strip()
            consent = 1 if data.get("lgpd_consent") else 0

            if not name or not email or "@" not in email or not phone or not idea:
                self._send_json({"error": "Preencha nome, e-mail válido, WhatsApp e sua ideia."}, 400)
                return
            if not consent:
                self._send_json({"error": "Confirme o consentimento de contato (LGPD)."}, 400)
                return

            tok = secrets.token_urlsafe(8)
            now = time.strftime("%d/%m/%Y %H:%M")
            conn = get_db()
            cur = conn.execute(
                """INSERT INTO projects (token, client_name, company, email, phone, category, idea, status, lgpd_consent, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'nova', 1, ?, ?)""",
                (tok, name, company, email, phone, category, idea, now, now),
            )
            pid = cur.lastrowid
            conn.commit()
            conn.close()

            s = get_settings()
            pub = s.get("public_url", f"http://localhost:{PORT}").rstrip("/")
            track_url = f"{pub}/teste/{tok}"
            # Tenta enviar confirmação automática por e-mail (não bloqueia se SMTP não configurado)
            threading.Thread(
                target=send_email_smtp,
                args=(
                    email,
                    f"Recebemos sua ideia #{pid} — {s['brand_name']}",
                    f"Olá, {name}!\n\nRecebemos sua ideia com sucesso. Vamos analisar e montar seu micro-teste exclusivo.\n\nAcompanhe e teste por este link: {track_url}\n\n{s['brand_name']}",
                ),
                daemon=True,
            ).start()

            self._send_json({"ok": True, "id": pid, "token": tok, "track_url": f"/teste/{tok}"})

        # 2. Cliente informa pagamento Pix ou pede ajuste na página do micro-teste (PÚBLICO)
        elif p.startswith("/api/public/project/") and p.endswith("/feedback"):
            tok = p.split("/api/public/project/", 1)[1].rsplit("/feedback", 1)[0].strip("/")
            fb = (data.get("feedback") or "").strip()[:800]
            conn = get_db()
            conn.execute("UPDATE projects SET client_feedback = ?, updated_at = ? WHERE token = ?", (fb, time.strftime("%d/%m/%Y %H:%M"), tok))
            conn.commit()
            conn.close()
            self._send_json({"ok": True})

        elif p.startswith("/api/public/project/") and p.endswith("/confirm-pix"):
            tok = p.split("/api/public/project/", 1)[1].rsplit("/confirm-pix", 1)[0].strip("/")
            conn = get_db()
            conn.execute(
                "UPDATE projects SET pix_reported = 1, status = 'aguardando_pix', updated_at = ? WHERE token = ?",
                (time.strftime("%d/%m/%Y %H:%M"), tok),
            )
            conn.commit()
            conn.close()
            self._send_json({"ok": True})

        # 3. Login Admin
        elif p == "/api/admin/login":
            pwd = (data.get("password") or "").strip()
            s = get_settings()
            if hashlib.sha256(pwd.encode()).hexdigest() == s["admin_password_hash"]:
                tok = secrets.token_hex(24)
                SESSIONS[tok] = time.time() + 86400 * 7
                self._send_json({"ok": True, "token": tok})
            else:
                self._send_json({"error": "Senha incorreta."}, 401)

        # 4. Atualizar projeto e enviar micro-teste automaticamente (ADMIN)
        elif p.startswith("/api/admin/projects/"):
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            pid = int(p.split("/api/admin/projects/", 1)[1].strip("/"))
            now = time.strftime("%d/%m/%Y %H:%M")
            conn = get_db()
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone()
            if not row:
                conn.close()
                self._send_json({"error": "Projeto não encontrado"}, 404)
                return

            status = data.get("status", row["status"])
            price = float(data.get("price", row["price"]) or 0)
            billing_cycle = (data.get("billing_cycle", row["billing_cycle"]) or "mensal").strip()
            preview_url = (data.get("preview_url", row["preview_url"]) or "").strip()
            preview_html = data.get("preview_html", row["preview_html"]) or ""
            payment_link = (data.get("payment_link", row["payment_link"]) or "").strip()
            sub_status = row["sub_status"] or "trial"
            next_due_date = row["next_due_date"] or ""
            months_paid = int(row["months_paid"] or 0)
            pix_reported = int(row["pix_reported"] or 0)
            action_mode = data.get("sub_action", "")

            if action_mode == "activate_month":
                days = 30 if billing_cycle == "mensal" else (90 if billing_cycle == "trimestral" else 365)
                next_due_date = time.strftime("%Y-%m-%d", time.localtime(time.time() + days * 86400))
                sub_status = "ativa"
                status = "pago"
                months_paid += 1
                pix_reported = 0
            elif action_mode == "pause_sub":
                sub_status = "vencida"
                status = "vencida"

            conn.execute(
                """UPDATE projects SET status=?, price=?, billing_cycle=?, sub_status=?, next_due_date=?, months_paid=?, pix_reported=?, preview_url=?, preview_html=?, payment_link=?, updated_at=? WHERE id=?""",
                (status, price, billing_cycle, sub_status, next_due_date, months_paid, pix_reported, preview_url, preview_html, payment_link, now, pid),
            )
            conn.commit()
            updated = dict(conn.execute("SELECT * FROM projects WHERE id = ?", (pid,)).fetchone())
            conn.close()

            email_status = ""
            if data.get("notify_email"):
                s = get_settings()
                pub = s.get("public_url", f"http://localhost:{PORT}").rstrip("/")
                test_link = f"{pub}/teste/{updated['token']}"
                due_br = "/".join(reversed(next_due_date.split("-"))) if next_due_date else ""
                if action_mode == "activate_month":
                    subj = f"Assinatura ativa! Projeto #{pid} — {s['brand_name']}"
                    body = f"Olá, {updated['client_name']}!\n\nSua assinatura foi ativada/renovada com sucesso!\nPróximo vencimento: {due_br}\nAcesse seu projeto: {test_link}\n\n{s['brand_name']}"
                    html_m = build_microtest_email_html(updated["client_name"], s["brand_name"], pid, price, test_link, mode="ativa", due_date=due_br)
                elif action_mode == "remind_renewal":
                    subj = f"Lembrete de renovação — Projeto #{pid} ({s['brand_name']})"
                    body = f"Olá, {updated['client_name']}!\n\nSua assinatura ({billing_cycle}, R$ {price:.2f}) está pronta para renovação.\nRenove via Pix neste link: {test_link}\n\n{s['brand_name']}"
                    html_m = build_microtest_email_html(updated["client_name"], s["brand_name"], pid, price, test_link, mode="renovacao", due_date=due_br)
                else:
                    subj = f"Seu micro-teste está pronto! Projeto #{pid} — {s['brand_name']}"
                    body = (
                        f"Olá, {updated['client_name']}!\n\n"
                        f"Criamos o micro-teste da sua ideia para você experimentar agora:\n{test_link}\n\n"
                        f"Plano {billing_cycle}: R$ {price:.2f}/mês (com hospedagem e suporte inclusos).\n"
                        f"Se gostar, ative sua assinatura direto na página!\n\n{s['brand_name']}"
                    )
                    html_m = build_microtest_email_html(updated["client_name"], s["brand_name"], pid, price, test_link, mode="teste")
                ok, msg = send_email_smtp(updated["email"], subj, body, html_m)
                email_status = msg

            self._send_json({"ok": True, "project": updated, "email_status": email_status})

        # 5. Leads: adicionar manual / importar CSV / buscar empresas públicas OSM (ADMIN)
        elif p == "/api/admin/leads/add":
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            items = data.get("leads") or []
            if data.get("csv_text"):
                reader = csv.reader(io.StringIO(data["csv_text"]))
                for row in reader:
                    if not row:
                        continue
                    row = [c.strip() for c in row]
                    em = next((c for c in row if "@" in c), "")
                    if em:
                        items.append({"name": row[0] if row[0] != em else "", "company": row[1] if len(row) > 1 and row[1] != em else row[0], "email": em, "source": "csv"})
            if data.get("email"):
                items.append(data)

            added = 0
            now = time.strftime("%d/%m/%Y %H:%M")
            conn = get_db()
            for it in items:
                em = (it.get("email") or "").strip().lower()
                if not em or "@" not in em:
                    continue
                try:
                    conn.execute(
                        "INSERT INTO leads (name, company, email, phone, source, unsub_token, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (it.get("name", ""), it.get("company", ""), em, it.get("phone", ""), it.get("source", "manual"), secrets.token_urlsafe(8), now),
                    )
                    added += 1
                except sqlite3.IntegrityError:
                    pass
            conn.commit()
            conn.close()
            self._send_json({"ok": True, "added": added})

        elif p == "/api/admin/leads/search-osm":
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            city = (data.get("city") or "").strip()
            niche = (data.get("niche") or "").strip()
            if not city:
                self._send_json({"error": "Informe a cidade."}, 400)
                return
            found, err = search_public_businesses_osm(city, niche or "loja", limit=40)
            if err:
                self._send_json({"error": err}, 400)
                return
            added = 0
            now = time.strftime("%d/%m/%Y %H:%M")
            conn = get_db()
            for it in found:
                try:
                    conn.execute(
                        "INSERT INTO leads (name, company, email, phone, source, unsub_token, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (it["name"], it["company"], it["email"], it["phone"], it["source"], secrets.token_urlsafe(8), now),
                    )
                    added += 1
                except sqlite3.IntegrityError:
                    pass
            conn.commit()
            conn.close()
            self._send_json({"ok": True, "found": len(found), "added": added})

        elif p == "/api/admin/campaign":
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            act = data.get("action")
            with CAMPAIGN_LOCK:
                if act == "start":
                    CAMPAIGN_STATE["running"] = True
                    CAMPAIGN_STATE["last_status"] = "Campanha rodando automaticamente..."
                elif act == "stop":
                    CAMPAIGN_STATE["running"] = False
                    CAMPAIGN_STATE["last_status"] = "Pausada pelo administrador."
                elif act == "reset_errors":
                    conn = get_db()
                    conn.execute("UPDATE leads SET status = 'pendente', last_error = '' WHERE status = 'erro'")
                    conn.commit()
                    conn.close()
                    CAMPAIGN_STATE["last_status"] = "Leads com erro voltaram para pendente."
                camp = dict(CAMPAIGN_STATE)
            self._send_json({"ok": True, "campaign": camp})

        elif p == "/api/admin/settings":
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            save_settings(data)
            self._send_json({"ok": True})

        elif p == "/api/admin/test-email":
            if not self._is_admin():
                self._send_json({"error": "Não autorizado"}, 401)
                return
            to_email = (data.get("to_email") or get_settings().get("smtp_user", "")).strip()
            ok, msg = send_email_smtp(to_email, "Teste SMTP — IdeiaPronta Studio", "Seu envio automático de e-mails está funcionando perfeitamente!")
            self._send_json({"ok": ok, "message": msg}, 200 if ok else 400)

        else:
            self.send_error(404)


def main():
    init_db()
    threading.Thread(target=campaign_worker, daemon=True).start()
    host = os.environ.get("HOST", "0.0.0.0")
    server = ThreadingHTTPServer((host, PORT), AppHandler)
    print(f"IdeiaPronta Studio rodando em http://localhost:{PORT} (Admin: http://localhost:{PORT}/admin | senha padrão: admin123)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
