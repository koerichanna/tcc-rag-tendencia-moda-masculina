# Arquitetura do Projeto Moda

**Projeto:** Sistema RAG para Apoio à Tomada de Decisão no Varejo de Moda Masculina  
**Autora:** Anna Koerich  
**Instituição:** Centro Universitário Católica de Santa Catarina (Católica SC)  
**Linha de Projeto:** Inteligência Artificial (IA)  
**Semestre:** 2026/2 — 8º Período  

---

## 1. Visão Geral do Sistema

Pequenas lojas de moda masculina costumam comprar "no feeling" e acabam com estoque parado. O Projeto Moda usa **RAG (Retrieval-Augmented Generation)**: busca as tendências de mercado mais parecidas com a pergunta do lojista, cruza com o estoque da loja e devolve uma recomendação com justificativa e fontes.

---

## 2. Modelo C4 de Arquitetura

### 2.1 Nível 1: Diagrama de Contexto
Apresenta os usuários do sistema, os limites da solução e suas integrações com o mundo externo.

```mermaid
flowchart TD
    User["Lojista / Gestor de Compras<br/>(Pequeno Varejista de Moda Masculina)"]
    System["Sistema RAG Moda Masculina<br/>[Software System]<br/>Plataforma inteligente de análise de tendências e recomendação de compras"]
    Gemini["Google Gemini AI API<br/>[External System]<br/>Modelos LLM para síntese explicável e briefing executivo"]
    MarketData["Google Trends Brasil<br/>[External Data Source]<br/>Interesse de busca semanal de 53 termos de moda masculina (pytrends)"]

    User -->|"Consulta tendências, analisa estoque e solicita recomendações"| System
    System -->|"Envia contexto de mercado e prompt estruturado"| Gemini
    Gemini -->|"Retorna diagnóstico mercadológico em formato JSON"| System
    MarketData -.->|"Coleta semanal (toda segunda, na VM): base do score, do risco e da sazonalidade"| System
```

---

### 2.2 Nível 2: Diagrama de Containers
Decompõe o sistema em suas unidades de execução e armazenamento e mostra onde elas rodam.

```mermaid
flowchart TD
    User["Lojista<br/>[Navegador]"]

    subgraph VM ["VM da Azure (Docker Compose): produção e homologação separadas"]
        Caddy["Caddy<br/>[Proxy reverso]<br/>HTTPS automático e roteamento por domínio"]
        SPA["Frontend SPA<br/>[React 19 + Vite + Nginx]<br/>Painel, consultor RAG, tendências e estoque; o Nginx repassa /api ao backend"]
        API["Backend REST API<br/>[FastAPI / Python 3.11]<br/>Rotas, autenticação, motor RAG, vínculo produto-tendência e coerência"]
        Postgres[("PostgreSQL 16<br/>[Banco Relacional]<br/>Produtos, estoque, tendências, recomendações e usuários")]
        Chroma[("ChromaDB Persistente<br/>[Banco Vetorial]<br/>Tendências com embeddings e metadados (score, risco, fonte)")]
        Monit["Prometheus + Grafana<br/>[Observabilidade]<br/>Métricas, painel e alertas"]
    end

    Gemini["Google Gemini<br/>[External System]<br/>Gera a resposta a partir do contexto recuperado"]
    GH["GitHub Actions + GHCR<br/>[CI/CD]<br/>Testes, SonarCloud, imagens, deploy e coleta semanal"]

    User -->|"HTTPS"| Caddy
    Caddy --> SPA
    Caddy -->|"domínio de monitoramento"| Monit
    SPA -->|"/api (HTTP / JSON)"| API
    API -->|"SQLAlchemy: estoque do produto"| Postgres
    API -->|"busca híbrida (vetorial + BM25)"| Chroma
    API -->|"prompt com tendências + estoque"| Gemini
    Monit -.->|"lê /metrics"| API
    GH -.->|"az vm run-command (sem SSH)"| VM
```

---

### 2.3 Nível 3: Diagrama de Componentes (Backend FastAPI)
Detalha a organização interna dos módulos da API.

```mermaid
flowchart LR
    Router["main.py<br/>(Rotas REST, CORS & Middleware de Latência)"]
    DBLayer["database.py & models.py<br/>(Mapeamento Objeto-Relacional SQLAlchemy)"]
    Schemas["schemas.py<br/>(Validação Pydantic v2 dos contratos JSON)"]
    RAGEngine["rag_engine.py<br/>(Orquestrador RAG, Fallback Heurístico e Integração LLM)"]
    VectorDB["vector_db.py & busca.py<br/>(Cliente ChromaDB e busca híbrida: vetorial + BM25 com RRF)"]
    Vinculo["vinculo.py<br/>(Liga cada produto à tendência real mais parecida)"]
    Coerencia["coerencia.py<br/>(Confere se a ação do LLM respeita o risco calculado)"]
    Pipeline["pipeline/<br/>(Coleta do Google Trends, score, risco e sazonalidade)"]

    Router --> Schemas
    Router --> DBLayer
    Router --> RAGEngine
    Router --> Vinculo
    Vinculo --> VectorDB
    RAGEngine --> VectorDB
    RAGEngine --> DBLayer
    RAGEngine --> Coerencia
    Pipeline -.->|"market_trends.json"| VectorDB
```

