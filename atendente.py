"""Avisa o corretor no Telegram quando chega um contato de portal, com a resposta pronta para o WhatsApp.

    python atendente.py demo [arquivo.eml ...]   mostra como ficam os avisos, sem conta nenhuma
    python atendente.py testar                   confere e-mail, Telegram e IA
    python atendente.py rodar                    fica ligado, lendo os contatos
"""
import csv
import imaplib
import io
import json
import logging
import os
import re
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from leitura import abrir_email, bonito, carregar_imoveis, ler_contato

PASTA = Path(__file__).resolve().parent
TELEGRAM = "https://api.telegram.org"
DIA = 86400
log = logging.getLogger("leads")
PADRAO = {
    "CORRETOR": "", "IMOBILIARIA": "", "MEUS_TELEFONES": "", "REMETENTES": "",
    "EMAIL_SERVIDOR": "imap.gmail.com", "EMAIL_USUARIO": "", "EMAIL_SENHA": "", "EMAIL_PASTA": "INBOX",
    "TELEGRAM_TOKEN": "", "TELEGRAM_CHAT": "",
    "IA": "nao", "MODELO": "claude-opus-5-6",
    "LEMBRETE_MINUTOS": "15", "HORARIO": "8-21", "RESUMO_HORA": "17", "FUSO": "America/Sao_Paulo",
    "GUARDAR_DIAS": "180", "BANCO": "contatos.db",
}


def carregar_config(caminho=PASTA / ".env"):
    lido = {}
    if Path(caminho).exists():
        for linha in Path(caminho).read_text("utf-8-sig").splitlines():
            chave, sinal, valor = linha.partition("=")
            if sinal and not linha.lstrip().startswith("#"):
                lido[chave.strip()] = valor.strip().strip("\"'")
    if lido.get("ANTHROPIC_API_KEY"):
        os.environ.setdefault("ANTHROPIC_API_KEY", lido["ANTHROPIC_API_KEY"])
    cfg = {k: os.environ.get(k) or lido.get(k) or v for k, v in PADRAO.items()}
    cfg["IA"] = cfg["IA"].lower() in ("sim", "s", "1", "true")
    cfg["REMETENTES"] = [r.strip().lower().lstrip("@") for r in cfg["REMETENTES"].split(",") if r.strip()]
    try:
        cfg["LEMBRETE_MINUTOS"], cfg["GUARDAR_DIAS"] = int(cfg["LEMBRETE_MINUTOS"]), int(cfg["GUARDAR_DIAS"])
        cfg["RESUMO_HORA"] = int(cfg["RESUMO_HORA"])
        cfg["HORARIO"] = tuple(int(h) for h in cfg["HORARIO"].split("-"))
        abre, fecha = cfg["HORARIO"]
        if not (0 <= abre < fecha <= 24 and 0 <= cfg["RESUMO_HORA"] <= 23 and cfg["LEMBRETE_MINUTOS"] > 0
                and cfg["GUARDAR_DIAS"] >= 8):
            raise ValueError
    except ValueError:
        sys.exit("Confira no .env: HORARIO (como 8-21), RESUMO_HORA (0 a 23), LEMBRETE_MINUTOS e GUARDAR_DIAS (8 ou mais).")
    cfg["FUSO"] = ZoneInfo(cfg["FUSO"])
    return cfg


