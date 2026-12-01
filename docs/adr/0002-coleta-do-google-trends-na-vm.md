# ADR 0002: Coleta do Google Trends na VM

## Status
Aceito (01/12/2026)

## Contexto

A base de tendências é recalculada a partir do interesse de busca no Google Trends. A coleta semanal
rodava num runner do GitHub Actions (`.github/workflows/atualizar-trends.yml`), e nenhuma execução
desse workflow terminou com sucesso. Na primeira execução agendada (30/11/2026), o passo de coleta
esgotou as 3 tentativas do primeiro termo e falhou, sem gravar nada.

A causa é o lugar de onde a consulta sai, não o código. Em 01/12/2026 a mesma consulta
(`camisa de linho`, Brasil, 5 anos) foi feita de três lugares:

| Origem | Resultado |
| :--- | :--- |
| Runner do GitHub Actions | recusada nas 3 tentativas |
| Computador da autora | 262 semanas |
| VM do projeto na Azure | 262 semanas |

O Google Trends não tem API oficial; a biblioteca `pytrends` usa os mesmos endereços do site, e o
Google recusa consultas de IPs compartilhados por muitos usuários, como os dos runners do GitHub.

## Alternativas

**Coleta manual semanal.** A autora roda a coleta no próprio computador e abre um PR. Funciona, mas
depende de alguém lembrar toda semana, e a documentação que promete atualização automática teria de
mudar.

**Runner próprio (self-hosted) do GitHub na VM.** Rodaria o workflow inteiro na VM. Num repositório
público, um runner próprio pode executar código vindo de pull requests de terceiros, e o GitHub
desaconselha esse uso.

**Agendar no GitHub e coletar na VM (escolhida).** O workflow continua agendado no GitHub (toda
segunda, 06h de Brasília, com o botão "Run workflow"), mas só aciona a VM pelo `az vm run-command`,
o mesmo caminho do deploy, sem SSH na VM. Na VM, `deploy/scripts/coleta.sh`:

1. atualiza um clone usado só para a coleta (`/opt/projeto-moda/coleta`), separado do clone do deploy;
2. roda a coleta e o pré-processamento num contêiner `python:3.11-slim` descartável, instalando só o
   `requirements-trends.txt` (versões e hashes travados, apenas pacotes já compilados);
3. grava a coleta nova e o `market_trends.json` na `develop` com uma **chave de deploy** que só tem
   acesso a este repositório.

O push com a chave de deploy dispara o CI normalmente, que testa e publica em homologação; a produção
recebe os dados no próximo PR `develop` → `main`, como antes.

## Consequências

- A coleta volta a ser automática, e o histórico de execuções continua visível na aba Actions.
- A VM guarda uma chave com permissão de escrita no repositório (`/opt/projeto-moda/.ssh`, só o root
  lê). Quem tiver acesso de root à VM pode gravar no repositório; a chave pode ser revogada a
  qualquer momento em **Settings → Deploy keys**.
- A identidade do GitHub é conferida pela chave do servidor registrada em `known_hosts`, comparada
  com a impressão digital que o GitHub publica.
- A coleta disputa a VM com o deploy: o workflow usa a mesma fila (`deploy-vm`), então um espera o
  outro.
- Se o Google passar a recusar também o IP da VM, o workflow falha sem gravar nada, e a base continua
  com a coleta anterior (o mesmo comportamento de antes).
