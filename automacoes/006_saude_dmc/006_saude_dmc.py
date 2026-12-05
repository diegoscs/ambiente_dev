# -*- coding: utf-8 -*-
# =============================================
# AUTOR          : Diego Candido
# DATA CRIACAO   : 24/11/2026
# DESCRICAO      : Saude do DMC (banco dos apps de clientes), so LENDO: site
#                  de cada app, API, Auth, Edge Function, RLS, tamanho do banco
#                  e assinaturas. Erro = run vermelho, ERROR no hub e aviso em
#                  #alertas + canal do app; aviso = hub + canal do app (cada
#                  canal so recebe o que e do seu app). Regras em automacoes\PADRAO_ROBOS.md.
# =============================================
from __future__ import annotations

import os
import sys
from pathlib import Path

# --- bootstrap padrao: encoding + caminho da lib (nesta ordem, antes dos imports)
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).parent.parent.parent))
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from datetime import datetime, timezone

import psycopg

import lib_dscs as dl

# ─── configuracao ────────────────────────────────────────────────────────────
# --dry-run -> faz todas as checagens, mas nao registra status nem notifica.
# --status  -> mostra a configuracao e sai.
DEBUG = False
DRY_RUN = "--dry-run" in sys.argv
STATUS = "--status" in sys.argv

IDCARGA = 6  # ★ mesmo numero da pasta e do id_carga em public.controle_cargas
NOME_ROBO = "saude_dmc"
# Checagens do DMC inteiro (Auth, tamanho) avisam neste canal, como antes.
CANAL_GERAL = "estoque"     # #cliente-estoque (erro vai tambem para #alertas)

BASE = Path(__file__).resolve().parent

SITE_LENTO_MS = 5000
BANCO_AVISO_MB = 400   # o plano gratis tem 500 MB
VENCENDO_DIAS = 7

TENTATIVAS = 3
SEGUNDOS_ENTRE_TENTATIVAS = 20

# Checagens que passaram nesta execucao (vai para o qtd_itens).
ITENS_FEITOS = 0

# Regra de escrita igual a estoque.pode_escrever() e agenda.pode_atender():
# pode lancar quem nao esta bloqueado e e cortesia, ou esta no teste, ou pagou
# (com 5 dias de folga). {tabela} = onde cada app guarda a assinatura.
SQL_ASSINATURAS = """
with e as (
  select bloqueado, cortesia,
         greatest(coalesce(teste_ate, date '1900-01-01'),
                  coalesce(pago_ate + 5, date '1900-01-01')) as libera_ate
    from {schema}.{tabela}
)
select count(*)                                                        as negocios,
       count(*) filter (where bloqueado)                               as bloqueados,
       count(*) filter (where not bloqueado and cortesia)              as cortesia,
       count(*) filter (where not bloqueado and not cortesia
                          and libera_ate < {schema}.hoje())           as vencidos,
       count(*) filter (where not bloqueado and not cortesia
                          and libera_ate >= {schema}.hoje()
                          and libera_ate < {schema}.hoje() + %s)       as vencendo
  from e
"""

SQL_ULTIMO_LANCAMENTO_ESTOQUE = """
select max(m) from (
  select max(criado_em) m from estoque.usos
  union all select max(criado_em) from estoque.compras
  union all select max(criado_em) from estoque.ganhos
) s
"""

SQL_ULTIMO_LANCAMENTO_AGENDA = "select max(created_at) from agenda.agendamentos"

SQL_ULTIMO_LANCAMENTO_ORGANOGRAMA = "select max(atualizado_em) from organograma.meses"

# Apps de cliente no DMC. Cliente novo = uma entrada aqui (ate o cadastro
# plataforma.apps existir). canal = canal do Discord que recebe os avisos do app.
# tabela_assinatura None = app sem cobranca (nao confere assinatura).
APPS = [
    {"nome": "estoque-tattoo", "site": "https://estoque-tattoo-rho.vercel.app", "schema": "estoque",
     "tabela_api": "estoques", "tabela_assinatura": "estoques", "funcoes": ("estoque-admin",),
     "sql_ultimo": SQL_ULTIMO_LANCAMENTO_ESTOQUE, "canal": "estoque"},
    {"nome": "agendacliente", "site": "https://agendacliente.vercel.app", "schema": "agenda",
     "tabela_api": "assinaturas", "tabela_assinatura": "assinaturas", "funcoes": (),
     "sql_ultimo": SQL_ULTIMO_LANCAMENTO_AGENDA, "canal": "alertas"},
    {"nome": "organograma", "site": "https://organograma-inovector.vercel.app", "schema": "organograma",
     "tabela_api": "organizacoes", "tabela_assinatura": None, "funcoes": (),
     "sql_ultimo": SQL_ULTIMO_LANCAMENTO_ORGANOGRAMA, "canal": "alertas"},
]