class Telegram:
    def __init__(self, token, chat):
        self.token, self.chat = token, str(chat)

    def _chamar(self, metodo, corpo, tipo, espera):
        pedido = urllib.request.Request(f"{TELEGRAM}/bot{self.token}/{metodo}", corpo, {"Content-Type": tipo})
        try:
            with urllib.request.urlopen(pedido, timeout=espera) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as erro:
            try:
                motivo = json.load(erro).get("description", "")
            except ValueError:
                motivo = ""
            raise RuntimeError(f"Telegram recusou {metodo}: {erro.code} {motivo}") from None

    def chamar(self, metodo, espera=20, **dados):
        return self._chamar(metodo, json.dumps(dados).encode(), "application/json", espera)

    def mandar(self, texto, botoes=None, silencioso=False, responder_a=None):
        dados = {"chat_id": self.chat, "text": texto[:4000], "disable_notification": silencioso,
                 "link_preview_options": {"is_disabled": True}}
        if botoes:
            dados["reply_markup"] = {"inline_keyboard": botoes}
        if responder_a:
            dados["reply_parameters"] = {"message_id": responder_a, "allow_sending_without_reply": True}
        return self.chamar("sendMessage", **dados)["message_id"]

    def mandar_arquivo(self, nome, conteudo, legenda):
        limite = uuid.uuid4().hex
        partes = b"".join(
            f'--{limite}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
            for k, v in (("chat_id", self.chat), ("caption", legenda[:1000])))
        partes += (f'--{limite}\r\nContent-Disposition: form-data; name="document"; filename="{nome}"\r\n'
                   "Content-Type: text/csv\r\n\r\n").encode() + conteudo + f"\r\n--{limite}--\r\n".encode()
        self._chamar("sendDocument", partes, f"multipart/form-data; boundary={limite}", 60)


def duracao(segundos):
    minutos = max(0, round(segundos / 60))
    if minutos < 60:
        return f"{minutos} min"
    return f"{minutos // 60} h {minutos % 60:02d}" if minutos < 1440 else f"{minutos // 1440} d {minutos % 1440 // 60} h"


