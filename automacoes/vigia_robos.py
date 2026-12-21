# -*- coding: utf-8 -*-
# =============================================
# AUTOR          : Diego Candido
# DATA CRIACAO   : 26/09/2026
# DESCRICAO      : Vigia dos robos. Le a vw_saude_robos no Supabase e FALHA
#                  (exit 1) se algum robo estiver com ERRO, ATRASADO, TRAVADO
#                  ou NUNCA_RODOU. Roda no GitHub Actions: run vermelho = e-mail
#                  do GitHub, mais o aviso no Discord (#alertas). Todo dia
#                  manda tambem o resumo de todos os robos em #resumo-diario,
#                  de manha (09:00) e a tarde (16:00, depois do sync das 15:00),
#                  e repassa os avisos do sync do financas-app.
#
#                  25/11/2026: do Open Finance o Discord so ouve o status -
#                  "Ok, tudo em dia" no resumo ou "nao sincroniza desde <dia>"
#                  no #alertas. Movimentacao nova, lancamento para conferir e
#                  os demais avisos do sync ficam so no banco.
#
#                  Existe porque robo que nao roda nao avisa nada - o silencio
#                  dele e identico ao do sucesso. O vigia transforma "nao rodou"
#                  em uma falha que alguem recebe, sem precisar abrir o hub.
#
#                  24/11/2026: confere tambem o que faria TODOS pararem juntos:
#                  disparos do pg_cron recusados pelo GitHub (token do Vault) e
#                  tokens dos secrets vencidos ou perto de vencer.
#
#                  29/11/2026: o resumo mostra os minutos do GitHub Actions
#                  gastos no mes (cota do plano Free, so repos privados) e
#                  avisa em #alertas a partir de 80%.
#
#                  20/12/2026: a reserva confere o ultimo vigia das 09:00 que ja
#                  devia ter saido, nao "hoje". O schedule do GitHub chegou a
#                  atrasar 14-16 h (12 a 16/12): a reserva caia de madrugada,
#                  antes das 09:00 do dia novo, e acusava falso alarme.
# =============================================
from __future__ import annotations

import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).parent.parent))
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import lib_dscs as dl


RESERVA = "--reserva" in sys.argv

# Tokens dos secrets que, vencidos, param robos. Nome da variavel -> quem usa.
TOKENS = {
    "GH_PAT": "robô 001 (commits no daily-log)",
    "FINANCAS_DISPATCH_TOKEN": "disparo do sync e do backup",
    "GH_BILLING_TOKEN": "minutos do Actions no resumo",
}
AVISAR_DIAS_ANTES = 15

# GitHub Actions no plano Free: US$ 12 por mes de uso incluso (= 2.000 min de
# runner Linux a US$ 0,006/min), zerando no dia 1. So repositorio PRIVADO gasta:
# runner padrao em repo publico (este, com os robos) e gratis e nao conta.
ACTIONS_INCLUSO_USD = 12.0
ACTIONS_USD_MIN_LINUX = 0.006
ACTIONS_AVISAR_PCT = 80
MESES = ["janeiro", "fevereiro", "março", "abril", "maio", "junho", "julho",
         "agosto", "setembro", "outubro", "novembro", "dezembro"]

# Open Finance: o Pluggy atualiza cada banco 1x por dia e o sync roda 2x.
# Mais que isso sem dado novo = "nao sincroniza desde".
OF_LIMITE_HORAS = 36

TZ = ZoneInfo("America/Sao_Paulo")
SEMANA = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]


def quando(iso: str | None) -> str:
    """Horario legivel em Sao Paulo: "hoje 07:38", "ontem 13:09", "seg 07:12", "02/10 07:38"."""
    if not iso:
        return "nunca"
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)
    dias = (datetime.now(TZ).date() - dt.date()).days
    hora = dt.strftime("%H:%M")
    if dias == 0:
        return f"hoje {hora}"
    if dias == 1:
        return f"ontem {hora}"
    if 1 < dias < 7:
        return f"{SEMANA[dt.weekday()]} {hora}"
    return dt.strftime("%d/%m %H:%M")


def nome(r: dict) -> str:
    return re.sub(r"^\d+\s*-\s*", "", r["nome_carga"])


def robos_txt(n: int) -> str:
    return "1 robô" if n == 1 else f"{n} robôs"


