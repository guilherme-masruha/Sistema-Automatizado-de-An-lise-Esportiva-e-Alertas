# Sistema Automatizado de Análise Esportiva e Alertas

Pipeline em Python que coleta dados de futebol, estima probabilidades com um modelo de Poisson, compara o resultado com as probabilidades implícitas nas cotações de mercado e envia um relatório pelo Telegram.

## Funcionalidades Principais

* **Integração Multi-API:** Coleta de cotações de mercado (The Odds API) e de classificação e médias de gols (football-data.org) para as principais ligas.
* **Modelo Estatístico (Poisson):** Estimativa das probabilidades de vitória, empate, derrota e over/under 2.5 gols a partir das médias de gols de cada time.
* **Comparação com o Mercado:** Conversão das cotações em probabilidades implícitas, sem a margem embutida, e sinalização das divergências em relação ao modelo.
* **Normalização de Nomes:** Dicionários próprios e comparação aproximada para reconhecer o mesmo time em fontes diferentes.
* **Ranking de Divergências:** Seleção dos até 5 jogos com maior diferença entre modelo e mercado, calculada em Python.
* **Comentários com IA (Gemini):** Texto de apoio que contextualiza cada divergência, sem alterar os números.
* **Envio Automático (Telegram):** Entrega do relatório por meio da API do Telegram.

## Tecnologias e Ferramentas

* **Linguagem:** Python
* **Dados:** The Odds API, football-data.org
* **IA:** Google Gemini (`google-genai`)
* **Mensageria:** Telegram Bot API
* **Automação:** GitHub Actions

## Como Funciona

1. O GitHub Actions executa o pipeline uma vez por dia.
2. O sistema coleta as cotações e as tabelas de classificação das ligas configuradas.
3. O modelo de Poisson calcula as probabilidades, compara com as do mercado e ordena as maiores divergências.
4. O Gemini comenta cada item do ranking com base nesses dados.
5. O relatório é formatado e enviado para o chat configurado no Telegram.

## Limitações

O modelo usa Poisson independente, sem ajuste para mando de campo, desfalques ou força da liga. As probabilidades são aproximações e não garantem resultados.

---
*Projeto desenvolvido para fins de estudo e aplicação prática em automação, consumo de APIs e análise de dados. Não constitui recomendação de aposta.*