# Erros desta execucao por canal de cliente (o alerta de erro do canal do
# cliente so leva o que e do app dele).
ERROS_POR_CANAL: dict[str, list[str]] = {}


def validar_configuracao() -> None:
    env = dl.ler_env()
    faltando = [c for c in ("SUPABASE_DMC_URL", "SUPABASE_DMC_KEY", "SUPABASE_DMC_DB_URL") if not env.get(c)]
    if not (DEBUG or DRY_RUN):
        faltando += [c for c in ("SUPABASE_URL", "SUPABASE_KEY") if not env.get(c)]
    if faltando:
        raise ValueError(f"Faltam variaveis no ambiente/.env: {', '.join(faltando)}")


# ─── checagens (cada uma devolve uma lista de (nivel, texto, canal)) ─────────
# nivel: "ok" | "aviso" | "erro". Texto curto, sem nome de cliente: o log do
# Actions deste repo e publico. canal: para onde vai o aviso no Discord.

Checagem = tuple[str, str, str]


def checar_site(nome: str, url: str, canal: str) -> list[Checagem]:
    r = dl.conferir_site(url)
    if r["status"] != 200:
        return [("erro", f"site {nome} fora do ar ({r['erro'] or r['status']})", canal)]
    if r["ms"] > SITE_LENTO_MS:
        return [("aviso", f"site {nome} lento: {r['ms'] / 1000:.1f} s", canal)]
    return [("ok", f"site {nome} {r['ms']:.0f} ms", canal)]


def _cabecalhos(extras: dict[str, str] | None = None) -> dict[str, str]:
    chave = dl.obter_variavel("SUPABASE_DMC_KEY")
    return {"apikey": chave, "Authorization": f"Bearer {chave}", **(extras or {})}


def checar_api(nome: str, schema: str, tabela: str, canal: str) -> list[Checagem]:
    """GET numa tabela do app pela API: confere tambem que o schema segue
    exposto na Data API (sem isso o app inteiro para)."""
    url = dl.obter_variavel("SUPABASE_DMC_URL").rstrip("/")
    status, payload = dl.executar_com_retry(
        "API do DMC",
        lambda: dl.chamar_api_json(f"{url}/rest/v1/{tabela}?select=*&limit=1",
                                   cabecalhos=_cabecalhos({"Accept-Profile": schema}), timeout=30),
        TENTATIVAS, SEGUNDOS_ENTRE_TENTATIVAS,
    )
    if status != 200:
        detalhe = str(payload.get("message", "")) if isinstance(payload, dict) else ""
        return [("erro", f"{nome}: API do DMC respondeu HTTP {status} ({detalhe[:80]})", canal)]
    return [("ok", f"API {schema}", canal)]


def checar_auth() -> list[Checagem]:
    url = dl.obter_variavel("SUPABASE_DMC_URL").rstrip("/")
    status, payload = dl.chamar_api_json(f"{url}/auth/v1/settings", cabecalhos=_cabecalhos(), timeout=30)
    if status != 200:
        return [("erro", f"Auth do DMC respondeu HTTP {status}", CANAL_GERAL)]
    if not payload.get("disable_signup"):
        return [("erro", "Auth do DMC com cadastro aberto ligado: qualquer um cria conta", CANAL_GERAL)]
    return [("ok", "Auth fechado", CANAL_GERAL)]


def checar_funcoes(nomes: tuple[str, ...], canal: str) -> list[Checagem]:
    """Chama cada Edge Function SEM login de usuario (so a apikey, que passa o
    portao da Supabase). Esperado: a propria funcao recusar ({"ok": false},
    "Faca login de novo."). 404 = sumiu; 5xx = quebrada; aceitar = furo."""
    url = dl.obter_variavel("SUPABASE_DMC_URL").rstrip("/")
    resultado = []
    for nome in nomes:
        try:
            status, payload = dl.chamar_api_json(f"{url}/functions/v1/{nome}", "POST", corpo={},
                                                 cabecalhos={"apikey": dl.obter_variavel("SUPABASE_DMC_KEY")},
                                                 timeout=30)
        except RuntimeError as e:  # 5xx
            resultado.append(("erro", f"funcao {nome} com erro: {str(e)[:80]}", canal))
            continue
        if status == 404:
            resultado.append(("erro", f"funcao {nome} nao existe mais", canal))
        elif status in (401, 403) or (status == 200 and payload.get("ok") is False):
            resultado.append(("ok", f"funcao {nome} recusa sem login", canal))
        elif status == 200:
            resultado.append(("erro", f"funcao {nome} ACEITOU chamada sem login", canal))
        else:
            resultado.append(("aviso", f"funcao {nome} respondeu HTTP {status} sem login", canal))
    return resultado