def descrever_problema(r: dict) -> str:
    saude = r["saude"]
    ultima = quando(r.get("dta_fim") or r.get("dta_ini"))
    try:
        horas = f"há {float(r.get('horas_desde')):.0f} h"
    except (TypeError, ValueError):
        horas = ""
    if saude == "ERRO":
        motivo = re.sub(r"^⚠️\s*", "", r.get("mensagem") or "sem detalhe")
        return f"❌ {nome(r)}: deu erro ({ultima}) · {motivo}"
    if saude == "ATRASADO":
        return f"⏰ {nome(r)}: atrasado, última execução {ultima}" + (f" ({horas})" if horas else "")
    if saude == "TRAVADO":
        return f"🧊 {nome(r)}: travado, rodando desde {quando(r.get('dta_ini'))}"
    if saude == "NUNCA_RODOU":
        return f"❔ {nome(r)}: ainda não rodou nenhuma vez"
    return f"{nome(r)}: {saude}"


def conferir_disparos() -> list[str]:
    """Disparos do pg_cron nas ultimas 24 h recusados pelo GitHub (401/403/404:
    token do Vault vencido, revogado ou sem permissao). Sem a funcao no banco,
    so avisa no log: o vigia continua valendo para o resto."""
    try:
        disparos = dl.supabase_rpc("disparos_github_recentes") or []
    except Exception as e:  # noqa: BLE001
        print(f"(nao consegui ler os disparos do pg_cron: {e})", file=sys.stderr)
        return []
    ruins = [d for d in disparos if not (d.get("status_http") and 200 <= d["status_http"] < 300)]
    if not ruins:
        return []
    codigos = sorted({str(d.get("status_http") or "sem resposta") for d in ruins})
    return [f"🔑 {len(ruins)} disparo(s) do pg_cron recusado(s) pelo GitHub (HTTP {', '.join(codigos)}): "
            "confira o token github_dispatch_token no Vault do DMP"]


def conferir_tokens() -> list[str]:
    """Tokens dos secrets: invalido ou vencendo em ate AVISAR_DIAS_ANTES dias.
    Token sem data de validade passa direto. Ausente (rodando no PC) e ignorado."""
    problemas = []
    env = dl.ler_env()
    for nome_var, uso in TOKENS.items():
        valor = env.get(nome_var)
        if not valor:
            continue
        try:
            info = dl.validade_token_github(valor)
        except Exception as e:  # noqa: BLE001 - GitHub fora do ar nao e problema do token
            print(f"(nao consegui conferir {nome_var}: {e})", file=sys.stderr)
            continue
        if not info["valido"]:
            problemas.append(f"🔑 Token {nome_var} recusado pelo GitHub (HTTP {info['status']}): {uso} vai parar")
        elif info["expira"]:
            dias = (info["expira"] - datetime.now(timezone.utc)).days
            if dias <= AVISAR_DIAS_ANTES:
                data = info["expira"].astimezone(TZ).strftime("%d/%m/%Y")
                problemas.append(f"🔑 Token {nome_var} vence em {max(dias, 0)} dia(s), {data}: {uso}")
        print(f"{nome_var:<24} HTTP {info['status']} | validade: {info['expira'] or 'sem vencimento'}")
    return problemas


ICONE_SAUDE = {"OK": "✅", "RODANDO": "🔄", "ERRO": "❌", "ATRASADO": "⏰", "TRAVADO": "🧊", "NUNCA_RODOU": "❔"}


def eh_open_finance(r: dict) -> bool:
    return "open finance" in r["nome_carga"].lower()


def status_open_finance() -> tuple[str, str | None] | None:
    """(linha do resumo, alerta ou None) a partir da ultima sincronizacao de
    cada conta. Vale a mais antiga entre o sync que deu certo e a atualizacao
    do banco no Pluggy. None = nao consegui ler (fica a linha normal do robo)."""
    try:
        contas = dl.supabase_rpc("status_openfinance") or []
    except Exception as e:  # noqa: BLE001
        print(f"(nao consegui ler o status do Open Finance: {e})", file=sys.stderr)
        return None
    if not contas:
        return None

    def ultima(c: dict) -> datetime | None:
        datas = [datetime.fromisoformat(c[k].replace("Z", "+00:00"))
                 for k in ("ultimo_sync", "pluggy_atualizado") if c.get(k)]
        return min(datas) if c.get("ultimo_sync") else None

    agora = datetime.now(timezone.utc)
    paradas = [(c, ultima(c)) for c in contas]
    paradas = [(c, d) for c, d in paradas if d is None or (agora - d).total_seconds() > OF_LIMITE_HORAS * 3600]
    if not paradas:
        return "✅ **Open Finance** · Ok, tudo em dia", None

    datas = [d for _, d in paradas if d]
    desde = min(datas).astimezone(TZ).strftime("%d/%m") if datas else "sempre"
    bancos = sorted({c["conta"].split()[0] for c, _ in paradas})
    quais = "" if len(paradas) == len(contas) else f" ({', '.join(bancos)})"
    texto = f"Open Finance não sincroniza desde {desde}{quais}"
    return f"⚠️ **{texto}**", f"⚠️ {texto}"