---

## 3. Modelo de Dados Relacional (DER)

```mermaid
erDiagram
    PRODUTOS ||--o{ RECOMENDACOES : "gera"
    TENDENCIAS |o--o{ PRODUTOS : "vincula (tendencia_codigo = codigo)"
    
    PRODUTOS {
        int id PK
        string nome
        string categoria
        float preco_medio
        float custo_aquisicao
        int quantidade_estoque
        int estoque_minimo
        float tendencia_score
        string tendencia_codigo
        datetime data_atualizacao
    }

    TENDENCIAS {
        int id PK
        string codigo UK
        string termo
        string categoria
        float score_relevancia
        string sazonalidade
        string nivel_risco
        text descricao
        string fonte
        datetime data_registro
    }

    RECOMENDACOES {
        int id PK
        int produto_id FK
        string titulo
        string categoria
        string acao_sugerida
        text justificativa
        string nivel_prioridade
        datetime data_criacao
    }

    USUARIOS {
        int id PK
        string nome_usuario UK
        string senha_hash
        string perfil
        boolean ativo
        datetime criado_em
    }
```

O vínculo entre produto e tendência não tem chave estrangeira no banco: ele é calculado pelo
ChromaDB (`vinculo.py`) e não deve impedir o cadastro do produto. As tendências sugeridas pelo LLM
ficam com a fonte "Sugestão de LLM (não verificada)" e nunca são usadas no vínculo.

---

## 4. Pipeline de Inteligência Artificial & RAG

```mermaid
sequenceDiagram
    autonumber
    actor Lojista
    participant UI as Frontend React
    participant API as FastAPI REST
    participant Chroma as ChromaDB Vetorial
    participant PG as PostgreSQL
    participant LLM as Google Gemini

    Lojista->>UI: Digita dúvida (ex.: "Vale a pena comprar camisas de linho?")
    UI->>API: POST /rag/consultar { pergunta, produto_id }
    API->>Chroma: buscar_tendencias_similares(query, n_results=3)
    Chroma-->>API: Retorna top-3 documentos com metadados (score, fonte, sazonalidade)
    opt Produto informado
        API->>PG: Consulta estoque atual, estoque mínimo e tendência vinculada
        PG-->>API: Retorna dados estruturados de estoque
        API->>API: Coloca a tendência vinculada em primeiro lugar
    end
    API->>API: Regras locais cruzam risco x estoque (resposta de referência)
    API->>LLM: Injeta documentos recuperados + risco calculado + estoque + prompt explicável
    LLM-->>API: Retorna diagnóstico, ação recomendada, nível de risco e justificativa
    API->>API: coerencia.alinhar: corrige a ação se contradisser o risco (sem LLM, vale a das regras)
    API->>PG: Salva registro na tabela 'recomendacoes'
    API-->>UI: Retorna JSON estruturado e cabeçalho X-Response-Time-Ms
    UI-->>Lojista: Exibe cards visuais com cores de risco e justificativa fundamentada
```

---

## 5. Núcleo Comum de Engenharia

Requisitos do [Portfólio Directions](https://github.com/CatolicaSC-Portfolio/The-Portfolio-Playbook/blob/main/directions/portfolio-directions-GERAL.md):

| Requisito | Como está no projeto |
| :--- | :--- |
| Wiki | Este conteúdo, publicado na Wiki do GitHub do repositório. |
| CI/CD | `.github/workflows/ci.yml`: Ruff, Pytest (com PostgreSQL), lint/build do frontend, SonarCloud, imagens no GHCR e deploy na Azure. |
| Análise estática e segurança | Ruff e Oxlint no pipeline; SonarCloud (`sonar-project.properties`). |
| Observabilidade | Prometheus coleta `/metrics` das duas APIs (requisições, latência, erros, chamadas e latência do LLM, origem das respostas do RAG); Grafana com painel e alertas. Ver [observabilidade](observabilidade.md). |
| Ambientes | Desenvolvimento local (`docker-compose.yml`), homologação (`develop`) e produção (`main`) na VM, ver [ADR 001](adr/0001-hospedagem-nuvem.md). |

---

## 6. Execução

Ver [README](../README.md#rodando-localmente) para rodar localmente e o
[ADR 001](adr/0001-hospedagem-nuvem.md) para o deploy.