def checar_banco() -> list[Checagem]:
    """Leitura so: RLS, tamanho, assinaturas e ultimo lancamento de cada app."""
    resultado: list[Checagem] = []
    hoje_utc = datetime.now(timezone.utc)
    with psycopg.connect(dl.obter_variavel("SUPABASE_DMC_DB_URL"), prepare_threshold=None,
                         connect_timeout=30, sslmode="require", application_name=f"robo_{IDCARGA:03d}") as conn:
        conn.read_only = True
        mb = conn.execute("select pg_database_size(current_database()) / 1e6").fetchone()[0]
        resultado.append(("aviso" if mb > BANCO_AVISO_MB else "ok", f"banco {mb:.0f} MB de 500", CANAL_GERAL))

        for app in APPS:
            nome, schema, canal = app["nome"], app["schema"], app["canal"]
            sem_rls, total = conn.execute(
                "select count(*) filter (where not relrowsecurity), count(*) from pg_class "
                "where relnamespace = to_regnamespace(%s) and relkind = 'r'", (schema,)).fetchone()
            if total == 0:
                resultado.append(("erro", f"{nome}: schema {schema} sem tabelas", canal))
                continue
            if sem_rls:
                resultado.append(("erro", f"{nome}: {sem_rls} tabela(s) sem RLS (dado de um cliente aberto para outro)", canal))
            else:
                resultado.append(("ok", f"{schema}: RLS em {total}/{total}", canal))

            if app["tabela_assinatura"]:
                negocios, bloqueados, cortesia, vencidos, vencendo = conn.execute(
                    SQL_ASSINATURAS.format(schema=schema, tabela=app["tabela_assinatura"]), (VENCENDO_DIAS,)).fetchone()
                resultado.append(("ok", f"{schema}: {negocios} negócio(s), {cortesia} cortesia, {bloqueados} bloqueado(s)", canal))
                if vencidos:
                    resultado.append(("aviso", f"{nome}: {vencidos} negócio(s) com assinatura vencida (só leitura)", canal))
                if vencendo:
                    resultado.append(("aviso", f"{nome}: {vencendo} negócio(s) vencendo em até {VENCENDO_DIAS} dias", canal))

            ultimo = conn.execute(app["sql_ultimo"]).fetchone()[0]
            dias = (hoje_utc - ultimo).days if ultimo else None
            resultado.append(("ok", f"{schema}: último lançamento há {dias} dia(s)" if dias is not None
                              else f"{schema}: nenhum lançamento", canal))
        conn.rollback()
    return resultado


# ─── carga ───────────────────────────────────────────────────────────────────


def avisar_no_discord(avisos: list[tuple[str, str]]) -> None:
    """Avisa so quando a lista de avisos muda (nada de repetir todo dia), cada
    canal so com os avisos do seu app. A memoria e a mensagem da execucao
    anterior deste robo, que ja comeca com os avisos ("⚠️ ... |") quando havia."""
    texto_avisos = " · ".join(t for t, _ in avisos)
    try:
        anterior = dl.supabase_ler(f"historico_cargas?select=mensagem&id_carga=eq.{IDCARGA}"
                                   f"&status=eq.SUCCESS&order=dta_ini.desc&limit=1")
    except Exception as e:  # noqa: BLE001 - aviso e extra, nao derruba o robo
        dl.log(f"[DISCORD] nao consegui ler a execucao anterior: {e}")
        anterior = []
    msg_anterior = (anterior[0].get("mensagem") or "") if anterior else ""
    tinha_aviso = msg_anterior.startswith("⚠️")
    if avisos and not msg_anterior.startswith("⚠️ " + texto_avisos):
        for canal in dict.fromkeys(c for _, c in avisos):
            do_canal = [t for t, c in avisos if c == canal]
            dl.notificar_discord(canal, ("⚠️ DMC: " + "; ".join(do_canal))[:200],
                                 "\n".join(f"• {a}" for a in do_canal), nivel="atencao")
    elif not avisos and tinha_aviso:
        canais = [CANAL_GERAL] + [a["canal"] for a in APPS if a["nome"] in msg_anterior and a["canal"] != CANAL_GERAL]
        for canal in dict.fromkeys(canais):
            dl.notificar_discord(canal, "✅ DMC: avisos resolvidos", None, nivel="ok", silencioso=True)


