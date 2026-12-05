#!/usr/bin/env python3
"""Verificação externa do Dados B3 (biblioteca padrão; roda no GitHub Actions, fora do servidor do site).

Faz GET em cada endereço (tempo limite de 20 s, 2 tentativas) e confere o que precisa estar certo.
Quando algo falha, ACRESCENTA uma linha por verificação em status/historico.csv e sai com código 1
(o job falha e o GitHub avisa o dono por e-mail). Quando tudo passa, não escreve nada e sai com 0.

A verificação dos NÚMEROS DO SLA DE PROVENTOS (`/saude#proventos`, desde 05/12/2026) é à parte: lê o bloco
`radar_proventos.sla` do /saude (atraso p50/p95 por fonte, cobertura pela lista EX, alarme de fonte parada). Falha dela
vai para o histórico (aparece na página de status), mas NÃO deixa o job vermelho (sem e-mail novo) e NÃO entra na
disponibilidade do SLA: pela decisão do dono, o atraso de proventos é medido e público, sem crédito; reavaliado na revisão depois de 90 dias.
Enquanto o site ainda não publica o bloco, a verificação só avisa no log.

Uso:  python verificar.py [--base https://dadosb3.com] [--historico status/historico.csv] [--limite-dias 6]
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE_PADRAO = "https://dadosb3.com"
CAMINHOS = ("/saude", "/", "/acoes/PETR4", "/fiis/mxrf11", "/sitemap.xml", "/mcp")
CABECALHO = ("data_utc", "url", "codigo", "tempo_ms", "motivo")
TEMPO_LIMITE_S = 20
TENTATIVAS = 2
PAUSA_ENTRE_TENTATIVAS_S = 5
USER_AGENT = "DadosB3-monitor-externo/1.0 (+status)"
CAMINHO_PROVENTOS = "/saude#proventos"     # o fragmento separa esta verificação da /saude no histórico e na página


def buscar(url: str, tempo_limite: float = TEMPO_LIMITE_S) -> tuple[int, bytes, int]:
    """(código HTTP, corpo, tempo em ms). Código 0 = sem resposta (rede, tempo esgotado, DNS)."""
    inicio = time.monotonic()
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=tempo_limite) as r:
            corpo = r.read(2_000_000)
            return r.status, corpo, int((time.monotonic() - inicio) * 1000)
    except urllib.error.HTTPError as e:
        return e.code, b"", int((time.monotonic() - inicio) * 1000)
    except Exception:  # noqa: BLE001 - rede, DNS, TLS, tempo esgotado
        return 0, b"", int((time.monotonic() - inicio) * 1000)


def conferir_saude(corpo: bytes, limite_dias: int) -> str | None:
    """None se está tudo certo; senão o motivo, em uma frase."""
    try:
        d = json.loads(corpo.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return "resposta não é JSON válido"
    if not isinstance(d, dict):
        return "JSON inesperado (não é um objeto)"
    estado = (d.get("build") or {}).get("estado")
    if estado != "ok":
        return f"build.estado = {estado!r} (esperado 'ok')"
    dias = (d.get("cobertura_de_preco") or {}).get("dias_desde_o_ultimo_pregao")
    if not isinstance(dias, int):
        return "cobertura_de_preco.dias_desde_o_ultimo_pregao ausente"
    if dias > limite_dias:
        return f"último pregão há {dias} dias (limite {limite_dias})"
    return None


def conferir_proventos(corpo: bytes) -> tuple[str | None, str | None, str]:
    """(motivo da falha ou None, observação para o log ou None, estado) do bloco `radar_proventos.sla` do /saude.
    Estado: ok | fonte_parada | radar_desligado | falha | nao_publicado.

    Falha: bloco do radar ou do SLA com erro de leitura, bloco incompleto, percentil nulo sem motivo, número sem item
    medido, alarme aceso com o radar desligado, ou fonte parada (alarme aceso). JSON ilegível já é falha da verificação
    /saude e aqui só vira observação; site ainda sem o bloco (antes do deploy) também."""
    try:
        d = json.loads(corpo.decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None, "resposta não é JSON (a verificação /saude já registra)", "nao_publicado"
    rp = d.get("radar_proventos") if isinstance(d, dict) else None
    if rp is None:
        return None, "bloco radar_proventos ainda não publicado pelo site", "nao_publicado"
    if not isinstance(rp, dict):
        return "radar_proventos não é um objeto", None, "falha"
    if rp.get("estado") == "erro_ao_ler":
        return f"radar_proventos com erro de leitura ({rp.get('erro')})", None, "falha"
    sla = rp.get("sla")
    if sla is None:
        # o bloco do radar já existe em produção desde o lote 2; o `sla` só chega com o deploy da F7
        return None, "bloco radar_proventos.sla ainda não publicado pelo site", "nao_publicado"
    if not isinstance(sla, dict):
        return "radar_proventos.sla não é um objeto", None, "falha"
    if sla.get("estado") == "erro_ao_ler":
        return f"radar_proventos.sla com erro de leitura ({sla.get('erro')})", None, "falha"
    for campo in ("atraso_por_fonte", "cobertura_lista_ex", "alarme_fonte_parada"):
        if not isinstance(sla.get(campo), dict):
            return f"radar_proventos.sla incompleto: falta {campo}", None, "falha"
    for fonte, m in sorted(sla["atraso_por_fonte"].items()):
        if not isinstance(m, dict):
            return f"atraso da fonte {fonte} não é um objeto", None, "falha"
        p50, n = m.get("p50_min"), m.get("itens_medidos")
        if p50 is None and not m.get("motivo"):
            return f"atraso da fonte {fonte}: p50 nulo sem motivo", None, "falha"
        if p50 is not None and not n:
            return f"atraso da fonte {fonte}: p50 = {p50} sem item medido", None, "falha"
    alarme = sla["alarme_fonte_parada"]
    if not isinstance(alarme.get("ativo"), bool):
        return "alarme_fonte_parada.ativo ausente", None, "falha"
    if alarme["ativo"] and sla.get("radar_ligado") is False:
        return "alarme de fonte parada aceso com o radar desligado", None, "falha"
    if alarme["ativo"]:
        return f"fonte de proventos parada: {alarme.get('texto') or 'sem texto'}", None, "fonte_parada"
    if sla.get("radar_ligado") is False:
        return None, "radar de proventos desligado (sem alarme)", "radar_desligado"
    return None, None, "ok"


def gravar_estado_proventos(arquivo: Path, estado: str) -> bool:
    """Grava o estado atual da verificação de proventos (lido pela página). Só escreve quando muda. True se escreveu."""
    if arquivo.exists() and arquivo.read_text(encoding="utf-8").strip() == estado:
        return False
    arquivo.parent.mkdir(parents=True, exist_ok=True)
    arquivo.write_text(estado + "\n", encoding="utf-8", newline="\n")
    return True


def verificar_um(url: str, saude: bool, limite_dias: int, buscar_fn=buscar,
                 dorme=time.sleep) -> tuple[int, int, str | None, bytes]:
    """(código, tempo_ms, motivo ou None, corpo). Até TENTATIVAS vezes; a última resposta é a que vale. O corpo serve
    para a verificação de proventos reaproveitar o /saude já baixado, sem pedido novo."""
    codigo, ms, motivo, corpo = 0, 0, "sem tentativa", b""
    for i in range(TENTATIVAS):
        codigo, corpo, ms = buscar_fn(url)
        if codigo == 200:
            motivo = conferir_saude(corpo, limite_dias) if saude else None
        elif codigo == 0:
            motivo = "sem resposta (rede ou tempo esgotado)"
        else:
            motivo = f"HTTP {codigo}"
        if motivo is None:
            return codigo, ms, None, corpo
        if i + 1 < TENTATIVAS:
            dorme(PAUSA_ENTRE_TENTATIVAS_S)
    return codigo, ms, motivo, corpo


def anexar(historico: Path, linhas: list[list]) -> None:
    historico.parent.mkdir(parents=True, exist_ok=True)
    novo = not historico.exists() or historico.stat().st_size == 0
    with historico.open("a", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        if novo:
            w.writerow(CABECALHO)
        w.writerows(linhas)


def main(argv=None, buscar_fn=buscar, dorme=time.sleep) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=BASE_PADRAO)
    ap.add_argument("--historico", default="status/historico.csv")
    ap.add_argument("--limite-dias", type=int, default=6)
    ap.add_argument("--estado-proventos", default=None,
                    help="arquivo do estado atual de proventos; padrão: proventos_estado.txt ao lado do histórico")
    a = ap.parse_args(argv)
    agora = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    falhas = []
    saude = None                       # (código, ms, corpo) do /saude, só se a verificação principal passou
    for caminho in CAMINHOS:
        url = a.base.rstrip("/") + caminho
        codigo, ms, motivo, corpo = verificar_um(url, caminho == "/saude", a.limite_dias, buscar_fn, dorme)
        print(f"{'ok   ' if motivo is None else 'FALHA'} {url} -> {codigo} em {ms} ms" + (f" ({motivo})" if motivo else ""))
        if motivo is not None:
            falhas.append([agora, url, codigo, ms, motivo])
        elif caminho == "/saude":
            saude = (codigo, ms, corpo)
    # os números do SLA de proventos: reaproveitam o corpo do /saude (nenhum pedido a mais, o job cabe no tempo);
    # vão ao histórico, mas não ficam vermelhos nem entram na disponibilidade
    url = a.base.rstrip("/") + CAMINHO_PROVENTOS
    proventos = []
    if saude is None:
        print(f"pulado {url} (o /saude falhou; a disponibilidade fica com a verificação /saude)")
    else:
        codigo, ms, corpo = saude
        motivo, nota, estado = conferir_proventos(corpo)
        rotulo = "ok   " if motivo is None else "FALHA"
        print(f"{rotulo} {url} -> {codigo} em {ms} ms" + (f" ({motivo}; sem e-mail, fora da disponibilidade)" if motivo else "")
              + (f" [{nota}]" if nota else ""))
        if motivo:
            proventos.append([agora, url, codigo, ms, motivo])
        arq = Path(a.estado_proventos) if a.estado_proventos else Path(a.historico).parent / "proventos_estado.txt"
        gravar_estado_proventos(arq, estado)
    if falhas or proventos:
        anexar(Path(a.historico), falhas + proventos)
    return 1 if falhas else 0


if __name__ == "__main__":
    sys.exit(main())
