import hashlib
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
from sqlalchemy.orm import Session

import coerencia
import metricas
import models
import vector_db

# Procura o .env a partir desta pasta e sobe até a raiz do repositório (apps/backend/.env ou ./.env)
load_dotenv()

logger = logging.getLogger("projeto_moda.rag")

GOOGLE_API_KEY = (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY") or "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()

def _extrair_texto_ia(conteudo) -> str:
    if isinstance(conteudo, str):
        return conteudo
    if isinstance(conteudo, list):
        partes = []
        for item in conteudo:
            if isinstance(item, dict) and "text" in item:
                partes.append(item["text"])
            elif isinstance(item, str):
                partes.append(item)
        return "\n".join(partes)
    return str(conteudo)

def _extrair_json_resposta(texto: str) -> Optional[Any]:
    limpo = texto.strip()
    if limpo.startswith("```"):
        limpo = re.sub(r"^```(?:json)?", "", limpo).strip()
    if limpo.endswith("```"):
        limpo = limpo[:-3].strip()

    try:
        return json.loads(limpo)
    except Exception:
        match_arr = re.search(r"\[.*\]", limpo, re.DOTALL)
        if match_arr:
            try:
                return json.loads(match_arr.group(0))
            except Exception:
                pass
        match_obj = re.search(r"\{.*\}", limpo, re.DOTALL)
        if match_obj:
            try:
                return json.loads(match_obj.group(0))
            except Exception:
                pass
    return None

# Segundos de espera por resposta. Gerar tendências produz um texto bem maior que uma consulta
# e passava dos 30 s com frequência (a API respondia "0 tendências" sem explicar o motivo).
TEMPO_LIMITE_LLM = 30
TEMPO_LIMITE_GERACAO = 90

def _obter_llm(timeout: int = TEMPO_LIMITE_LLM):
    if GOOGLE_API_KEY:
        try:
            from langchain_google_genai import ChatGoogleGenerativeAI
            return ChatGoogleGenerativeAI(
                model="gemini-3.1-flash-lite",
                api_key=GOOGLE_API_KEY,
                max_retries=1,
                timeout=timeout
            )
        except Exception as e:
            logger.warning("Erro ao instanciar Gemini: %s", e)

    if OPENAI_API_KEY:
        try:
            from langchain_openai import ChatOpenAI
            return ChatOpenAI(
                model="gpt-4o-mini",
                temperature=0.2,
                api_key=OPENAI_API_KEY,
                max_retries=1,
                timeout=timeout
            )
        except Exception as e:
            logger.warning("Erro ao instanciar OpenAI: %s", e)

    return None

def _invocar_llm(llm, prompt, operacao):
    """Chama o LLM medindo tempo e resultado (métricas em /metrics) e devolve o texto da resposta."""
    inicio = time.perf_counter()
    try:
        resposta = llm.invoke(prompt)
    except Exception:
        metricas.LLM_CHAMADAS.labels(operacao, "falha").inc()
        raise
    finally:
        metricas.LLM_LATENCIA.labels(operacao).observe(time.perf_counter() - inicio)
    metricas.LLM_CHAMADAS.labels(operacao, "sucesso").inc()
    return _extrair_texto_ia(resposta.content)

def sintetizar_resposta_contextual(
    pergunta: str,
    documentos_recuperados: List[Dict[str, Any]],
    produto_info: Optional[Dict[str, Any]] = None
) -> Dict[str, Any]:
    if not documentos_recuperados:
        return {
            "pergunta": pergunta,
            "diagnostico": "Não foram encontradas evidências suficientes na base de conhecimento sobre o termo pesquisado.",
            "acao_recomendada": "Pesquisar Novo Termo",
            "nivel_risco": "Moderado",
            "justificativa_explicavel": "A base vetorial não retornou padrões para este item. Recomenda-se realizar uma pesquisa de mercado prévia.",
            "fontes_consultadas": []
        }

    top_doc = documentos_recuperados[0]
    meta = top_doc.get("metadados", {})
    termo = meta.get("termo", "Tendência Identificada")
    categoria = meta.get("categoria", "Geral")
    nivel_risco = meta.get("nivel_risco", "Moderado")
    score = meta.get("score_relevancia", 50.0)
    sazonalidade = meta.get("sazonalidade", "Atemporal")

    fontes = list(set([d.get("metadados", {}).get("fonte", "Pesquisa de Mercado") for d in documentos_recuperados]))
    estoque_alerta = ""
    acao = "Manter Monitoramento"

    if produto_info:
        qtd = produto_info.get("quantidade_estoque", 0)
        min_est = produto_info.get("estoque_minimo", 5)
        nome_prod = produto_info.get("nome", "")

        if score >= 80 and nivel_risco.lower() == "baixo":
            if qtd <= min_est:
                acao = "Aumentar Pedido com Urgência"
                estoque_alerta = f" O produto '{nome_prod}' está com estoque crítico ({qtd} unidades, abaixo do mínimo de {min_est}), enquanto o mercado aponta forte alta ({score}/100)."
            else:
                acao = "Reforçar Estoque"
                estoque_alerta = f" O estoque atual de '{nome_prod}' é de {qtd} unidades. Há espaço para ampliação segura do lote."
        # Score baixo só leva a reduzir se a tendência não estiver crescendo: risco Baixo significa
        # buscas em alta, e recomendar liquidação nesse caso contradiria o próprio risco.
        elif nivel_risco.lower() == "alto" or (score < 45 and nivel_risco.lower() != "baixo"):
            if qtd > min_est:
                acao = "Reduzir Estoque / Realizar Ação Promocional"
                estoque_alerta = f" ATENÇÃO: Há {qtd} unidades em estoque de '{nome_prod}', com risco de capital imobilizado devido à desaceleração da procura."
            else:
                acao = "Não Recomprar"
                estoque_alerta = f" Estoque controlado ({qtd} un), evitar novas compras deste modelo."
        else:
            acao = "Testar Lote Moderado"
            estoque_alerta = f" Manter compra fracionada de '{nome_prod}' para observar o comportamento da clientela local."
    else:
        if score >= 85 and nivel_risco.lower() == "baixo":
            acao = "Apostar na Coleção (Compra Alta)"
        elif nivel_risco.lower() == "alto":
            acao = "Evitar Aquisição em Grande Escala"
        elif score >= 70:
            acao = "Testar Pequeno Lote (5 a 10 peças)"
        else:
            acao = "Manter Compra Mínima"

    diagnostico = (
        f"A análise semântica identificou alinhamento com a tendência '{termo}' (Categoria: {categoria}, "
        f"Relevância: {score:.1f}/100, Sazonalidade: {sazonalidade}). Nível de risco mercadológico: {nivel_risco}."
    )

    detalhes_docs = " | ".join([d.get("documento", "") for d in documentos_recuperados[:2]])
    justificativa = (
        f"Com base nos relatórios de tendências ({', '.join(fontes)}), observou-se: {detalhes_docs}."
        f"{estoque_alerta} Essa decisão visa otimizar o fluxo de caixa do lojista e prevenir capital parado."
    )

    return {
        "pergunta": pergunta,
        "diagnostico": diagnostico,
        "acao_recomendada": acao,
        "nivel_risco": nivel_risco,
        "justificativa_explicavel": justificativa,
        "fontes_consultadas": fontes
    }

def executar_rag_llm(
    pergunta: str,
    documentos_recuperados: List[Dict[str, Any]],
    produto_info: Optional[Dict[str, Any]] = None,
    informar_risco: bool = True,
) -> Optional[Dict[str, Any]]:
    """informar_risco=False reproduz o prompt anterior (sem o risco calculado), usado só na avaliação."""
    llm = _obter_llm()
    if not llm:
        return None

    referencia = documentos_recuperados[0]["metadados"] if documentos_recuperados else {}
    risco_calculado = referencia.get("nivel_risco", "Moderado")
    instrucao_risco = (
        f"use exatamente o risco calculado informado abaixo ('{risco_calculado}')."
        if informar_risco else "exatamente 'Baixo', 'Moderado' ou 'Alto'."
    )
    bloco_risco = (
        f"Risco calculado a partir dos dados do Google Trends para a tendência principal "
        f"(\"{referencia.get('termo', 'não identificada')}\"): {risco_calculado}.\n"
        f"A ação recomendada precisa ser compatível com esse risco:\n{coerencia.regras_para_prompt()}\n"
        "Use apenas os números que aparecem no contexto; não invente percentuais nem scores.\n\n"
        if informar_risco else ""
    )

    contexto_textos = "\n---\n".join([d["documento"] for d in documentos_recuperados])

    info_loja = "Nenhum produto cadastrado informado."
    if produto_info:
        info_loja = (
            f"Produto: {produto_info.get('nome')}, Categoria: {produto_info.get('categoria')}, "
            f"Estoque Atual: {produto_info.get('quantidade_estoque')}, "
            f"Estoque Mínimo: {produto_info.get('estoque_minimo')}, Preço Médio: R$ {produto_info.get('preco_medio')}"
        )

    prompt_texto = f"""Você é um consultor especialista em tendências e gestão de compras para o varejo de moda masculina.
Seu objetivo é apoiar pequenos lojistas a decidirem quais produtos adquirir, fornecendo recomendações interpretáveis e explicáveis para evitar capital imobilizado e excesso de estoque.

Instruções:
1. Analise o contexto de mercado e os dados de estoque da loja abaixo.
2. Responda ESTRITAMENTE em formato JSON (sem blocos markdown adicionais) com estas 5 chaves exatas:
   "diagnostico": resumo do comportamento de mercado e da tendência.
   "acao_recomendada": ação direta e prática (ex: 'Aumentar Pedido com Urgência', 'Evitar Compra / Realizar Liquidação', 'Testar Lote Pequeno', etc.).
   "nivel_risco": {instrucao_risco}
   "justificativa_explicavel": explicação detalhada e fundamentada do porquê dessa recomendação, citando as tendências, dados da loja e riscos de estoque.
   "fontes_consultadas": lista com as fontes que aparecem no contexto recuperado (ex: ["Google Trends Brasil"]). Não cite fontes que não estejam no contexto.

{bloco_risco}Contexto de Mercado Recuperado (o primeiro item é a tendência principal):
{contexto_textos}

Dados da Loja / Estoque:
{info_loja}

Pergunta do Lojista:
{pergunta}
"""
    try:
        texto_resp = _invocar_llm(llm, prompt_texto, "consulta_rag")
        dados = _extrair_json_resposta(texto_resp)
        if isinstance(dados, dict) and "acao_recomendada" in dados:
            dados["pergunta"] = pergunta
            return dados
    except Exception as err:
        logger.warning("Falha ao invocar LLM, usando regras locais: %s", err)

    return None

def _priorizar_tendencia_do_produto(docs, codigo):
    """Coloca a tendência vinculada ao produto em primeiro lugar (sem repetir na lista)."""
    if not codigo:
        return docs
    vinculada = vector_db.obter_tendencia(codigo)
    if vinculada is None:
        return docs
    return [vinculada] + [d for d in docs if d["id"] != codigo][:2]

def consultar_rag(
    pergunta: str,
    categoria: Optional[str] = None,
    produto_id: Optional[int] = None,
    db: Optional[Session] = None,
    salvar_historico: bool = True
) -> Dict[str, Any]:
    docs = vector_db.buscar_tendencias_similares(query=pergunta, n_results=3, categoria=categoria)

    produto_info = None
    if produto_id and db:
        prod = db.query(models.ProdutoModel).filter(models.ProdutoModel.id == produto_id).first()
        if prod:
            produto_info = {
                "id": prod.id,
                "nome": prod.nome,
                "categoria": prod.categoria,
                "quantidade_estoque": prod.quantidade_estoque,
                "estoque_minimo": prod.estoque_minimo,
                "preco_medio": prod.preco_medio,
                "tendencia_score": prod.tendencia_score
            }
            docs = _priorizar_tendencia_do_produto(docs, prod.tendencia_codigo)

    # A primeira tendência da lista é a referência: dela vêm o risco e a ação das regras.
    resposta_regras = sintetizar_resposta_contextual(pergunta, docs, produto_info)
    resultado = executar_rag_llm(pergunta, docs, produto_info)
    if resultado:
        metricas.RAG_RESPOSTAS.labels("llm").inc()
        ajustes = coerencia.alinhar(resultado, resposta_regras["nivel_risco"], resposta_regras["acao_recomendada"])
        for ajuste in ajustes:
            metricas.RAG_AJUSTES.labels(ajuste).inc()
        if ajustes:
            logger.info("Resposta do LLM ajustada ao risco calculado: %s", ", ".join(ajustes))
        resultado["ajustes_coerencia"] = ajustes
    else:
        metricas.RAG_RESPOSTAS.labels("regras").inc()
        resultado = resposta_regras

    if salvar_historico and db:
        try:
            nova_rec = models.RecomendacaoModel(
                produto_id=produto_id,
                titulo=f"Análise: {pergunta[:80]}",
                categoria=categoria or (produto_info.get("categoria") if produto_info else "Geral"),
                acao_sugerida=resultado.get("acao_recomendada", "Monitorar"),
                justificativa=resultado.get("justificativa_explicavel", ""),
                nivel_prioridade="Alta" if resultado.get("nivel_risco") in ["Alto", "Baixo"] else "Média"
            )
            db.add(nova_rec)
            db.commit()
            resultado["recomendacao_id"] = nova_rec.id
        except Exception as err:
            logger.error("Nao foi possivel salvar recomendacao: %s", err)
            db.rollback()

    return resultado

class LLMIndisponivel(Exception):
    """O LLM não está configurado ou não respondeu a tempo."""

def gerar_novas_tendencias_com_ia(tema: str = "Moda Masculina Atual", db: Optional[Session] = None) -> List[Dict[str, Any]]:
    llm = _obter_llm(timeout=TEMPO_LIMITE_GERACAO)
    if not llm:
        raise LLMIndisponivel("Nenhuma chave de IA configurada no servidor.")

    prompt = f"""Você é um analista de mercado de moda masculina.
Sugira de 3 a 5 tendências emergentes para o segmento de moda masculina com foco no tema: '{tema}'.

Responda EXCLUSIVAMENTE em formato JSON (um array de objetos):
[
  {{
    "termo": "Nome da Tendência (ex: Camisa Polo em Tricot)",
    "categoria": "Camisas, Calças, Calçados, Bermudas, Camisetas ou Jaquetas",
    "score_relevancia": 88.5,
    "sazonalidade": "Primavera/Verão, Outono/Inverno ou Atemporal",
    "nivel_risco": "Baixo, Moderado ou Alto",
    "descricao": "Comportamento do consumidor, motivos da alta e conselho para o pequeno lojista."
  }}
]
"""
    try:
        texto = _invocar_llm(llm, prompt, "gerar_tendencias")
    except Exception as erro:
        logger.error("Falha ao gerar tendencias com LLM: %s", erro)
        raise LLMIndisponivel("A IA não respondeu a tempo. Tente de novo em alguns instantes.") from erro
    lista_tendencias = _extrair_json_resposta(texto)
    if not isinstance(lista_tendencias, list) or not lista_tendencias:
        raise LLMIndisponivel("A IA respondeu em um formato inesperado. Tente de novo.")

    try:
        tendencias_criadas = []
        chroma_client = vector_db.get_trends_collection()

        for t in lista_tendencias:
            termo = t.get("termo")
            categoria = t.get("categoria", "Geral")
            score = float(t.get("score_relevancia", 75.0))
            sazonalidade = t.get("sazonalidade", "Atemporal")
            risco = t.get("nivel_risco", "Moderado")
            descricao = t.get("descricao", "")
            fonte = "Sugestão de LLM (não verificada)"

            if db:
                existente = db.query(models.TendenciaModel).filter(models.TendenciaModel.termo == termo).first()
                if not existente:
                    novo_registro = models.TendenciaModel(
                        termo=termo,
                        categoria=categoria,
                        score_relevancia=score,
                        sazonalidade=sazonalidade,
                        nivel_risco=risco,
                        descricao=descricao,
                        fonte=fonte
                    )
                    db.add(novo_registro)
                    db.commit()
                    db.refresh(novo_registro)
                    t["id"] = novo_registro.id
                else:
                    t["id"] = existente.id

            doc_id = "ia_trend_" + hashlib.sha1(termo.encode("utf-8")).hexdigest()[:12]
            doc_texto = (
                f"Tendência: {termo}. Categoria: {categoria}. Sazonalidade: {sazonalidade}. "
                f"Nível de Risco: {risco}. Relevância: {score}/100. Fonte: {fonte}. "
                f"Análise de Mercado IA: {descricao}"
            )
            # Mesmo formato da base (ver vector_db.py): o vetor vem só da descrição da peça.
            chroma_client.upsert(
                documents=[f"{termo}. Categoria: {categoria}. {descricao}"],
                metadatas=[{
                    "texto_completo": doc_texto,
                    "termo": termo,
                    "categoria": categoria,
                    "sazonalidade": sazonalidade,
                    "nivel_risco": risco,
                    "score_relevancia": score,
                    "fonte": fonte
                }],
                ids=[doc_id]
            )
            tendencias_criadas.append(t)

        return tendencias_criadas
    except Exception as e:
        logger.error("Falha ao gerar tendencias com LLM: %s", e)
        return []

def analisar_produto_com_ia(produto_id: int, db: Session) -> Dict[str, Any]:
    prod = db.query(models.ProdutoModel).filter(models.ProdutoModel.id == produto_id).first()
    if not prod:
        return {"erro": "Produto não encontrado"}

    docs = vector_db.buscar_tendencias_similares(query=prod.nome, n_results=3, categoria=prod.categoria)
    docs = _priorizar_tendencia_do_produto(docs, prod.tendencia_codigo)
    contexto = "\n".join([d["documento"] for d in docs])
    produto_info = {
        "nome": prod.nome,
        "quantidade_estoque": prod.quantidade_estoque,
        "estoque_minimo": prod.estoque_minimo,
    }
    regras = sintetizar_resposta_contextual(f"Avaliação de {prod.nome}", docs, produto_info)

    llm = _obter_llm()
    if not llm:
        return {"erro": "LLM não configurado"}

    prompt = f"""Você é um consultor especialista em compras e inteligência de moda masculina.
Avalie o seguinte produto do lojista com base nas tendências de mercado atuais:

Produto: {prod.nome}
Categoria: {prod.categoria}
Preço Médio de Venda: R$ {prod.preco_medio}
Estoque Atual: {prod.quantidade_estoque} un
Estoque Mínimo: {prod.estoque_minimo} un

Risco calculado a partir do Google Trends para a tendência vinculada ao produto: {regras['nivel_risco']}.
A ação precisa ser compatível com esse risco:
{coerencia.regras_para_prompt()}
Use apenas os números que aparecem no contexto.

Contexto de Mercado Recuperado (o primeiro item é a tendência vinculada ao produto):
{contexto}

Responda ESTRITAMENTE em formato JSON:
{{
  "acao_recomendada": "Aumentar Pedido / Manter / Reduzir Pedido / Liquidar",
  "nivel_risco": "{regras['nivel_risco']}",
  "diagnostico": "Resumo do comportamento deste produto no mercado atual.",
  "justificativa_explicavel": "Explicação detalhada relacionando o estoque ({prod.quantidade_estoque} un) com a demanda do mercado."
}}
"""
    try:
        texto = _invocar_llm(llm, prompt, "analisar_produto")
        analise = _extrair_json_resposta(texto)

        if isinstance(analise, dict):
            # O score do produto continua vindo da tendência vinculada (dados reais), não do LLM.
            ajustes = coerencia.alinhar(analise, regras["nivel_risco"], regras["acao_recomendada"])
            for ajuste in ajustes:
                metricas.RAG_AJUSTES.labels(ajuste).inc()
            analise["ajustes_coerencia"] = ajustes
            analise["tendencia_score"] = prod.tendencia_score
            analise["tendencia_vinculada"] = prod.tendencia_termo

            nova_rec = models.RecomendacaoModel(
                produto_id=prod.id,
                titulo=f"Avaliação IA: {prod.nome}",
                categoria=prod.categoria,
                acao_sugerida=analise.get("acao_recomendada", "Monitorar"),
                justificativa=analise.get("justificativa_explicavel", ""),
                nivel_prioridade="Alta" if analise.get("nivel_risco") in ["Alto", "Baixo"] else "Média"
            )
            db.add(nova_rec)
            db.commit()
            db.refresh(prod)

            analise["produto_id"] = prod.id
            analise["produto_nome"] = prod.nome
            analise["recomendacao_id"] = nova_rec.id
            return analise
    except Exception as e:
        logger.error("Falha ao analisar produto com LLM: %s", e)

    return {"erro": "Falha na análise com IA"}

def gerar_briefing_executivo_ia(db: Session) -> Dict[str, Any]:
    llm = _obter_llm()
    if not llm:
        return {
            "resumo_executivo": "Configure a chave de IA para gerar o briefing automático.",
            "pontos_atencao": [],
            "oportunidades": []
        }

    produtos = db.query(models.ProdutoModel).all()
    tendencias = db.query(models.TendenciaModel).order_by(models.TendenciaModel.score_relevancia.desc()).limit(6).all()

    dados_loja = [
        f"- {p.nome} ({p.categoria}): {p.quantidade_estoque} em estoque (mínimo: {p.estoque_minimo})"
        for p in produtos
    ]
    dados_tendencias = [
        f"- {t.termo} ({t.categoria}): Score {t.score_relevancia}/100, Risco: {t.nivel_risco}"
        for t in tendencias
    ]

    texto_dados_loja = "\n".join(dados_loja) if dados_loja else "Nenhum produto cadastrado"
    texto_dados_tendencias = "\n".join(dados_tendencias) if dados_tendencias else "Nenhuma tendência cadastrada"

    prompt = f"""Você é um consultor de compras para o varejo de moda masculina.
Escreva um briefing executivo para o pequeno lojista com base nestes dados:

Produtos e Estoques da Loja:
{texto_dados_loja}

Top Tendências de Mercado Atuais:
{texto_dados_tendencias}

Responda ESTRITAMENTE em formato JSON:
{{
  "titulo": "Briefing Executivo de Mercado & Estoque",
  "resumo_executivo": "Parágrafo direto e assertivo resumindo a situação da loja e as principais oportunidades do varejo masculino hoje.",
  "pontos_atencao": ["Alerta sobre produto X ou categoria Y", "Risco de estoque em ..."],
  "oportunidades": ["Apostar em ...", "Reforçar pedidos de ..."]
}}
"""
    try:
        texto = _invocar_llm(llm, prompt, "briefing")
        dados = _extrair_json_resposta(texto)
        if isinstance(dados, dict):
            return dados
    except Exception as e:
        logger.error("Falha ao gerar briefing: %s", e)

    return {
        "titulo": "Briefing Executivo",
        "resumo_executivo": "Não foi possível gerar o briefing agora. Tente novamente em instantes.",
        "pontos_atencao": [],
        "oportunidades": []
    }
