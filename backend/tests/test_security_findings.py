"""One test group per finding of the December 2026 security assessment."""
import http.server
import io
import json
import re
import socket
import sys
import threading
import zipfile
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from docx import Document

from app.config import settings
from app.models.user import User
from app.services import file_extract, knowledge_service, net_guard
from app.services.ai_service import AIProviderError, Endpoint, chat_completion, stream_completion
from app.services.net_guard import UnsafeURLError, safe_get
from tests.conftest import PASSWORD, auth, login

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="process limits exist on Linux, where this runs")


# ---------- uploaded files (F-02, F-11) ----------

def docx_bytes(*paragraphs: str, table=None) -> bytes:
    doc = Document()
    for p in paragraphs:
        doc.add_paragraph(p)
    if table:
        t = doc.add_table(rows=0, cols=len(table[0]))
        for row in table:
            for cell, value in zip(t.add_row().cells, row):
                cell.text = value
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


def bomb(unpacked_mb: int) -> bytes:
    """A real .docx whose text unpacks to `unpacked_mb`, from a file a few hundred times smaller."""
    source, out = zipfile.ZipFile(io.BytesIO(docx_bytes("hello"))), io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name in source.namelist():
            if name != "word/document.xml":
                target.writestr(name, source.read(name))
        head, tail = source.read("word/document.xml").split(b"<w:sectPr", 1)
        with target.open("word/document.xml", "w", force_zip64=True) as f:
            f.write(head)
            block = b"<w:p><w:r><w:t>AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA</w:t></w:r></w:p>" * 16_000
            for _ in range(unpacked_mb * 1024 * 1024 // len(block)):
                f.write(block)
            f.write(b"<w:sectPr" + tail)
    return out.getvalue()


def pdf_bytes(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offsets)
    return out + b"trailer << /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % xref


def upload(api, tenant, name, data):
    return api.post(f"/api/admin/clients/{tenant['bot']['id']}/knowledge/file", headers=auth(tenant["token"]), files={"file": (name, data)})


def stored_text(api, tenant) -> str:
    res = api.get(f"/api/admin/clients/{tenant['bot']['id']}/knowledge", headers=auth(tenant["token"]))
    return " ".join(c["chunk_text"] for c in res.json()["chunks"])


def test_ordinary_documents_are_still_read(api, two_tenants):
    acme = two_tenants["acme"]
    res = upload(api, acme, "prices.docx", docx_bytes("Entrega en tres días. 配送", table=[["Plan", "Price"], ["Gold", "BHD 10"]]))
    assert res.status_code == 201, res.text
    assert upload(api, acme, "hours.pdf", pdf_bytes("We open at nine")).status_code == 201
    assert upload(api, acme, "notes.txt", "Café".encode()).status_code == 201
    text = stored_text(api, acme)
    for expected in ("Entrega en tres días. 配送", "Gold | BHD 10", "We open at nine", "Café"):
        assert expected in text


def test_a_long_but_honest_document_is_read():
    data = docx_bytes(*[f"Paragraph {n}. " + "Our delivery terms and conditions apply to this order. " * 8 for n in range(4000)])
    assert "Paragraph 3999." in file_extract.extract("docx", data)


def test_a_decompression_bomb_is_refused_before_it_is_opened(api, two_tenants):
    data = bomb(200)
    assert len(data) < 2_000_000
    res = upload(api, two_tenants["acme"], "bomb.docx", data)
    assert res.status_code == 400 and "too large" in res.json()["detail"]


def test_broken_files_get_a_plain_answer(api, two_tenants):
    for name in ("x.docx", "x.pdf"):
        res = upload(api, two_tenants["acme"], name, b"this is not a document")
        assert res.status_code == 400 and "Could not parse" in res.json()["detail"]


@linux_only
def test_the_reader_cannot_use_more_memory_than_its_limit(monkeypatch, tmp_path):
    """Past the size check (a .pdf has none), the limit on the process is what holds."""
    from app.services import extract_worker
    worker = tmp_path / "greedy.py"
    worker.write_text(open(extract_worker.__file__).read().replace(
        "    data = sys.stdin.buffer.read()\n", "    data = sys.stdin.buffer.read()\n    hog = b'x' * (900 * 1024 * 1024)\n"))
    monkeypatch.setattr(file_extract, "WORKER", str(worker))
    with pytest.raises(Exception) as refused:
        file_extract.extract("pdf", b"anything")
    assert refused.value.status_code == 400 and "too large" in refused.value.detail


def test_a_file_that_takes_too_long_is_given_up_on(monkeypatch, tmp_path):
    worker = tmp_path / "slow.py"
    worker.write_text("import time; time.sleep(60)")
    monkeypatch.setattr(file_extract, "WORKER", str(worker))
    monkeypatch.setattr(file_extract, "TIMEOUT_SECONDS", 1)
    with pytest.raises(Exception) as refused:
        file_extract.extract("pdf", b"anything")
    assert refused.value.status_code == 400
    monkeypatch.undo()
    assert "still works" in file_extract.extract("docx", docx_bytes("still works"))     # and its turn was given back


def test_the_reader_is_given_none_of_our_secrets(monkeypatch, tmp_path):
    worker = tmp_path / "nosy.py"
    worker.write_text("import os; print(sorted(os.environ))")
    monkeypatch.setattr(file_extract, "WORKER", str(worker))
    seen = file_extract.extract("pdf", b"anything")
    assert "SECRET_KEY" not in seen and "DATABASE_URL" not in seen and "ENCRYPTION_KEY" not in seen


def test_a_full_bot_is_refused_before_the_file_is_read(api, two_tenants, monkeypatch):
    acme = two_tenants["acme"]
    assert upload(api, acme, "a.txt", b"one").status_code == 201
    monkeypatch.setattr(settings, "MAX_CHUNKS_PER_CLIENT", 1)
    monkeypatch.setattr(knowledge_service, "extract_file_text", lambda *a: pytest.fail("the file was read"))
    res = upload(api, acme, "b.docx", b"anything")
    assert res.status_code == 400 and "limit reached" in res.json()["detail"]


def test_a_full_bot_can_still_replace_the_file_it_has(api, two_tenants, monkeypatch):
    acme = two_tenants["acme"]
    assert upload(api, acme, "a.txt", b"one").status_code == 201
    monkeypatch.setattr(settings, "MAX_CHUNKS_PER_CLIENT", 1)
    assert upload(api, acme, "a.txt", b"two").status_code == 201
    assert stored_text(api, acme) == "two"


def test_imports_are_limited_per_customer(api, two_tenants, monkeypatch):
    monkeypatch.setattr(settings, "RATE_KNOWLEDGE_IMPORTS_PER_TENANT_PER_HOUR", 2)
    for n in range(2):
        assert upload(api, two_tenants["acme"], f"{n}.txt", b"text").status_code == 201
    assert upload(api, two_tenants["acme"], "3.txt", b"text").status_code == 429
    assert upload(api, two_tenants["globex"], "1.txt", b"text").status_code == 201


# ---------- links that point inside (F-12) ----------

def answer(address, port):
    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]


