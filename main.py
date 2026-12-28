import os
import re
import json
import math
import time
import requests
import unicodedata
from difflib import SequenceMatcher
from datetime import datetime, timezone
from google import genai
from google.genai import types

# ==========================================
# 1. CONFIGURAÇÕES E CHAVES DE API
# ==========================================
ODDS_API_KEY = os.getenv("ODDS_API_KEY", "").strip()
FOOTBALL_DATA_API_KEY = os.getenv("FOOTBALL_DATA_API_KEY", "").strip()

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

GEMINI_KEYS = [
    os.getenv("GEMINI_API_KEY", "").strip(),
    os.getenv("GEMINI_API_KEY_1", "").strip(),
    os.getenv("GEMINI_API_KEY_2", "").strip(),
    os.getenv("GEMINI_API_KEY_3", "").strip(),
    os.getenv("GEMINI_API_KEY_4", "").strip(),
    os.getenv("GEMINI_API_KEY_5", "").strip()
]
GEMINI_KEYS = [k for k in GEMINI_KEYS if k]

# Modelo pra geração de texto normal (Etapa 1, formatação de fallback).
MODEL_PADRAO = "gemini-3.6-flash"
# Modelo para chamadas com Google Search (Etapa 2). O gemini-2.5-flash responde
# 404 para chaves novas, e os modelos Flash 3.x não têm busca no plano gratuito.
# Por isso o workflow define GROUNDING_ATIVO=false.
MODEL_GROUNDING = os.getenv("MODEL_GROUNDING", "gemini-2.5-flash").strip()

LIGAS = [
    "soccer_epl", "soccer_uefa_champs_league", "soccer_brazil_campeonato",
    "soccer_spain_la_liga", "soccer_italy_serie_a", "soccer_germany_bundesliga",
    "soccer_france_ligue_one", "soccer_efl_champ", "soccer_usa_mls"
]

MAPA_COMPETICOES_FOOTBALL_DATA = {
    "soccer_brazil_campeonato": "BSA", "soccer_spain_la_liga": "PD",
    "soccer_italy_serie_a": "SA", "soccer_epl": "PL",
    "soccer_uefa_champs_league": "CL", "soccer_germany_bundesliga": "BL1",
    "soccer_france_ligue_one": "FL1", "soccer_efl_champ": "ELC"
}

# Histórico das seleções enviadas, usado para comparar o modelo com os resultados.
# IMPORTANTE: no GitHub Actions o runner é efêmero. Sem persistir este arquivo
# (commit no repositório ou storage externo), o histórico não acumula.
HISTORICO_PATH = "historico_analises.json"

# Tempo máximo de espera por resposta do Gemini, em milissegundos.
GEMINI_TIMEOUT_MS = 120_000

def descrever_erro(e):
    """Descreve um erro só pelo tipo e código HTTP. Os logs do Actions são
    públicos: a mensagem bruta pode trazer a URL com a chave da API ou o token."""
    codigo = getattr(e, "code", None) or getattr(getattr(e, "response", None), "status_code", None)
    return f"{type(e).__name__} (HTTP {codigo})" if codigo else type(e).__name__

def criar_cliente_gemini(key):
    return genai.Client(api_key=key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))

# Diferença mínima entre modelo e mercado para contar como divergência (0.03 = 3 pontos).
DIVERGENCIA_MINIMA = 0.03
# Quantidade máxima de jogos no ranking enviado.
TAMANHO_RANKING = 5

# ==========================================
# 2. NORMALIZAÇÃO DE NOMES
# ==========================================
SUFIXOS_SOCIETARIOS = [
    ' fc', ' cf', ' cfb', ' ca', ' cd', ' afc', ' se', ' ac', ' sv',
    ' bvb', ' sc', ' fk', ' as', ' ud', ' rc', ' ec', ' fsv', ' vfb',
    ' tsg', ' ssc', ' us', ' cfc', ' sd'
]

