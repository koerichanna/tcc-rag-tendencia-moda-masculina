#!/usr/bin/env bash
# Coleta semanal do Google Trends, executada na VM pelo workflow atualizar-trends.yml
# (az vm run-command, sem SSH na VM). Ver docs/adr/0002-coleta-do-google-trends-na-vm.md.
#
# O Google Trends recusa as consultas vindas dos IPs do GitHub Actions; da VM ele responde.
# A coleta roda num contêiner Python descartável, num clone só para isso (o clone usado pelo
# deploy e pelo Caddy não é tocado), e o resultado é gravado na develop com uma chave de deploy
# que só tem acesso a este repositório. O push dispara o CI, que testa e publica em homologação.
set -euo pipefail
# o run-command devolve só o fim da saída: junta stderr no stdout
exec 2>&1

DIR=/opt/projeto-moda
CLONE="$DIR/coleta"
SSH_DIR="$DIR/.ssh"
REPO=git@github.com:koerichanna/tcc-rag-tendencia-moda-masculina.git
export GIT_SSH_COMMAND="ssh -i $SSH_DIR/coleta_deploy_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=$SSH_DIR/known_hosts"

if [[ ! -d "$CLONE/.git" ]]; then
  git clone --quiet --branch develop "$REPO" "$CLONE"
fi
cd "$CLONE"
git fetch --quiet origin develop
git checkout --quiet -B develop origin/develop
git clean --quiet -fd -- apps/backend/data

# Só o pytrends (que traz o pandas), com versões e hashes travados e apenas pacotes já compilados.
# O cache do pip fica num volume para as próximas semanas não baixarem tudo de novo.
docker run --rm \
  -v "$CLONE/apps/backend:/app" \
  -v projeto-moda-coleta-pip:/root/.cache/pip \
  -w /app \
  python:3.11-slim \
  sh -c 'pip install --quiet --root-user-action=ignore --require-hashes --only-binary :all: -r requirements-trends.txt \
         && python -m pipeline.coleta_trends \
         && python -m pipeline.preprocessamento'

git add apps/backend/data/raw apps/backend/data/market_trends.json
if git diff --cached --quiet; then
  echo "Nada mudou desde a última coleta. Coleta concluida"
  exit 0
fi
git -c user.name="Coleta semanal (VM)" -c user.email="coleta-semanal@vm-projeto-moda.invalid" \
  commit --quiet -m "chore(dados): atualiza coleta semanal do Google Trends ($(date +%F))"
git push --quiet origin develop
echo "Coleta gravada na develop ($(git rev-parse --short HEAD)). Coleta concluida"