@pytest.fixture
def rebinding(monkeypatch):
    """A name that answers with a public address when it is checked and an internal one afterwards."""
    asked, connected = [], []

    def getaddrinfo(host, port, *args, **kwargs):
        asked.append(host)
        return answer("1.1.1.1" if len(asked) == 1 else "127.0.0.1", port)

    def connect(self, address):
        connected.append(address)
        raise ConnectionRefusedError("test: nothing is really contacted")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", connect)
    return connected


@pytest.mark.parametrize("url", ["http://rebind.test:8080/", "https://rebind.test/"])
def test_a_name_that_changes_its_answer_never_reaches_an_internal_address(rebinding, url):
    with pytest.raises(UnsafeURLError):
        safe_get(url, timeout=2, max_bytes=1000)
    assert rebinding == []


def test_a_customers_ai_endpoint_cannot_do_it_either(rebinding):
    endpoint = Endpoint(provider="custom", model="m", base_url="https://rebind.test/v1", trusted=False)
    with pytest.raises(AIProviderError):
        chat_completion([{"role": "user", "content": "hi"}], endpoint, "key")
    assert [a for a in rebinding if a[0].startswith("127.")] == []


@pytest.fixture
def website(monkeypatch):
    """A real local web server, with the address rule told that 127.0.0.1 is public."""
    hosts = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hosts.append(self.headers["Host"])
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<p>Open at nine</p>")

        def do_POST(self):
            hosts.append(self.headers["Host"])
            asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            reply = {"id": "1", "object": "chat.completion", "created": 1, "model": "m", "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}
            if asked.get("stream"):
                piece = {**reply, "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "Open at nine"}, "finish_reason": None}]}
                kind, body = "text/event-stream", f"data: {json.dumps(piece)}\n\ndata: [DONE]\n\n"
            else:
                choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "Open at nine"}}
                kind, body = "application/json", json.dumps({**reply, "choices": [choice]})
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    monkeypatch.setattr(net_guard, "ALLOWED_PORTS", {port})
    monkeypatch.setattr(net_guard, "_is_public", lambda ip: True)
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, p, *a, **k: answer("127.0.0.1", p))
    yield port, hosts
    server.shutdown()
    server.server_close()


