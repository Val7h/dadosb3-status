"""Teste local (biblioteca padrão):  python teste_local.py"""
import json
import re
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import gerar_pagina as G
import verificar as V

AQUI = Path(__file__).parent
AGORA = datetime(2026, 10, 23, 12, 0, tzinfo=timezone.utc)


class TestePagina(unittest.TestCase):
    def test_exemplo(self):
        linhas = G.ler(AQUI / "exemplo" / "historico_exemplo.csv")
        inc = G.incidentes(linhas, AGORA)
        self.assertEqual(len(inc), 5)
        self.assertTrue(inc[0]["em_andamento"] and inc[0]["verificacao"] == "/")
        sitemap = [i for i in inc if i["verificacao"] == "/sitemap.xml"][0]
        self.assertEqual((sitemap["fim"] - sitemap["inicio"]).total_seconds(), 897)   # 07:30:12 a 07:45:09
        pagina = G.montar(linhas, AGORA)
        for proibido in ("<script", "http://", "https://", "@import", "<link"):
            self.assertNotIn(proibido, pagina)
        self.assertIn("Medido de fora do servidor do Dados B3. Dados da B3 e da CVM têm a própria fonte; veja /saude do site para a atualização dos dados", pagina)
        self.assertIn('lang="en"', pagina)

    def test_sem_historico(self):
        pagina = G.montar([], AGORA)
        self.assertIn("Tudo funcionando", pagina)
        self.assertIn("100,00 %", pagina)
        self.assertIn("Nenhum incidente registrado", pagina)

    def test_nao_reescreve_so_por_causa_do_carimbo(self):
        with tempfile.TemporaryDirectory() as d:
            saida = Path(d) / "index.html"
            self.assertTrue(G.gravar(saida, G.montar([], AGORA), AGORA))
            from datetime import timedelta
            depois = AGORA + timedelta(minutes=5)
            self.assertFalse(G.gravar(saida, G.montar([], depois), depois))        # mesma página, carimbo novo: não escreve
            muito_depois = AGORA + timedelta(minutes=90)
            self.assertTrue(G.gravar(saida, G.montar([], muito_depois), muito_depois))   # passou 1 h: renova o carimbo


class TesteVerificacao(unittest.TestCase):
    BOM = json.dumps({"build": {"estado": "ok"}, "cobertura_de_preco": {"dias_desde_o_ultimo_pregao": 1}}).encode()

    def test_saude(self):
        self.assertIsNone(V.conferir_saude(self.BOM, 6))
        self.assertIn("JSON", V.conferir_saude(b"<html>", 6))
        ruim = json.dumps({"build": {"estado": "falhou"}, "cobertura_de_preco": {"dias_desde_o_ultimo_pregao": 1}}).encode()
        self.assertIn("build.estado", V.conferir_saude(ruim, 6))
        velho = json.dumps({"build": {"estado": "ok"}, "cobertura_de_preco": {"dias_desde_o_ultimo_pregao": 9}}).encode()
        self.assertIn("9 dias", V.conferir_saude(velho, 6))

    def test_duas_tentativas_e_historico(self):
        chamadas = []

        def falso(url, tempo=20):
            chamadas.append(url)
            return (502, b"", 10) if url.endswith("/sitemap.xml") else (200, self.BOM, 10)
        with tempfile.TemporaryDirectory() as d:
            h = Path(d) / "status" / "historico.csv"
            rc = V.main(["--historico", str(h)], buscar_fn=falso, dorme=lambda s: None)
            self.assertEqual(rc, 1)
            self.assertEqual(sum(u.endswith("/sitemap.xml") for u in chamadas), 2)      # 2 tentativas
            linhas = h.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(linhas), 2)                                           # cabeçalho + 1 falha
            self.assertIn("https://dadosb3.com/sitemap.xml,502,10,HTTP 502", linhas[1])
            rc = V.main(["--historico", str(h)], buscar_fn=lambda u, t=20: (200, self.BOM, 5), dorme=lambda s: None)
            self.assertEqual(rc, 0)
            self.assertEqual(len(h.read_text(encoding="utf-8").splitlines()), 2)       # sucesso não escreve


def _sla(ligado=False, ativo=False, p50=None, n=0, motivo="radar desligado: nada visto", **extra):
    sla = {"radar_ligado": ligado, "atraso_por_fonte": {"fnet": {"itens_medidos": n, "p50_min": p50, "motivo": motivo}},
           "cobertura_lista_ex": {"fracao": None}, "alarme_fonte_parada": {"ativo": ativo, "texto": "Fonte parada: fnet."}}
    sla.update(extra)
    return json.dumps({"build": {"estado": "ok"}, "cobertura_de_preco": {"dias_desde_o_ultimo_pregao": 1},
                       "radar_proventos": {"estado": "nunca_rodou", "sla": sla}}).encode()


def _linha_proventos(pagina):
    """A linha da tabela de estado da verificação de proventos."""
    for linha in re.findall(r"<tr>.*?</tr>", pagina, re.S):
        if "Proventos: fonte parada" in linha and "<th scope" in linha:
            return linha
    raise AssertionError("linha de proventos ausente")