APELIDOS_MANUAIS = {
    "spurs": "tottenham hotspur", "tottenham": "tottenham hotspur",
    "man utd": "manchester united", "man united": "manchester united",
    "manchester utd": "manchester united", "man city": "manchester city",
    "wolves": "wolverhampton wanderers", "wolverhampton": "wolverhampton wanderers",
    "nottm forest": "nottingham forest", "nott ham forest": "nottingham forest",
    "leicester": "leicester city", "newcastle": "newcastle united",
    "west ham": "west ham united", "brighton": "brighton hove albion",
    "bayern munich": "bayern munchen", "bayern": "bayern munchen",
    "dortmund": "borussia dortmund", "inter": "internazionale",
    "inter milan": "internazionale", "ac milan": "milan",
    "atletico madrid": "atletico de madrid", "atleti": "atletico de madrid",
    "psg": "paris saint germain", "paris sg": "paris saint germain",
    "athletic bilbao": "athletic club", "celta vigo": "rc celta de vigo",
    "rc lens": "racing club de lens",
    "atletico mineiro": "atletico mineiro", "clube atletico mineiro": "atletico mineiro",
    "atletico mg": "atletico mineiro", "atletico paranaense": "ca paranaense",
    "athletico pr": "ca paranaense", "bragantinosp": "red bull bragantino",
    "bragantino": "red bull bragantino", "rb bragantino": "red bull bragantino",
    "vasco": "cr vasco da gama", "vasco da gama": "cr vasco da gama"
}

def normalizar_nome(nome):
    if not nome: return ""
    nome = nome.lower().strip()
    nome = ''.join(c for c in unicodedata.normalize('NFD', nome) if unicodedata.category(c) != 'Mn')
    for sufixo in SUFIXOS_SOCIETARIOS:
        if nome.endswith(sufixo):
            nome = nome[:-len(sufixo)]
            break
    nome = re.sub(r'[^\w\s]', '', nome).strip()
    nome = re.sub(r'\s+', ' ', nome)
    return nome

def chave_canonica(nome):
    n = normalizar_nome(nome)
    return APELIDOS_MANUAIS.get(n, n)

def times_equivalentes(nome_a, nome_b, limiar=0.82):
    ca, cb = chave_canonica(nome_a), chave_canonica(nome_b)
    if not ca or not cb: return False
    if ca == cb: return True
    if ca in cb or cb in ca: return True
    return SequenceMatcher(None, ca, cb).ratio() >= limiar

def buscar_em_dicionario(dicionario, nome_time):
    if not dicionario: return None
    chave_busca = chave_canonica(nome_time)
    for chave_dict, valor in dicionario.items():
        if times_equivalentes(chave_busca, chave_dict):
            return valor
    return None

# ==========================================
# 3. FONTE DE DADOS: TABELA (football-data.org)
# ==========================================
def buscar_tabela_competicao(codigo_competicao):
    """Retorna dict: chave_canonica(time) -> {texto, media_pro, media_contra}"""
    if not FOOTBALL_DATA_API_KEY or not codigo_competicao: return {}
    url = f"https://api.football-data.org/v4/competitions/{codigo_competicao}/standings"
    headers = {"X-Auth-Token": FOOTBALL_DATA_API_KEY}
    try:
        resposta = requests.get(url, headers=headers, timeout=10)
        resposta.raise_for_status()
        tabela = {}
        for grupo in resposta.json().get("standings", []):
            if grupo.get("type") != "TOTAL": continue
            for time_dados in grupo.get("table", []):
                nome = time_dados["team"]["name"]
                forma = time_dados.get("form") or "N/A"
                jogos = time_dados['playedGames']
                media_pro = round(time_dados['goalsFor'] / jogos, 2) if jogos > 0 else 0
                media_contra = round(time_dados['goalsAgainst'] / jogos, 2) if jogos > 0 else 0
                resumo = (
                    f"{time_dados['position']}º lugar | {time_dados['points']}pts "
                    f"({time_dados['won']}V-{time_dados['draw']}E-{time_dados['lost']}D) | "
                    f"Saldo: {time_dados['goalDifference']} | Média Gols Pró: {media_pro} | "
                    f"Média Gols Contra: {media_contra} | Forma: {forma}"
                )
                tabela[chave_canonica(nome)] = {
                    "texto": resumo,
                    "media_pro": media_pro,
                    "media_contra": media_contra
                }
        return tabela
    except Exception:
        return {}