class Atendente:
    def __init__(self, cfg, telegram, banco=None):
        self.cfg, self.tg = cfg, telegram
        self.db = sqlite3.connect(banco or PASTA / cfg["BANCO"])
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS contatos (
                id INTEGER PRIMARY KEY, mensagem_id TEXT UNIQUE, recebido_em REAL, eh_contato INTEGER,
                nome TEXT, telefone TEXT, email TEXT, imovel TEXT, codigo TEXT, pergunta TEXT, resposta TEXT, aviso TEXT,
                telegram_id INTEGER, avisado_em REAL, lembrado_em REAL, respondido_em REAL);
            CREATE TABLE IF NOT EXISTS estado (chave TEXT PRIMARY KEY, valor TEXT);""")

    # Estado
    def ler(self, chave, padrao=None):
        linha = self.db.execute("SELECT valor FROM estado WHERE chave = ?", (chave,)).fetchone()
        return linha["valor"] if linha else padrao

    def gravar(self, chave, valor):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO estado VALUES (?, ?)", (chave, str(valor)))

    # Entrada: e-mail
    def do_remetente(self, endereco):
        dominio = endereco.rpartition("@")[2]
        return any(endereco == r or dominio == r or dominio.endswith("." + r) for r in self.cfg["REMETENTES"])

    def receber(self, bruto, recebido_em, reserva):
        """Guarda um e-mail. Se não conseguir ler, guarda um aviso para o corretor abrir o e-mail."""
        c = {"eh_contato": True, "nome": "", "telefone": "", "email": "", "imovel": "", "codigo": "", "pergunta": "",
             "resposta": "", "aviso": ""}
        ident = reserva
        try:
            msg = abrir_email(bruto)
            ident = msg["id"] or reserva
            if self.db.execute("SELECT 1 FROM contatos WHERE mensagem_id = ?", (ident,)).fetchone():
                return
            c = ler_contato(msg, self.cfg, carregar_imoveis(PASTA / "imoveis.csv"))
            if not c["eh_contato"]:
                c["pergunta"] = msg["assunto"][:300]
        except Exception:
            log.exception("Não consegui ler um e-mail")
            c["aviso"] = "Não consegui ler este e-mail. Abra a sua caixa de entrada."
        with self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO contatos (mensagem_id, recebido_em, eh_contato, nome, telefone, email, imovel,
                   codigo, pergunta, resposta, aviso) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (ident, recebido_em, int(c["eh_contato"]), *(c[k] for k in (
                    "nome", "telefone", "email", "imovel", "codigo", "pergunta", "resposta", "aviso"))))

    def ler_caixa(self):
        """Lê só mensagens novas dos remetentes escolhidos, sem marcar nada como lido."""
        cfg = self.cfg
        with imaplib.IMAP4_SSL(cfg["EMAIL_SERVIDOR"], timeout=30) as caixa:
            caixa.login(cfg["EMAIL_USUARIO"], cfg["EMAIL_SENHA"])
            ok, dados = caixa.select(f'"{cfg["EMAIL_PASTA"]}"', readonly=True)
            if ok != "OK":
                raise RuntimeError(f"Pasta de e-mail não encontrada: {cfg['EMAIL_PASTA']}")
            validade = caixa.response("UIDVALIDITY")[1][0].decode()
            ultimo = int(self.ler("uid", 0))
            if self.ler("validade") is None:  # primeira vez: começa do próximo e-mail
                proximo = caixa.response("UIDNEXT")[1][0]
                if proximo is None:
                    raise RuntimeError("O servidor de e-mail não informou por onde começar (UIDNEXT)")
                self.gravar("uid", int(proximo) - 1)
                self.gravar("validade", validade)
                return
            busca = f"UID {ultimo + 1}:*"
            if self.ler("validade") != validade:  # a caixa foi renumerada: relê 2 dias, sem repetir avisos
                d = datetime.now() - timedelta(days=2)
                mes = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[d.month - 1]
                busca, ultimo = f"SINCE {d.day:02d}-{mes}-{d.year}", 0
            achados = caixa.uid("SEARCH", None, busca)[1][0] or b""
            for uid in sorted(int(u) for u in achados.split()):
                if uid <= ultimo:  # "n:*" sempre devolve a última mensagem
                    continue
                cabeca = self._buscar(caixa, uid, "(BODY.PEEK[HEADER.FIELDS (FROM)])")
                if cabeca and self.do_remetente(abrir_email(cabeca[1])["de"]):
                    inteiro = self._buscar(caixa, uid, "(INTERNALDATE BODY.PEEK[])")
                    if inteiro:
                        data = imaplib.Internaldate2tuple(inteiro[0])
                        chegou = min(time.mktime(data), time.time()) if data else time.time()
                        self.receber(inteiro[1], chegou, f"uid:{validade}:{uid}")
                self.gravar("uid", uid)
            self.gravar("validade", validade)

    @staticmethod
    def _buscar(caixa, uid, partes):
        ok, resposta = caixa.uid("FETCH", str(uid), partes)
        if ok != "OK":
            raise RuntimeError("O servidor de e-mail não entregou uma mensagem")
        return next((r for r in resposta if isinstance(r, tuple)), None)  # None: apagada no caminho

    # Saída: Telegram
    def texto_aviso(self, c):
        linhas = [f"🏠 Novo contato{': ' + c['nome'] if c['nome'] else ''}"]
        imovel = " · ".join(p for p in (c["imovel"], c["codigo"] and f"cód. {c['codigo']}") if p)
        linhas += [f"Imóvel: {imovel}"] if imovel else []
        linhas += [f"Telefone: {bonito(c['telefone'])}"] if c["telefone"] else []
        linhas += [f"E-mail: {c['email']}"] if c["email"] else []
        linhas += [f"\n💬 {c['pergunta']}"] if c["pergunta"] else []
        linhas += [f"\nResposta pronta:\n{c['resposta']}"] if c["resposta"] else []
        if not c["telefone"]:
            linhas.append("\n⚠️ Sem telefone no e-mail. Responda pelo portal ou por e-mail.")
        linhas += [f"\n⚠️ {c['aviso']}"] if c["aviso"] else []
        return "\n".join(linhas)

    @staticmethod
    def botoes(c):
        linhas = []
        if c["telefone"]:
            texto = urllib.parse.quote(c["resposta"])
            linhas.append([{"text": "Abrir no WhatsApp", "url": f"https://wa.me/{c['telefone']}?text={texto}"}])
        return linhas + [[{"text": "✅ Já respondi", "callback_data": f"ok:{c['id']}"}]]

    def avisar(self, agora):
        for c in self.db.execute("SELECT * FROM contatos WHERE avisado_em IS NULL ORDER BY id").fetchall():
            if c["eh_contato"]:
                enviado = self.tg.mandar(self.texto_aviso(c), self.botoes(c))
            else:
                enviado = self.tg.mandar(f"E-mail do portal que não parece contato: {c['pergunta']}", silencioso=True)
            with self.db:
                self.db.execute("UPDATE contatos SET avisado_em = ?, telegram_id = ? WHERE id = ?", (agora, enviado, c["id"]))

    def lembrar(self, agora):
        abre, fecha = self.cfg["HORARIO"]
        if not abre <= datetime.fromtimestamp(agora, self.cfg["FUSO"]).hour < fecha:
            return
        for c in self.db.execute(
                """SELECT * FROM contatos WHERE eh_contato AND avisado_em <= ? AND lembrado_em IS NULL
                   AND respondido_em IS NULL ORDER BY id""", (agora - self.cfg["LEMBRETE_MINUTOS"] * 60,)).fetchall():
            self.tg.mandar(f"⏰ {c['nome'] or 'Um contato'} espera resposta há {duracao(agora - c['recebido_em'])}.",
                           self.botoes(c), responder_a=c["telegram_id"])
            with self.db:
                self.db.execute("UPDATE contatos SET lembrado_em = ? WHERE id = ?", (agora, c["id"]))

    def resumo(self, desde, ate):
        todos = self.db.execute("SELECT * FROM contatos WHERE eh_contato AND recebido_em > ? AND recebido_em <= ? ORDER BY id",
                                (desde, ate)).fetchall()
        dia = lambda t: datetime.fromtimestamp(t, self.cfg["FUSO"]).strftime("%d/%m")
        if not todos:
            return f"📊 De {dia(desde)} a {dia(ate)}: nenhum contato."
        tempos = [c["respondido_em"] - c["recebido_em"] for c in todos if c["respondido_em"]]
        sem = [c for c in todos if not c["respondido_em"]]
        linhas = [f"📊 De {dia(desde)} a {dia(ate)}", f"Contatos: {len(todos)}", f"Respondidos: {len(tempos)}"]
        if tempos:
            linhas.append(f"Tempo de resposta: metade em até {duracao(statistics.median(tempos))}, o mais lento em {duracao(max(tempos))}")
        if sem:
            linhas.append(f"\nSem resposta ({len(sem)}):")
            linhas += [f"• {c['nome'] or 'Sem nome'} {bonito(c['telefone']) or c['email']} ({dia(c['recebido_em'])})" for c in sem[:25]]
            linhas += [f"• e mais {len(sem) - 25} na planilha"] if len(sem) > 25 else []
        return "\n".join(linhas)

    def planilha(self):
        quando = lambda t: datetime.fromtimestamp(t, self.cfg["FUSO"]).strftime("%d/%m/%Y %H:%M") if t else ""
        # Um texto que começa com = + - @ viraria fórmula no Excel.
        seguro = lambda v: "'" + v if v[:1] in tuple("=+-@\t\r") and v else v
        saida = io.StringIO()
        w = csv.writer(saida, delimiter=";", lineterminator="\r\n")
        w.writerow(["Recebido", "Nome", "Telefone", "E-mail", "Imóvel", "Código", "Mensagem", "Respondido", "Minutos até responder"])
        for c in self.db.execute("SELECT * FROM contatos WHERE eh_contato ORDER BY recebido_em DESC"):
            espera = round((c["respondido_em"] - c["recebido_em"]) / 60) if c["respondido_em"] else ""
            w.writerow([quando(c["recebido_em"]), seguro(c["nome"]), bonito(c["telefone"]), seguro(c["email"]),
                        seguro(c["imovel"]), seguro(c["codigo"]), seguro(c["pergunta"]), quando(c["respondido_em"]), espera])
        return saida.getvalue().encode("utf-8-sig")

    def mandar_resumo(self, desde, ate):
        self.tg.mandar(self.resumo(desde, ate))
        self.tg.mandar_arquivo("contatos.csv", self.planilha(), "Todos os contatos guardados")

    def sexta(self, agora):
        """Manda o resumo da semana. Se o programa estava desligado na sexta, manda quando voltar."""
        d = datetime.fromtimestamp(agora, self.cfg["FUSO"])
        devido = (d - timedelta(days=(d.weekday() - 4) % 7)).replace(hour=self.cfg["RESUMO_HORA"], minute=0, second=0, microsecond=0)
        if devido > d:
            devido -= timedelta(days=7)
        ultimo = self.ler("resumo")
        if ultimo is None:
            self.gravar("resumo", agora)
        elif float(ultimo) < devido.timestamp():
            self.mandar_resumo(float(ultimo), agora)
            self.gravar("resumo", agora)
            with self.db:
                self.db.execute("DELETE FROM contatos WHERE recebido_em < ?", (agora - self.cfg["GUARDAR_DIAS"] * DIA,))

    # Toques e comandos do corretor
    def ouvir(self, espera):
        novidades = self.tg.chamar("getUpdates", espera=espera + 15, offset=int(self.ler("telegram", 0)), timeout=espera,
                                   allowed_updates=["message", "callback_query"])
        for n in novidades:
            self.gravar("telegram", n["update_id"] + 1)
            try:
                self.tratar(n, time.time())
            except (RuntimeError, OSError) as erro:
                log.warning("Telegram: %s", erro)

    def tratar(self, n, agora):
        toque, msg = n.get("callback_query"), n.get("message")
        conversa = (toque or {}).get("message") or msg or {}
        if str(conversa.get("chat", {}).get("id")) != self.tg.chat:
            return  # outra pessoa achou o robô
        if msg and (msg.get("text") or "").split("@")[0].strip().lower() == "/resumo":
            self.mandar_resumo(agora - 7 * DIA, agora)
        m = re.fullmatch(r"ok:(\d+)", (toque or {}).get("data", ""))
        if m:
            with self.db:
                self.db.execute("UPDATE contatos SET respondido_em = ? WHERE id = ? AND respondido_em IS NULL", (agora, int(m[1])))
            c = self.db.execute("SELECT * FROM contatos WHERE id = ?", (int(m[1]),)).fetchone()
            levou = f"Respondido em {duracao(c['respondido_em'] - c['recebido_em'])}" if c else "Contato já apagado"
            self.tg.chamar("answerCallbackQuery", callback_query_id=toque["id"], text=levou)
            # Mantém o link do WhatsApp e troca o botão pelo tempo que levou.
            restantes = (self.botoes(c)[:-1] if c else []) + [[{"text": f"✅ {levou}", "callback_data": "feito"}]]
            for mensagem in {conversa["message_id"], c["telegram_id"] if c else conversa["message_id"]}:
                try:
                    self.tg.chamar("editMessageReplyMarkup", chat_id=self.tg.chat, message_id=mensagem,
                                   reply_markup={"inline_keyboard": restantes})
                except RuntimeError as erro:  # segundo toque: "message is not modified"
                    log.info("%s", erro)
        elif toque:
            self.tg.chamar("answerCallbackQuery", callback_query_id=toque["id"])

    def ciclo(self, agora):
        self.avisar(agora)
        self.lembrar(agora)
        self.sexta(agora)

    def rodar(self):
        log.info("Ligado. Ctrl+C para parar.")
        falhas_email = 0
        while True:
            try:
                self.ler_caixa()
                if falhas_email >= 5:
                    self.tg.mandar("✅ Voltei a ler o seu e-mail.")
                falhas_email = 0
            except (OSError, imaplib.IMAP4.error, RuntimeError) as erro:
                falhas_email += 1
                log.warning("E-mail: %s", erro)
            try:
                if falhas_email == 5:
                    self.tg.mandar("⚠️ Não estou conseguindo ler o seu e-mail. Confira os contatos direto no portal.")
                self.ciclo(time.time())
                self.ouvir(25)
            except (OSError, RuntimeError) as erro:
                log.warning("Telegram: %s", erro)
                time.sleep(15)


def testar(cfg):
    falta = [k for k in ("EMAIL_USUARIO", "EMAIL_SENHA", "REMETENTES", "TELEGRAM_TOKEN") if not cfg[k]]
    if falta:
        sys.exit(f"Preencha no .env: {', '.join(falta)}")
    ok = True
    try:
        with imaplib.IMAP4_SSL(cfg["EMAIL_SERVIDOR"], timeout=30) as caixa:
            caixa.login(cfg["EMAIL_USUARIO"], cfg["EMAIL_SENHA"])
            if caixa.select(f'"{cfg["EMAIL_PASTA"]}"', readonly=True)[0] != "OK":
                raise RuntimeError(f"pasta não encontrada: {cfg['EMAIL_PASTA']}")
        print("✔ E-mail")
    except (OSError, imaplib.IMAP4.error, RuntimeError) as erro:
        ok = False
        print(f"✘ E-mail: {erro}")
    tg = Telegram(cfg["TELEGRAM_TOKEN"], cfg["TELEGRAM_CHAT"])
    try:
        if tg.chat:
            tg.mandar("✔ Tudo certo. Os avisos vão chegar aqui.")
            print("✔ Telegram: mandei uma mensagem de teste")
        else:
            ok = False
            conversas = {n["message"]["chat"]["id"]: n["message"]["chat"].get("first_name", "")
                         for n in tg.chamar("getUpdates") if "message" in n}
            if conversas:
                print("Coloque no .env o número da sua conversa:")
                for numero, nome in conversas.items():
                    print(f"  TELEGRAM_CHAT={numero}   ({nome})")
            else:
                print("✘ Telegram: abra o seu robô no celular, mande um oi e rode este teste de novo")
    except (OSError, RuntimeError) as erro:
        ok = False
        print(f"✘ Telegram: {erro}")
    if cfg["IA"]:
        c = ler_contato(abrir_email((PASTA / "exemplos" / "1-texto.eml").read_bytes()), cfg, {})
        ok = ok and not c["aviso"]
        print(f"✘ IA: {c['aviso']}" if c["aviso"] else f"✔ IA: {c['resposta']}")
    else:
        print("– IA desligada: usa a resposta padrão")
    sys.exit(0 if ok else 1)


class TelaNoTerminal:
    chat = "demo"

    def mandar(self, texto, botoes=None, silencioso=False, responder_a=None):
        print("─" * 64, texto, sep="\n")
        for linha in botoes or []:
            print(f"[ {linha[0]['text']} ]" + (f"\n  {linha[0]['url']}" if "url" in linha[0] else ""))
        return 1

    def mandar_arquivo(self, nome, conteudo, legenda):
        print(f"📎 {nome}\n{conteudo.decode('utf-8-sig')}")


def demo(cfg, arquivos):
    a = Atendente(cfg, TelaNoTerminal(), ":memory:")
    agora = datetime.now(cfg["FUSO"]).replace(hour=10, minute=0).timestamp()
    for i, caminho in enumerate(arquivos or sorted((PASTA / "exemplos").glob("*.eml"))):
        a.receber(Path(caminho).read_bytes(), agora + i * 60, f"demo:{i}")
    a.avisar(agora + 300)
    if not arquivos:
        a.db.execute("UPDATE contatos SET respondido_em = recebido_em + 420 WHERE id = 1")
        print("\n(20 minutos depois, com só o primeiro respondido)")
        a.lembrar(agora + 1500)
        print("\n(na sexta-feira)")
        a.mandar_resumo(agora - 1, agora + 1500)


if __name__ == "__main__":
    for saida in (sys.stdout, sys.stderr):
        saida.reconfigure(encoding="utf-8")  # terminal do Windows
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%d/%m %H:%M")
    for ruidoso in ("httpx", "httpx2", "anthropic"):
        logging.getLogger(ruidoso).setLevel(logging.WARNING)
    comando, *resto = sys.argv[1:] or ["ajuda"]
    config = carregar_config()
    if comando == "demo":
        demo(config, resto)
    elif comando == "testar":
        testar(config)
    elif comando == "rodar":
        vazio = [k for k in ("EMAIL_USUARIO", "EMAIL_SENHA", "REMETENTES", "TELEGRAM_TOKEN", "TELEGRAM_CHAT") if not config[k]]
        if vazio:
            sys.exit(f"Preencha no .env: {', '.join(vazio)}")
        try:
            Atendente(config, Telegram(config["TELEGRAM_TOKEN"], config["TELEGRAM_CHAT"])).rodar()
        except KeyboardInterrupt:
            print("Desligado.")
    else:
        print(__doc__)