class TesteProventos(unittest.TestCase):
    def test_bloco_bom_desligado_e_ligado(self):
        self.assertEqual(V.conferir_proventos(_sla()), (None, "radar de proventos desligado (sem alarme)", "radar_desligado"))
        self.assertEqual(V.conferir_proventos(_sla(ligado=True, p50=12.5, n=4, motivo=None)), (None, None, "ok"))

    def test_bloco_ausente_so_avisa(self):
        motivo, nota, estado = V.conferir_proventos(TesteVerificacao.BOM)
        self.assertIsNone(motivo)
        self.assertIn("ainda não publicado", nota)
        self.assertEqual(estado, "nao_publicado")

    def test_falhas_do_bloco(self):
        self.assertEqual(V.conferir_proventos(_sla(ligado=True, ativo=True))[2], "fonte_parada")
        self.assertIn("fonte de proventos parada", V.conferir_proventos(_sla(ligado=True, ativo=True))[0])
        self.assertIn("radar desligado", V.conferir_proventos(_sla(ligado=False, ativo=True))[0])
        self.assertIn("nulo sem motivo", V.conferir_proventos(_sla(motivo=None))[0])
        self.assertIn("sem item medido", V.conferir_proventos(_sla(p50=0.0, n=0))[0])
        self.assertIn("incompleto", V.conferir_proventos(_sla(cobertura_lista_ex=None))[0])
        ruim = json.dumps({"radar_proventos": {"sla": {"estado": "erro_ao_ler", "erro": "DatabaseError"}}}).encode()
        self.assertIn("erro de leitura", V.conferir_proventos(ruim)[0])

    def test_radar_com_erro_de_leitura_sem_sla_e_falha(self):
        corpo = json.dumps({"radar_proventos": {"estado": "erro_ao_ler", "erro": "DatabaseError"}}).encode()
        motivo, _, estado = V.conferir_proventos(corpo)
        self.assertIn("radar_proventos com erro de leitura", motivo)
        self.assertEqual(estado, "falha")

    def test_reaproveita_o_saude_sem_pedido_novo_e_pula_se_o_saude_falhou(self):
        chamadas = []

        def falso(url, tempo=20):
            chamadas.append(url)
            return 200, _sla(), 5
        with tempfile.TemporaryDirectory() as d:
            h = Path(d) / "status" / "historico.csv"
            self.assertEqual(V.main(["--historico", str(h)], buscar_fn=falso, dorme=lambda s: None), 0)
            self.assertEqual(sum(u.endswith("/saude") for u in chamadas), 1)            # um pedido só ao /saude
            self.assertEqual(len(chamadas), len(V.CAMINHOS))
            self.assertEqual((h.parent / "proventos_estado.txt").read_text(encoding="utf-8").strip(), "radar_desligado")
            chamadas.clear()

            def saude_fora(url, tempo=20):
                chamadas.append(url)
                return (0, b"", 20000) if url.endswith("/saude") else (200, b"", 5)
            self.assertEqual(V.main(["--historico", str(h)], buscar_fn=saude_fora, dorme=lambda s: None), 1)
            self.assertEqual(sum(u.endswith("/saude") for u in chamadas), V.TENTATIVAS)   # sem pedido extra
            linhas = h.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(linhas), 2)                                               # só a falha do /saude
            self.assertNotIn("#proventos", linhas[1])
            self.assertEqual((h.parent / "proventos_estado.txt").read_text(encoding="utf-8").strip(), "radar_desligado")

    def test_falha_de_proventos_vai_ao_historico_sem_job_vermelho_nem_disponibilidade(self):
        with tempfile.TemporaryDirectory() as d:
            h = Path(d) / "status" / "historico.csv"
            rc = V.main(["--historico", str(h)], buscar_fn=lambda u, t=20: (200, _sla(ligado=True, ativo=True), 5),
                        dorme=lambda s: None)
            self.assertEqual(rc, 0)                                                    # sem e-mail novo
            linhas = h.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(linhas), 2)
            self.assertIn("https://dadosb3.com/saude#proventos,200,5,fonte de proventos parada", linhas[1])
            agora = G._tempo(linhas[1].split(",")[0])
            estado = (h.parent / "proventos_estado.txt").read_text(encoding="utf-8").strip()
            pagina = G.montar(G.ler(h), agora, None, estado)
            self.assertIn("Tudo funcionando", pagina)                                  # o estado geral não muda
            total = re.search(r'<tr class="tot">(.*?)</tr>', pagina, re.S).group(1)
            self.assertEqual(total.count("100,00 %"), 3)                               # nem a disponibilidade total
            linha = _linha_proventos(pagina)
            self.assertIn("Fonte parada", linha)
            self.assertNotIn("%", linha)
            inc = G.incidentes(G.ler(h), agora)
            self.assertEqual([i["verificacao"] for i in inc], ["/saude#proventos"])

    def test_linha_de_proventos_com_radar_desligado(self):
        pagina = G.montar([], AGORA, None, "radar_desligado")
        linha = _linha_proventos(pagina)
        self.assertIn("Radar desligado", linha)
        self.assertNotIn("No ar", linha)
        self.assertNotIn("%", linha)


if __name__ == "__main__":
    unittest.main(verbosity=2)