def fmt_min(valor: float) -> str:
    return f"{valor:,.0f}".replace(",", ".")


def minutos_actions() -> tuple[str, str | None] | None:
    """(linha do resumo, alerta ou None) com os minutos do GitHub Actions do mes.

    Le o relatorio de uso da conta (precisa do GH_BILLING_TOKEN: fine-grained
    so com "Plan: read" da conta) e soma o que os repositorios privados
    gastaram, em dolar, convertido para minutos Linux - assim um runner
    Windows/macOS, que custa mais por minuto, pesa o que pesa na cota.
    Repositorio publico aparece a parte, como gratis. None = token ausente
    (rodando no PC) ou GitHub fora: o resumo sai sem a linha."""
    token = dl.ler_env().get("GH_BILLING_TOKEN")
    if not token:
        print("(sem GH_BILLING_TOKEN: resumo sai sem os minutos do Actions)", file=sys.stderr)
        return None
    agora = datetime.now(timezone.utc)
    cab = {"Accept": "application/vnd.github+json", "User-Agent": "vigia_robos"}
    try:
        status, uso = dl.chamar_api_json(
            f"https://api.github.com/users/{DONO}/settings/billing/usage?year={agora.year}&month={agora.month}",
            token=token, cabecalhos=cab)
        if status != 200:
            print(f"(uso do Actions: HTTP {status} {uso.get('message', '')})", file=sys.stderr)
            return None
        # Lista publica: o token nao tem acesso a repositorio, nem precisa
        status, repos = dl.chamar_api_json(
            f"https://api.github.com/users/{DONO}/repos?type=owner&per_page=100", cabecalhos=cab)
    except Exception as e:  # noqa: BLE001
        print(f"(nao consegui ler o uso do Actions: {e})", file=sys.stderr)
        return None
    publicos = {r["name"] for r in repos} if status == 200 and isinstance(repos, list) else set()

    privado_usd = publico_usd = 0.0
    for item in uso.get("usageItems", []):
        if item.get("product") != "actions" or str(item.get("unitType", "")).lower() != "minutes":
            continue
        if item.get("repositoryName") in publicos:
            publico_usd += item.get("grossAmount") or 0
        else:
            privado_usd += item.get("grossAmount") or 0

    limite = ACTIONS_INCLUSO_USD / ACTIONS_USD_MIN_LINUX
    usados = privado_usd / ACTIONS_USD_MIN_LINUX
    gratis = publico_usd / ACTIONS_USD_MIN_LINUX
    pct = usados / limite * 100
    sobram = max(limite - usados, 0)
    proximo = datetime(agora.year + agora.month // 12, agora.month % 12 + 1, 1)
    dias_mes = (proximo - datetime(agora.year, agora.month, 1)).days
    projecao = usados / (agora.day - 1 + agora.hour / 24 + 1e-9) * dias_mes if agora.day > 1 else None

    icone = "⚠️" if pct >= ACTIONS_AVISAR_PCT else "⏱️"
    linha = (f"{icone} **GitHub Actions** · {fmt_min(usados)} de {fmt_min(limite)} min em {MESES[agora.month - 1]} "
             f"({pct:.0f}%), sobram {fmt_min(sobram)} · zera em {proximo.strftime('%d/%m')}")
    detalhes = []
    if projecao is not None:
        detalhes.append(f"no ritmo atual, ~{fmt_min(projecao)} min até o fim do mês")
    if gratis:
        detalhes.append(f"repos públicos: {fmt_min(gratis)} min, grátis")
    if detalhes:
        linha += "\n  " + " · ".join(detalhes)
    print(f"Actions: {usados:.0f}/{limite:.0f} min privados ({pct:.0f}%), {gratis:.0f} min publicos")

    alerta = None
    if pct >= ACTIONS_AVISAR_PCT:
        alerta = (f"⏱️ GitHub Actions: {fmt_min(usados)} de {fmt_min(limite)} min do plano Free já usados "
                  f"({pct:.0f}%); ao acabar, os workflows dos repos privados param até {proximo.strftime('%d/%m')}")
    return linha, alerta


def enviar_resumo_diario(robos: list[dict], problemas: list[str], linha_of: str | None = None,
                         linha_actions: str | None = None) -> bool:
    """Uma mensagem por dia em #resumo-diario: cada robo com a ultima execucao e
    a mensagem dela, mais o que precisa de atencao. O robo do Open Finance
    aparece so com o status. Chega sem apitar. Devolve True se chegou."""
    linhas = []
    for r in robos:
        if linha_of and eh_open_finance(r):
            linhas.append(linha_of)
            continue
        msg = re.sub(r"\s+", " ", (r.get("mensagem") or "").strip())
        msg = msg[:110] + "…" if len(msg) > 110 else msg
        linhas.append(f"{ICONE_SAUDE.get(r['saude'], '•')} **{nome(r)}** · {quando(r.get('dta_fim') or r.get('dta_ini'))}"
                      + (f"\n  {msg}" if msg else ""))
    if linha_actions:
        linhas += ["", linha_actions]
    if problemas:
        linhas += ["", "**Precisa de atenção:**", *problemas]
    titulo = f"📋 Resumo da {turno()} de {datetime.now(TZ).strftime('%d/%m')}: " + (
        f"{len(problemas)} ponto(s) de atenção" if problemas else f"{robos_txt(len(robos))} em dia")
    return dl.notificar_discord("resumo", titulo, "\n".join(linhas), nivel="atencao" if problemas else "ok",
                                silencioso=True)


DONO = "diegoscs"
REPO = f"{DONO}/ambiente_dev"
ORIGENS_PROPRIAS = ("vigia", "saude_dmc")  # avisos que ja vao direto ao Discord


def turno() -> str:
    """manha (vigia das 09:00) ou tarde (vigia das 16:00, depois do sync das 15:00)."""
    return "manhã" if datetime.now(TZ).hour < 13 else "tarde"


HORA_VIGIA = 9                          # vigia da manha pelo pg_cron (12:00 UTC)
FOLGA_DEPOIS = timedelta(minutes=30)    # tempo para o disparo das 09:00 aparecer
FOLGA_ANTES = timedelta(minutes=10)     # relogio do pg_cron x GitHub


def ultimo_vigia_esperado(agora: datetime) -> datetime:
    """09:00 (SP) mais recente que ja devia ter rodado: hoje, se ja passou das
    09:30; senao, ontem. Assim a reserva atrasada de madrugada confere o dia
    anterior em vez de cobrar um vigia que ainda nem chegou a hora."""
    alvo = agora.astimezone(TZ).replace(hour=HORA_VIGIA, minute=0, second=0, microsecond=0)
    if agora < alvo + FOLGA_DEPOIS:
        alvo -= timedelta(days=1)
    return alvo


def execucoes_do_vigia() -> list[dict] | None:
    """Ultimas execucoes deste workflow no GitHub (o historico do proprio vigia).
    Precisa do GH_TOKEN do Actions; fora dele (no PC) devolve None."""
    token = dl.ler_env().get("GH_TOKEN")
    if not token:
        return None
    try:
        status, dados = dl.chamar_api_json(
            f"https://api.github.com/repos/{REPO}/actions/workflows/vigia_robos.yml/runs?per_page=10",
            token=token, cabecalhos={"Accept": "application/vnd.github+json", "User-Agent": "vigia_robos"})
    except Exception as e:  # noqa: BLE001
        print(f"(nao consegui ler as execucoes do vigia: {e})", file=sys.stderr)
        return None
    if status != 200:
        print(f"(execucoes do vigia: HTTP {status})", file=sys.stderr)
        return None
    atual = os.environ.get("GITHUB_RUN_ID")
    return [r for r in dados.get("workflow_runs", []) if str(r.get("id")) != atual]


# Avisos de fora que o Discord nao recebe: o Open Finance aparece so pelo
# status (status_open_finance). Sao marcados como lidos para nao acumular.
ORIGENS_SO_NO_BANCO = ("sync_openfinance",)


def repassar_avisos_externos() -> int:
    """Avisos que robos de fora deixam em notificacoes_hub (via
    notificar_hub_externo). Os do sync do Open Finance so sao marcados como
    lidos; os de outra origem vao ao #alertas. Devolve quantos repassou."""
    try:
        pendentes = dl.supabase_ler(
            "notificacoes_hub?select=id,origem,nivel,titulo,detalhe&lida=is.false&order=dta_add")
    except Exception as e:  # noqa: BLE001
        print(f"(nao consegui ler os avisos pendentes: {e})", file=sys.stderr)
        return 0
    pendentes = [n for n in pendentes if n.get("origem") not in ORIGENS_PROPRIAS]
    silenciosos = [n for n in pendentes if n.get("origem") in ORIGENS_SO_NO_BANCO]
    repassar = [n for n in pendentes if n.get("origem") not in ORIGENS_SO_NO_BANCO]

    if silenciosos:
        dl.supabase_atualizar("notificacoes_hub", f"id=in.({','.join(str(n['id']) for n in silenciosos)})",
                              {"lida": True})
    if not repassar:
        return 0
    texto = "\n".join(f"• **{n['titulo']}**" + (f"\n  {n['detalhe'][:300]}" if n.get("detalhe") else "")
                      for n in repassar)
    if dl.notificar_discord("alertas", f"📨 {len(repassar)} aviso(s) dos robôs de fora", texto, nivel="atencao"):
        dl.supabase_atualizar("notificacoes_hub", f"id=in.({','.join(str(n['id']) for n in repassar)})",
                              {"lida": True})
    return len(repassar)


def main() -> int:
    execucoes = execucoes_do_vigia()

    # --reserva: o schedule do GitHub (meio-dia). O vigia de verdade sai as
    # 09:00 pelo pg_cron; se alguma execucao dele ja deu certo hoje, a reserva
    # nao tem o que fazer. Se nao, o disparo falhou - e isso vira um problema.
    problemas = []
    if RESERVA:
        # O schedule do GitHub atrasa horas (ja chegou a 16 h) e pode cair de
        # madrugada, antes do vigia do dia. Por isso a conta e pelo ultimo
        # 09:00 que ja passou (com folga), e nao pela data de hoje.
        esperado = ultimo_vigia_esperado(datetime.now(TZ))
        rodou = execucoes is not None and any(
            r.get("event") == "workflow_dispatch" and r.get("conclusion") in ("success", "failure")
            and datetime.fromisoformat(r["created_at"].replace("Z", "+00:00")) >= esperado - FOLGA_ANTES
            for r in execucoes)
        if rodou:
            print(f"Reserva: o vigia de {esperado:%d/%m %H:%M} ja passou - nada a fazer.")
            return 0
        problemas.append(
            f"🛰️ O vigia das 09:00 ({esperado:%d/%m}) não rodou: o disparo pelo Supabase (pg_cron) "
            "pode ter falhado. Confira o token github_dispatch_token no Vault."
        )

    problemas += conferir_disparos()
    problemas += conferir_tokens()
    repassados = repassar_avisos_externos()
    if repassados:
        print(f"{repassados} aviso(s) de robos de fora repassado(s) ao Discord.")
    of = status_open_finance()
    if of and of[1]:
        problemas.append(of[1])
    actions = minutos_actions()
    if actions and actions[1]:
        problemas.append(actions[1])

    robos = dl.ler_saude_robos()
    if not robos and not problemas:
        print("Nenhum robo ativo em vw_saude_robos - nada a vigiar.")
        return 0

    for r in robos:
        horas = r.get("horas_desde") or "?"
        print(
            f"{r['nome_carga']:<24} {r['saude']:<12} "
            f"ha {horas} h | {r.get('ambiente') or '-'} | {r.get('mensagem') or ''}"
        )
        # Open Finance: o alerta e o "nao sincroniza desde", nao o estado do robo
        if r["saude"] not in dl.SAUDE_BOA and not (of and eh_open_finance(r)):
            problemas.append(descrever_problema(r))

    enviar_resumo_diario(robos, problemas, of[0] if of else None, actions[0] if actions else None)

    if problemas:
        n = len(problemas)
        titulo = problemas[0] if n == 1 else f"⚠️ {n} pontos precisam de atenção"
        print(f"\nATENCAO: {'; '.join(problemas)}", file=sys.stderr)
        dl.notificar_discord("alertas", titulo, "\n".join(problemas) if n > 1 else None, nivel="atencao")
        return 1

    # "Voltou ao normal": a execucao anterior do vigia tinha falhado (achou problema).
    anterior = next((r for r in (execucoes or []) if r.get("status") == "completed"), None)
    if anterior and anterior.get("conclusion") == "failure":
        em_dia = "\n".join(f"• {nome(r)} · {quando(r.get('dta_fim') or r.get('dta_ini'))}" for r in robos)
        dl.notificar_discord("alertas", f"✅ Voltou ao normal: {robos_txt(len(robos))} em dia", em_dia,
                             nivel="ok", silencioso=True)
    print(f"\nOK: {len(robos)} robo(s) em dia.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