# ==========================================
# 4. MODELO ESTATÍSTICO (Poisson)
# ==========================================
def _poisson_pmf(k, lam):
    if lam <= 0:
        return 1.0 if k == 0 else 0.0
    return math.exp(-lam) * (lam ** k) / math.factorial(k)

def calcular_probabilidades_poisson(exp_casa, exp_fora, max_gols=6):
    """Modelo simples de Poisson independente (sem ajuste de liga/mando de campo
    além da própria média de gols pró/contra). É uma aproximação, não uma
    predição precisa — serve pra dar um número de referência ao invés de
    decisão puramente narrativa."""
    p_casa = p_empate = p_fora = p_over25 = 0.0
    for i in range(max_gols + 1):
        for j in range(max_gols + 1):
            p = _poisson_pmf(i, exp_casa) * _poisson_pmf(j, exp_fora)
            if i > j: p_casa += p
            elif i == j: p_empate += p
            else: p_fora += p
            if i + j >= 3: p_over25 += p
    return {
        "casa": p_casa, "empate": p_empate, "fora": p_fora,
        "over25": p_over25, "under25": 1 - p_over25
    }

def probabilidades_implicitas_sem_margem(cotacoes_dict):
    """Remove a margem embutida nas cotações (overround) normalizando as probabilidades
    implícitas (1/cotação) pra somarem 100%. Sem isso, a comparação com o modelo
    fica injustamente pessimista pro lado do modelo."""
    implicitas = {k: (1 / v) for k, v in cotacoes_dict.items() if v}
    soma = sum(implicitas.values())
    if soma == 0: return {}
    return {k: v / soma for k, v in implicitas.items()}

def calcular_modelo(resumo_casa, resumo_fora):
    """Probabilidades do modelo, ou None se faltarem médias de gols de um dos times."""
    if not (isinstance(resumo_casa, dict) and isinstance(resumo_fora, dict)):
        return None
    exp_casa = (resumo_casa["media_pro"] + resumo_fora["media_contra"]) / 2
    exp_fora = (resumo_fora["media_pro"] + resumo_casa["media_contra"]) / 2
    return calcular_probabilidades_poisson(exp_casa, exp_fora)

def calcular_divergencias(home_team, away_team, probs, cotacoes_h2h, cotacoes_totals_25):
    """Lista os mercados em que o modelo estima probabilidade maior que a implícita nas cotações."""
    comparacoes = [
        ("H2H", None, cotacoes_h2h,
         [(home_team, probs["casa"]), ("Draw", probs["empate"]), (away_team, probs["fora"])]),
        ("TOTALS", 2.5, cotacoes_totals_25,
         [("Over", probs["over25"]), ("Under", probs["under25"])]),
    ]
    divergencias = []
    for mercado, ponto, cotacoes, estimativas in comparacoes:
        implicitas = probabilidades_implicitas_sem_margem(cotacoes)
        for selecao, prob_modelo in estimativas:
            prob_mercado = implicitas.get(selecao)
            if prob_mercado is None or prob_modelo - prob_mercado < DIVERGENCIA_MINIMA:
                continue
            item = {
                "home": home_team, "away": away_team, "mercado": mercado, "selecao": selecao,
                "cotacao": cotacoes[selecao],
                "prob_modelo": round(prob_modelo, 4), "prob_mercado": round(prob_mercado, 4)
            }
            if ponto is not None:
                item["ponto"] = ponto
            divergencias.append(item)
    return divergencias