def processar() -> tuple[int, str]:
    """A carga. Devolve (qtd_itens, resumo) para o registro no Supabase."""
    global ITENS_FEITOS
    checagens: list[Checagem] = []
    for app in APPS:
        checagens += checar_site(app["nome"], app["site"], app["canal"])
        checagens += checar_api(app["nome"], app["schema"], app["tabela_api"], app["canal"])
        checagens += checar_funcoes(app["funcoes"], app["canal"])
    checagens += checar_auth()
    checagens += checar_banco()

    for nivel, texto, _ in checagens:
        dl.log(f"[{nivel.upper():5}] {texto}")
    ITENS_FEITOS = sum(1 for n, _, _ in checagens if n == "ok")
    erros = [t for n, t, _ in checagens if n == "erro"]
    avisos = [(t, c) for n, t, c in checagens if n == "aviso"]
    for n, t, c in checagens:
        if n == "erro" and c != "alertas":
            ERROS_POR_CANAL.setdefault(c, []).append(t)

    if not (DEBUG or DRY_RUN):
        avisar_no_discord(avisos)
    if erros:
        raise RuntimeError("DMC com problema: " + " · ".join(erros + [t for t, _ in avisos]))

    ok = [t for n, t, _ in checagens if n == "ok"]
    resumo = "DMC ok ✅ · " + " · ".join(ok)
    if avisos:
        resumo = "⚠️ " + " · ".join(t for t, _ in avisos) + " | " + resumo
    return ITENS_FEITOS, resumo[:500]


def main() -> None:
    dl.configurar_logger(IDCARGA, NOME_ROBO, BASE)
    modo = dl.modo_execucao()
    dta_ini = datetime.now(timezone.utc)

    dl.logar_contexto(
        "DRY-RUN" if (DEBUG or DRY_RUN) else modo,
        extras={"Apps": ", ".join(a["nome"] for a in APPS), "DEBUG / DRY_RUN": f"{DEBUG} / {DRY_RUN}"},
    )
    if STATUS:
        env = dl.ler_env()
        for c in ("SUPABASE_DMC_URL", "SUPABASE_DMC_KEY", "SUPABASE_DMC_DB_URL", "SUPABASE_URL", "SUPABASE_KEY"):
            print(f"  {c:<22} {'configurado' if env.get(c) else 'AUSENTE'}")
        return

    registrar = not (DEBUG or DRY_RUN)
    try:
        validar_configuracao()
        if registrar:
            dl.registrar_carga_supabase(IDCARGA, dl.STATUS_INICIO, dta_ini, fechar=False)

        qtd, resumo = processar()

        if registrar:
            dl.registrar_carga_supabase(IDCARGA, dl.STATUS_SUCESSO, dta_ini, fechar=True,
                                        mensagem=resumo, qtd_itens=qtd)
        dl.log(f"[ROBO{IDCARGA:03d}] ✅ RESULTADO FINAL: SUCESSO - {resumo}")
        dl.log("=" * 70)

    except Exception as e:
        dl.log(f"[ROBO{IDCARGA:03d}] ❌ erro final: {e}")
        dl.logar_traceback("erro final")
        if registrar:
            dl.registrar_carga_supabase(IDCARGA, dl.STATUS_ERRO, dta_ini, fechar=True,
                                        mensagem=str(e)[:500], qtd_itens=ITENS_FEITOS)
            # #alertas recebe tudo; o canal de cada cliente, so os erros do app dele
            dl.alertar_erro_robo(IDCARGA, NOME_ROBO, str(e))
            # erro fora das checagens (ex.: banco fora do ar) vale para todos: canal geral
            for canal, erros_canal in (ERROS_POR_CANAL or {CANAL_GERAL: [str(e)[:300]]}).items():
                dl.notificar_discord(canal, f"❌ Robô {IDCARGA:03d} · {NOME_ROBO} deu erro",
                                     "\n".join(f"• {t}" for t in erros_canal), nivel="erro")
        dl.log(f"[ROBO{IDCARGA:03d}] ❌ RESULTADO FINAL: ERRO")
        dl.log("=" * 70)
        arquivo = dl.salvar_log_erro()
        if arquivo:
            print(f"Log do erro: {arquivo}", file=sys.stderr)
        raise


if __name__ == "__main__":
    main()
