import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

import atendente
import leitura
from atendente import Atendente, carregar_config

EXEMPLOS = Path(__file__).parent / "exemplos"


def config(**extra):
    with mock.patch.dict(os.environ, {}, clear=True):
        cfg = carregar_config("nao-existe")
    return cfg | {"CORRETOR": "Bia", "REMETENTES": ["portal.com"]} | extra


def carta(corpo, tipo="plain", ident="<a@portal.com>", cabecalho=""):
    return (f"From: P <x@portal.com>\nSubject: Contato\nMessage-ID: {ident}\n{cabecalho}MIME-Version: 1.0\n"
            f"Content-Type: text/{tipo}; charset=utf-8\nContent-Transfer-Encoding: 8bit\n\n{corpo}").encode()


def ler(corpo, tipo="plain", imoveis=None, cabecalho="", **extra):
    return leitura.ler_contato(leitura.abrir_email(carta(corpo, tipo, cabecalho=cabecalho)), config(**extra), imoveis or {})


class Falso:
    chat = "7"

    def __init__(self):
        self.enviados, self.chamadas, self.arquivos, self.quebrado = [], [], [], False

    def mandar(self, texto, botoes=None, silencioso=False, responder_a=None):
        if self.quebrado:
            raise RuntimeError("fora do ar")
        self.enviados.append((texto, botoes, silencioso, responder_a))
        return 100 + len(self.enviados)

    def mandar_arquivo(self, nome, conteudo, legenda):
        self.arquivos.append(conteudo.decode("utf-8-sig"))

    def chamar(self, metodo, **dados):
        self.chamadas.append((metodo, dados))


class Leitura(unittest.TestCase):
    def test_telefones(self):
        for texto, certo in [("(21) 99999-0001", ["5521999990001"]), ("+55 21 99999 0001", ["5521999990001"]),
                             ("5521999990001", ["5521999990001"]), ("021 99999-0001", ["5521999990001"]),
                             ("21 2222-3333", ["552122223333"]), ("11.99999.0001", ["5511999990001"]),
                             ("CPF 123.456.789-00", []), ("CNPJ 12.345.678/0001-90", []), ("0800 000 0000", []),
                             ("R$ 1.250.000,00", []), ("CEP 22250-040", []), ("(20) 99999-0001", [])]:
            self.assertEqual(leitura.telefones(texto), certo, texto)

    def test_html_em_tabela_e_link_tel(self):
        c = leitura.ler_contato(leitura.abrir_email((EXEMPLOS / "2-html.eml").read_bytes()), config(), {})
        self.assertEqual((c["nome"], c["telefone"], c["codigo"], c["pergunta"]),
                         ("João Exemplo", "5521999990002", "CA-88", "Ainda está disponível?"))
        self.assertIn("Oi, João! Aqui é Bia.", c["resposta"])

    def test_ignora_o_telefone_do_corretor(self):
        c = ler("Corretor (21) 98888-0000\nNome: Ana\nTelefone: (21) 99999-0001", MEUS_TELEFONES="21 98888-0000")
        self.assertEqual(c["telefone"], "5521999990001")

    def test_sem_telefone_usa_responder_para(self):
        c = ler("Nome: Ana\nMensagem: Oi", cabecalho="Reply-To: ana@example.com\n")
        self.assertEqual((c["telefone"], c["email"], c["eh_contato"]), ("", "ana@example.com", True))

    def test_propaganda(self):
        self.assertFalse(ler("Aproveite 30% de desconto até 31/01.")["eh_contato"])

    def test_imoveis_do_excel(self):
        with tempfile.TemporaryDirectory() as pasta:
            f = Path(pasta) / "imoveis.csv"
            f.write_bytes("codigo;descricao\r\nAP1;Dois quartos; 68 m²\r\n".encode("cp1252"))
            self.assertEqual(leitura.carregar_imoveis(f), {"AP1": "Dois quartos; 68 m²"})


class ComIA(unittest.TestCase):
    CORPO = "Nome: Ana\nTelefone: (21) 99999-0001\nMensagem: Aceita financiamento?"

    def com(self, imoveis=None, **mudou):
        ia = {"eh_contato": True, "nome": "Ana", "telefone": "(21) 99999-0001", "email": "", "imovel": "", "codigo": "",
              "pergunta": "Aceita financiamento?", "resposta": "Oi, Ana! Vou confirmar isso para você. Quer visitar?"}
        with mock.patch.object(leitura, "_com_ia", return_value=ia | mudou):
            return ler(self.CORPO, imoveis=imoveis, IA=True)

    def test_usa_a_resposta(self):
        self.assertIn("Vou confirmar", self.com()["resposta"])

    def test_telefone_inventado_nao_passa(self):
        self.assertEqual(self.com(telefone="(11) 97777-7777")["telefone"], "5521999990001")

    def test_preco_inventado_ou_link_cai_na_padrao(self):
        for ruim in ("Oi, Ana! Custa R$ 500.000. Quer visitar o imóvel?", "Oi, Ana! Veja em https://golpe.example agora"):
            c = self.com(resposta=ruim)
            self.assertNotEqual(c["resposta"], ruim)
            self.assertTrue(c["aviso"])

    def test_preco_da_ficha_passa(self):
        with mock.patch.object(self.__class__, "CORPO", self.CORPO + "\nCódigo: AP1"):
            c = self.com({"AP1": "R$ 500.000,00"}, resposta="Oi, Ana! O valor é R$ 500.000. Quer visitar?")
        self.assertIn("500.000", c["resposta"])

    def test_ia_fora_do_ar_nao_perde_o_contato(self):
        with mock.patch.object(leitura, "_com_ia", side_effect=OSError("sem rede")), self.assertLogs("leads"):
            c = ler(self.CORPO, IA=True)
        self.assertEqual(c["telefone"], "5521999990001")
        self.assertTrue(c["resposta"] and c["aviso"])