def diferenca(item):
    return item["prob_modelo"] - item["prob_mercado"]

def montar_ranking(jogos):
    """Maior divergência de cada jogo, da maior para a menor, limitada a TAMANHO_RANKING."""
    com_divergencia = [j for j in jogos if j["divergencias"]]
    ranking = [
        {"analise": max(j["divergencias"], key=diferenca), "dados": j["dados"]}
        for j in com_divergencia
    ]
    ranking.sort(key=lambda r: diferenca(r["analise"]), reverse=True)
    return ranking[:TAMANHO_RANKING]

def descrever_selecao(item):
    if item["mercado"] == "TOTALS":
        lado = "Mais" if item["selecao"] == "Over" else "Menos"
        return f"{lado} de {item['ponto']} gols"
    if item["selecao"] == "Draw":
        return "Empate"
    return f"Vitória: {item['selecao']}"

def formatar_ranking(ranking, total_jogos, jogos_com_modelo):
    linhas = [
        "📊 Divergências entre modelo e mercado",
        f"{total_jogos} jogo(s) coletado(s), {jogos_com_modelo} com dados suficientes para o modelo.",
    ]
    if not ranking:
        motivo = ("Nenhuma divergência relevante encontrada hoje." if jogos_com_modelo else
                  "Não foi possível calcular o modelo: faltam dados da tabela.")
        linhas += ["", motivo]
        return "\n".join(linhas)
    for i, r in enumerate(ranking, start=1):
        a = r["analise"]
        modelo, mercado = round(a["prob_modelo"] * 100), round(a["prob_mercado"] * 100)
        linhas += [
            "",
            f"{i}. {a['home']} x {a['away']}",
            f"{descrever_selecao(a)}",
            f"Modelo {modelo}% | Mercado {mercado}% | "
            f"Diferença +{modelo - mercado} p.p. | Cotação {a['cotacao']}",
        ]
    linhas += ["", "Diferenças grandes também podem indicar limitação do modelo, que não considera "
                   "desfalques nem mando de campo."]
    return "\n".join(linhas)