def test_ordinary_pages_are_fetched_under_their_own_name(website):
    port, hosts = website
    _, status, content_type, body = safe_get(f"http://shop.example:{port}/", timeout=5, max_bytes=1000)
    assert (status, content_type, body) == (200, "text/html", b"<p>Open at nine</p>")
    assert hosts == [f"shop.example:{port}"]


def test_a_customers_own_ai_endpoint_still_answers(website):
    """The whole way through the real SDK, normal and streamed."""
    port, hosts = website
    endpoint = Endpoint(provider="custom", model="m", base_url=f"http://llm.example:{port}/v1", trusted=False)
    question = [{"role": "user", "content": "hi"}]
    assert chat_completion(question, endpoint, "key") == ("Open at nine", 7)
    assert "".join(stream_completion(question, endpoint, "key", {})) == "Open at nine"
    assert hosts == [f"llm.example:{port}"] * 2


# ---------- changing the login email (F-15, F-16, F-19) ----------

@pytest.fixture
def outbox(monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.test")
    monkeypatch.setattr(settings, "SMTP_FROM", "ZehnBot <no-reply@zehnbot.test>")
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", "https://bot.example.com/")
    monkeypatch.setattr("app.services.email_service._deliver", lambda message: sent.append(message))
    return sent


def link_token(message, page="confirm-email") -> str:
    text = message.get_body(preferencelist=("plain",)).get_content()
    url = re.search(rf"https://bot\.example\.com/{page}\?token=\S+", text).group(0)
    return unquote(parse_qs(urlparse(url).query)["token"][0])


def change(api, token, **body):
    return api.post("/api/auth/change-credentials", headers=auth(token), json={"current_password": PASSWORD, **body})


def test_a_new_email_only_counts_once_its_inbox_confirms(api, two_tenants, outbox):
    token = two_tenants["acme"]["token"]
    res = change(api, token, new_email="New.Owner@Acme.com")
    assert res.status_code == 200 and res.json()["email"] == "owner@acme.com" and res.json()["email_confirmation_sent"] is True
    assert login(api, "owner@acme.com")                                     # nothing has changed yet
    assert api.post("/api/auth/login", json={"email": "new.owner@acme.com", "password": PASSWORD}).status_code == 401
    assert [m["To"] for m in outbox] == ["new.owner@acme.com"]

    link = link_token(outbox[0])
    res = api.post("/api/auth/confirm-email-change", json={"token": link})
    assert res.status_code == 200 and res.json() == {"success": True, "email": "new.owner@acme.com"}      # and no session
    assert login(api, "new.owner@acme.com") and login(api, "NEW.Owner@acme.com")
    assert api.post("/api/auth/login", json={"email": "owner@acme.com", "password": PASSWORD}).status_code == 401
    assert outbox[1]["To"] == "owner@acme.com" and "changed" in outbox[1]["Subject"]
    assert api.post("/api/auth/confirm-email-change", json={"token": link}).status_code == 400           # once


def test_changing_email_does_not_reveal_who_has_an_account(api, two_tenants, outbox):
    token = two_tenants["acme"]["token"]
    taken, free = change(api, token, new_email="Owner@Globex.com"), change(api, token, new_email="nobody@globex.com")
    assert taken.status_code == free.status_code == 200
    assert {**taken.json(), "access_token": ""} == {**free.json(), "access_token": ""}
    assert [m["To"] for m in outbox] == ["nobody@globex.com"]


def test_an_address_taken_in_the_meantime_is_not_handed_over(api, two_tenants, outbox):
    change(api, two_tenants["acme"]["token"], new_email="shared@example.com")
    change(api, two_tenants["globex"]["token"], new_email="shared@example.com")
    first, second = (api.post("/api/auth/confirm-email-change", json={"token": link_token(m)}) for m in list(outbox))
    assert (first.status_code, second.status_code) == (200, 409)


def test_a_new_password_cancels_a_waiting_email_change(api, two_tenants, outbox):
    token = change(api, two_tenants["acme"]["token"], new_email="new@acme.com").json()["access_token"]
    change(api, token, new_password="a-brand-new-password")
    assert api.post("/api/auth/confirm-email-change", json={"token": link_token(outbox[0])}).status_code == 400


def test_email_and_password_can_be_changed_together(api, two_tenants, outbox):
    res = change(api, two_tenants["acme"]["token"], new_email="new@acme.com", new_password="a-brand-new-password")
    assert res.status_code == 200
    assert api.post("/api/auth/confirm-email-change", json={"token": link_token(outbox[0])}).status_code == 200
    assert login(api, "new@acme.com", "a-brand-new-password")


def test_the_links_cannot_stand_in_for_each_other(api, two_tenants, outbox):
    token = two_tenants["acme"]["token"]
    change(api, token, new_email="new@acme.com")
    link = link_token(outbox[0])
    assert api.get("/api/auth/me", headers=auth(link)).status_code == 401
    assert api.post("/api/auth/verify-email", json={"token": link}).status_code == 400
    assert api.post("/api/auth/confirm-email-change", json={"token": token}).status_code == 400


def test_changes_are_limited(api, two_tenants, monkeypatch):
    monkeypatch.setattr(settings, "RATE_CREDENTIAL_CHANGES_PER_USER_PER_HOUR", 2)
    token = two_tenants["acme"]["token"]
    for _ in range(2):
        assert api.post("/api/auth/change-credentials", headers=auth(token), json={"current_password": "a-wrong-guess"}).status_code == 401
    assert change(api, token).status_code == 429


def test_not_an_email_address_is_refused(api, two_tenants, outbox):
    assert change(api, two_tenants["acme"]["token"], new_email="just-a-name").status_code == 400
    assert outbox == []


def test_without_a_mail_server_the_change_is_immediate_and_lower_cased(api, two_tenants):
    token = two_tenants["acme"]["token"]
    assert change(api, token, new_email="New@Acme.com").json()["email"] == "new@acme.com"
    assert login(api, "new@acme.com")
    assert change(api, token, new_email="OWNER@globex.com").status_code == 409


def test_the_operator_changes_their_own_login_directly(api, superadmin, outbox):
    assert change(api, superadmin, new_email="boss@zehnox.example").json()["email"] == "boss@zehnox.example"
    assert outbox == [] and login(api, "boss@zehnox.example", console=True)


def test_a_login_saved_in_mixed_case_is_not_locked_out(api, two_tenants, outbox, db):
    db.query(User).filter(User.email == "owner@acme.com").update({"email": "Owner@Acme.COM"})
    db.commit()
    assert login(api, "owner@acme.com") and login(api, "Owner@Acme.COM")
    api.post("/api/auth/forgot-password", json={"email": "owner@acme.com"})
    assert len(outbox) == 1
    # two logins that differ only in case: neither is guessed at
    db.query(User).filter(User.email == "owner@globex.com").update({"email": "OWNER@acme.com"})
    db.commit()
    assert api.post("/api/auth/login", json={"email": "owner@acme.com", "password": PASSWORD}).status_code == 401
    assert login(api, "Owner@Acme.COM") and login(api, "OWNER@acme.com")


# ---------- the sign-up link (F-17) ----------

def test_the_signup_link_signs_in_once(api, outbox):
    api.post("/api/auth/signup", json={"company_name": "Initech", "email": "bill@initech.com", "password": PASSWORD})
    link = link_token(outbox[0], "verify-email")
    assert api.post("/api/auth/verify-email", json={"token": link}).status_code == 200
    again = api.post("/api/auth/verify-email", json={"token": link})
    assert again.status_code == 400 and "already confirmed" in again.json()["detail"]
    assert login(api, "bill@initech.com")