class Rotina(unittest.TestCase):
    def setUp(self):
        self.cfg = config()
        self.tg = Falso()
        self.a = Atendente(self.cfg, self.tg, ":memory:")
        self.addCleanup(self.a.db.close)

    def em(self, *data):
        return datetime(*data, tzinfo=self.cfg["FUSO"]).timestamp()

    def contato(self, quando, ident="<a@portal.com>", nome="Ana"):
        self.a.receber(carta(f"Nome: {nome}\nTelefone: (21) 99999-0001", ident=ident), quando, "r")

    def test_remetente(self):
        for endereco, certo in [("a@portal.com", True), ("a@mail.portal.com", True), ("a@meuportal.com", False), ("", False)]:
            self.assertEqual(self.a.do_remetente(endereco), certo, endereco)

    def test_nao_repete_e_tenta_de_novo_se_o_telegram_cair(self):
        t = self.em(2026, 12, 22, 10)
        self.contato(t); self.contato(t)
        self.tg.quebrado = True
        with self.assertRaises(RuntimeError):
            self.a.avisar(t)
        self.tg.quebrado = False
        self.a.avisar(t); self.a.avisar(t)
        self.assertEqual(len(self.tg.enviados), 1)

    def test_lembrete_uma_vez_e_so_no_horario(self):
        t = self.em(2026, 12, 22, 23)
        self.contato(t); self.a.avisar(t)
        self.a.lembrar(t + 1200)
        self.assertEqual(len(self.tg.enviados), 1)
        manha = self.em(2026, 12, 23, 8)
        self.a.lembrar(manha); self.a.lembrar(manha + 60)
        self.assertEqual(len(self.tg.enviados), 2)
        self.assertIn("9 h 00", self.tg.enviados[1][0])

    def test_respondido_cancela_o_lembrete(self):
        t = self.em(2026, 12, 22, 10)
        self.contato(t); self.a.avisar(t)
        toque = {"callback_query": {"id": "q", "data": "ok:1", "message": {"message_id": 101, "chat": {"id": 7}}}}
        de_fora = {"callback_query": {"id": "q", "data": "ok:1", "message": {"message_id": 101, "chat": {"id": 8}}}}
        self.a.tratar(de_fora, t + 60)
        self.assertIsNone(self.a.db.execute("SELECT respondido_em FROM contatos").fetchone()[0])
        self.a.tratar(toque, t + 300); self.a.tratar(toque, t + 900)
        self.a.lembrar(t + 1200)
        self.assertEqual(len(self.tg.enviados), 1)
        self.assertIn("Respondido em 5 min", json.dumps(self.tg.chamadas, ensure_ascii=False))
        self.assertNotIn("10 min", json.dumps(self.tg.chamadas))

    def test_resumo_de_sexta(self):
        self.a.sexta(self.em(2026, 12, 21, 9))          # segunda: começa a contar
        self.contato(self.em(2026, 12, 22, 10))
        self.a.sexta(self.em(2026, 12, 25, 16, 59))
        self.assertEqual(self.tg.enviados, [])
        self.a.sexta(self.em(2026, 12, 25, 17)); self.a.sexta(self.em(2026, 12, 25, 18))
        self.assertEqual(len(self.tg.enviados), 1)
        self.assertIn("Sem resposta (1)", self.tg.enviados[0][0])
        self.a.sexta(self.em(2027, 1, 3, 9))            # desligado na sexta: manda no domingo
        self.assertIn("nenhum contato", self.tg.enviados[1][0])

    def test_planilha_sem_formula(self):
        self.contato(self.em(2026, 12, 22, 10), nome="=HYPERLINK(1)")
        self.assertIn(";'=HYPERLINK(1);", self.a.planilha().decode("utf-8-sig"))

    def test_email_ilegivel_vira_aviso(self):
        with mock.patch.object(atendente, "abrir_email", side_effect=ValueError), self.assertLogs("leads"):
            self.a.receber(b"x", self.em(2026, 12, 22, 10), "uid:1:2")
        self.a.avisar(self.em(2026, 12, 22, 10))
        self.assertIn("Abra a sua caixa", self.tg.enviados[0][0])


if __name__ == "__main__":
    unittest.main()