# ==========================================
# 5. ETAPA 1: COLETAR COTAÇÕES E MONTAR A BASE DE DADOS
# ==========================================
def buscar_jogos_do_dia():
    """Retorna uma lista de dicts: {dados, tem_modelo, divergencias}."""
    jogos_disponiveis = []
    agora_utc = datetime.now(timezone.utc)
    tabelas_cache = {}
    ligas_com_falha = 0

    for liga in LIGAS:
        codigo_fd = MAPA_COMPETICOES_FOOTBALL_DATA.get(liga)
        if codigo_fd and codigo_fd not in tabelas_cache:
            tabelas_cache[codigo_fd] = buscar_tabela_competicao(codigo_fd)
        tabela_liga = tabelas_cache.get(codigo_fd, {})

        url = f"https://api.the-odds-api.com/v4/sports/{liga}/odds/"
        params = {"apiKey": ODDS_API_KEY, "regions": "eu", "markets": "h2h,totals"}
        try:
            resposta = requests.get(url, params=params, timeout=10)
            resposta.raise_for_status()
            for jogo in resposta.json():
                inicio_jogo = datetime.strptime(jogo['commence_time'], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                data_jogo = inicio_jogo.date()
                # Jogos já iniciados ficam de fora: a cotação ao vivo reflete o placar, e o modelo não.
                if inicio_jogo > agora_utc and (data_jogo - agora_utc.date()).days <= 1:
                    bookmakers = jogo.get('bookmakers', [])
                    if bookmakers:
                        bm = bookmakers[0]

                        cotacoes_h2h = {}
                        cotacoes_totals_25 = {}
                        cotacoes_str_list = []
                        for market in bm['markets']:
                            m_key = market['key'].upper()
                            outcomes_list = []
                            for o in market['outcomes'][:6]:
                                point = f" {o.get('point')}" if o.get('point') is not None else ""
                                outcomes_list.append(f"{o.get('name')}{point}: {o.get('price')}")
                                if market['key'] == 'h2h' and o.get('price'):
                                    cotacoes_h2h[o.get('name')] = o.get('price')
                                if market['key'] == 'totals' and o.get('point') == 2.5 and o.get('price'):
                                    cotacoes_totals_25[o.get('name')] = o.get('price')
                            cotacoes_str_list.append(f"[{m_key}] {' / '.join(outcomes_list)}")

                        resumo_casa = buscar_em_dicionario(tabela_liga, jogo['home_team'])
                        resumo_fora = buscar_em_dicionario(tabela_liga, jogo['away_team'])
                        texto_casa = resumo_casa["texto"] if isinstance(resumo_casa, dict) else "Sem dados de tabela"
                        texto_fora = resumo_fora["texto"] if isinstance(resumo_fora, dict) else "Sem dados de tabela"
                        probs = calcular_modelo(resumo_casa, resumo_fora)
                        divergencias = calcular_divergencias(
                            jogo['home_team'], jogo['away_team'], probs, cotacoes_h2h, cotacoes_totals_25
                        ) if probs else []

                        info_jogo = (
                            f"LIGA: {liga} | DATA: {data_jogo} \n"
                            f"CASA: {jogo['home_team']} (Tabela: {texto_casa}) \n"
                            f"FORA: {jogo['away_team']} (Tabela: {texto_fora}) \n"
                            f"COTAÇÕES: {' | '.join(cotacoes_str_list)}"
                        )
                        jogos_disponiveis.append({
                            "dados": info_jogo, "tem_modelo": probs is not None, "divergencias": divergencias
                        })
        except Exception as e:
            print(f"[Cotações] Falha ao consultar {liga}: {descrever_erro(e)}")
            ligas_com_falha += 1
            continue

    # Se nenhuma liga respondeu, é falha de coleta e não um dia sem jogos.
    if ligas_com_falha == len(LIGAS) and not jogos_disponiveis:
        print("Erro Crítico: nenhuma liga respondeu na coleta de cotações.")
        exit(1)

    return jogos_disponiveis

# ==========================================
# 6. ETAPA 1: COMENTÁRIOS DA IA SOBRE O RANKING
# ==========================================
def comentar_ranking(ranking):
    """Pede ao Gemini um comentário por jogo. Retorna None se todas as chaves falharem.
    Os números do relatório vêm do Python; a IA só escreve o texto de apoio."""
    itens = "\n\n".join(
        f"{i}. {r['analise']['home']} x {r['analise']['away']}\n"
        f"DIVERGÊNCIA: {descrever_selecao(r['analise'])} "
        f"(modelo {r['analise']['prob_modelo']*100:.0f}%, mercado {r['analise']['prob_mercado']*100:.0f}%)\n"
        f"{r['dados']}"
        for i, r in enumerate(ranking, start=1)
    )
    prompt_master = f"""
    Você é analista de dados especializado em modelagem de probabilidades no futebol.
    OBJETIVO: comentar cada divergência da lista abaixo, já calculada e ordenada por um modelo de
    Poisson baseado em médias de gols. O leitor verá a lista com os números antes do seu texto.

    CRITÉRIOS:
    1. Para cada jogo, explique em 2 ou 3 frases o que nos dados (posição, saldo, médias de gols,
       forma) ajuda a entender a divergência e o que pode enfraquecê-la.
    2. Use só os dados fornecidos. Não invente estatísticas, desfalques nem notícias.
       O modelo NÃO considera mando de campo nem desfalques: cite o mando só como algo que pode
       enfraquecer a divergência, nunca como motivo da estimativa do modelo.
    3. Mantenha a ordem e a numeração. Não troque as seleções nem altere os números.
    4. Tom descritivo e neutro: não recomende apostas e não prometa resultados.
    5. Para se referir aos preços de mercado, use sempre o termo "cotação".

    FORMATO: texto puro, sem Markdown. Uma linha com o número e os times, e o comentário abaixo.
    Responda só com os comentários, sem introdução nem conclusão.

    LISTA:
    {itens}
    """
    for i, key in enumerate(GEMINI_KEYS, start=1):
        try:
            print(f"[Etapa 1] Conectando Gemini (chave {i}/{len(GEMINI_KEYS)})...")
            client = criar_cliente_gemini(key)
            response = client.models.generate_content(
                model=MODEL_PADRAO,
                contents=prompt_master,
                config=types.GenerateContentConfig(temperature=0.2)
            )
            if response.text:
                return response.text
            print(f"[Etapa 1] Resposta vazia na chave {i}.")
        except Exception as e:
            print(f"[Etapa 1] Erro na chave {i}: {descrever_erro(e)}")
            continue
    return None

# ==========================================
# 7. ETAPA 2: CHECAGEM DE CONTEXTO VIA GOOGLE SEARCH
#    (focada só no que os dados estruturados NÃO cobrem:
#    desfalques de última hora e confrontos diretos recentes)
# ==========================================
# Com GROUNDING_ATIVO=false, a Etapa 2 é pulada e os comentários seguem como estão,
# sem gastar uma tentativa por chave quando a busca não está disponível.
GROUNDING_ATIVO = os.getenv("GROUNDING_ATIVO", "true").strip().lower() == "true"

def refinar_com_google_search(comentarios, ranking):
    """Complementa os comentários com a busca. Se ela falhar, devolve os originais."""
    if not GROUNDING_ATIVO:
        print("[Etapa 2] GROUNDING_ATIVO=false — busca não executada.")
        return comentarios

    lista_jogos_str = ", ".join(f"{r['analise']['home']} vs {r['analise']['away']}" for r in ranking)

    prompt_refinamento = f"""
    Você escreveu os comentários abaixo sobre divergências entre um modelo de Poisson e o mercado:
    {comentarios}

    Use a ferramenta de Busca do Google (Google Search) para checar, para cada confronto abaixo,
    apenas o que os dados estruturados do pipeline NÃO cobrem:
    {lista_jogos_str}

    PESQUISE ESPECIFICAMENTE:
    1. Desfalques/lesões/suspensões de última hora que possam mudar o time titular esperado.
    2. Histórico recente de CONFRONTOS DIRETOS entre as duas equipes (placar e dinâmica dos últimos encontros).

    🚨 REGRA ANTI-ALUCINAÇÃO:
    Trabalhe APENAS com os dados reais retornados pela busca. Se faltar algum dado exato, escreva
    "Dado não localizado na busca". NUNCA invente estatísticas.

    TAREFA DE REFINAMENTO:
    - Mantenha a ordem, a numeração, as seleções e os números.
    - Se um desfalque relevante enfraquece a divergência (ex: artilheiro suspenso), diga isso
      no comentário do jogo.

    FORMATO: texto puro, sem Markdown. Ao final do comentário de CADA JOGO, adicione esta linha:
    Checagem: Desfalques: [X] | Confrontos diretos recentes: [Breve resumo]

    Para se referir aos preços de mercado, use sempre o termo "cotação".
    Responda só com os comentários, sem introdução nem conclusão.
    """

    for i, key in enumerate(GEMINI_KEYS, start=1):
        try:
            print(f"[Etapa 2] Consultando Google Search (chave {i}/{len(GEMINI_KEYS)}, modelo {MODEL_GROUNDING})...")
            client = criar_cliente_gemini(key)
            response = client.models.generate_content(
                model=MODEL_GROUNDING,
                contents=prompt_refinamento,
                config=types.GenerateContentConfig(
                    temperature=0.3,
                    tools=[{"google_search": {}}]
                )
            )
            if response.text:
                return response.text
            print(f"[Etapa 2] Resposta vazia na chave {i}.")
        except Exception as e:
            msg = str(e)
            if "RESOURCE_EXHAUSTED" in msg or "429" in msg:
                print(f"[Etapa 2] Cota de grounding esgotada na chave {i}.")
            else:
                print(f"[Etapa 2] Erro na chave {i}: {descrever_erro(e)}")
            continue

    print("[Etapa 2] Todas as chaves falharam. Mantendo os comentários sem a busca.")
    return comentarios

# ==========================================
# 8. HISTÓRICO E VERIFICAÇÃO DE RESULTADOS
# ==========================================
def carregar_historico():
    if os.path.exists(HISTORICO_PATH):
        try:
            with open(HISTORICO_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def salvar_historico(historico):
    try:
        with open(HISTORICO_PATH, "w", encoding="utf-8") as f:
            json.dump(historico, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[Histórico] Falha ao salvar: {e}")

def registrar_analise(escolhidos):
    if not escolhidos:
        return
    historico = carregar_historico()
    historico.append({
        "data_envio": datetime.now(timezone.utc).isoformat(),
        "jogos": escolhidos,
        "status": "pendente"
    })
    salvar_historico(historico)

def _avaliar_selecao(jogo_registrado, placar_casa, placar_fora):
    mercado = (jogo_registrado.get("mercado") or "").upper()
    selecao = (jogo_registrado.get("selecao") or "").strip()

    if mercado == "H2H":
        if placar_casa > placar_fora:
            vencedor = jogo_registrado["home"]
        elif placar_fora > placar_casa:
            vencedor = jogo_registrado["away"]
        else:
            vencedor = "Draw"
        if selecao.lower() == "draw":
            return "confirmada" if vencedor == "Draw" else "nao_confirmada"
        return "confirmada" if times_equivalentes(vencedor, selecao) else "nao_confirmada"

    if mercado == "TOTALS":
        total = placar_casa + placar_fora
        ponto = jogo_registrado.get("ponto", 2.5)
        if "over" in selecao.lower():
            return "confirmada" if total > ponto else "nao_confirmada"
        if "under" in selecao.lower():
            return "confirmada" if total < ponto else "nao_confirmada"

    return "manual"  # outros mercados não são classificados automaticamente

def verificar_resultados_pendentes():
    """Confere, via endpoint de scores da própria Odds API, o resultado real
    das análises pendentes e classifica cada seleção. Retorna um resumo em texto
    (ou None se não houver nada novo pra reportar)."""
    historico = carregar_historico()
    pendentes = [h for h in historico if h["status"] == "pendente"]
    if not pendentes:
        return None

    placares_por_liga = {}
    for liga in LIGAS:
        url = f"https://api.the-odds-api.com/v4/sports/{liga}/scores/"
        params = {"apiKey": ODDS_API_KEY, "daysFrom": 3}
        try:
            resp = requests.get(url, params=params, timeout=10)
            resp.raise_for_status()
            placares_por_liga[liga] = resp.json()
        except Exception:
            placares_por_liga[liga] = []

    recem_verificados = []
    for entrada in pendentes:
        todos_resolvidos = True
        for jogo in entrada["jogos"]:
            if jogo.get("resultado") in ("confirmada", "nao_confirmada", "manual"):
                continue
            encontrado = False
            for resultados_liga in placares_por_liga.values():
                for r in resultados_liga:
                    if not r.get("completed"):
                        continue
                    if not (times_equivalentes(r.get("home_team", ""), jogo["home"]) and
                            times_equivalentes(r.get("away_team", ""), jogo["away"])):
                        continue
                    scores = {s["name"]: int(s["score"]) for s in r.get("scores", []) if s.get("score") is not None}
                    placar_casa = next((v for k, v in scores.items() if times_equivalentes(k, jogo["home"])), None)
                    placar_fora = next((v for k, v in scores.items() if times_equivalentes(k, jogo["away"])), None)
                    if placar_casa is None or placar_fora is None:
                        continue
                    jogo["placar"] = f"{placar_casa}x{placar_fora}"
                    jogo["resultado"] = _avaliar_selecao(jogo, placar_casa, placar_fora)
                    encontrado = True
                    break
                if encontrado:
                    break
            if not encontrado:
                todos_resolvidos = False
        if todos_resolvidos:
            entrada["status"] = "verificado"
            recem_verificados.append(entrada)

    salvar_historico(historico)

    if not recem_verificados:
        return None

    verificadas = [j for e in historico if e["status"] == "verificado" for j in e["jogos"] if j.get("resultado") in ("confirmada", "nao_confirmada")]
    if not verificadas:
        return None
    confirmadas = sum(1 for j in verificadas if j["resultado"] == "confirmada")
    total = len(verificadas)
    taxa = (confirmadas / total * 100) if total else 0

    linhas = [f"📈 *Resultados verificados agora:*"]
    for entrada in recem_verificados:
        for j in entrada["jogos"]:
            emoji = "✅" if j.get("resultado") == "confirmada" else ("❌" if j.get("resultado") == "nao_confirmada" else "➖")
            linhas.append(f"{emoji} {j['home']} x {j['away']} ({j.get('mercado','?')}: {j.get('selecao','?')}) — {j.get('placar','?')}")
    linhas.append(f"\n*Taxa de concordância do modelo (seleções verificadas): {confirmadas}/{total} = {taxa:.0f}%*")
    return "\n".join(linhas)

# ==========================================
# 9. TELEGRAM E EXECUÇÃO
# ==========================================
def enviar_telegram(mensagem, markdown=True):
    """Envia a mensagem em blocos. Retorna False se algum bloco não for entregue."""
    entregue = True
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    pedacos = [mensagem[i:i+4000] for i in range(0, len(mensagem), 4000)]
    for pedaco in pedacos:
        payload = {"chat_id": TELEGRAM_CHAT_ID, "text": pedaco}
        if markdown:
            payload["parse_mode"] = "Markdown"
        try:
            requests.post(url, json=payload, timeout=15).raise_for_status()
            time.sleep(1)
        except requests.exceptions.RequestException:
            # Segunda tentativa sem Markdown, que é a causa mais comum de recusa.
            try:
                requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": pedaco}, timeout=15).raise_for_status()
            except requests.exceptions.RequestException as e:
                print(f"[Telegram] Falha no envio: {descrever_erro(e)}")
                entregue = False
    return entregue

if __name__ == "__main__":
    print("Iniciando pipeline de análise de probabilidades...")

    resumo_resultados = verificar_resultados_pendentes()
    if resumo_resultados:
        enviar_telegram(resumo_resultados)

    jogos = buscar_jogos_do_dia()
    if not jogos:
        print("Nenhum jogo disponível para análise.")
        exit()

    ranking = montar_ranking(jogos)
    jogos_com_modelo = sum(1 for j in jogos if j["tem_modelo"])
    print(f"{len(jogos)} jogo(s) coletado(s), {jogos_com_modelo} com modelo, {len(ranking)} no ranking.")
    relatorio = formatar_ranking(ranking, len(jogos), jogos_com_modelo)

    comentarios = None
    if ranking:
        print("Etapa 1: Gerando comentários do ranking...")
        comentarios = comentar_ranking(ranking)
        if comentarios:
            print("Etapa 2: Checando contexto dos jogos...")
            comentarios = refinar_com_google_search(comentarios, ranking)
            relatorio += f"\n\n🔍 Comentários\n\n{comentarios.strip()}"
        else:
            print("Erro Crítico: todas as chaves do Gemini falharam. Enviando só o ranking.")
            relatorio += "\n\n⚠️ Comentários da IA indisponíveis nesta execução."

    # Texto puro: nomes de times e respostas da IA podem conter caracteres de Markdown.
    entregue = enviar_telegram(relatorio, markdown=False)
    registrar_analise([r["analise"] for r in ranking])
    if not entregue or (ranking and not comentarios):
        exit(1)
    print("\nConcluído!")
