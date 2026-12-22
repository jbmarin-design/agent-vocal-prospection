#!/bin/bash
# Sur la sandbox, dans /opt/avp-essais : essais-voix.sh trunk | worker | jouer mairies [-s id] [--parallele 3]
# Trunk de la maquette seulement (identifiant dans trunk-maquette.txt, écrit par « trunk »).
cd "$(dirname "$0")/.." || exit 1
case "$1" in worker) D="-d --cpus 2.5";; *) D="--rm --cpus 1.5";; esac
lancer() { docker run $D --name "avp-essais-$1" --network host --env-file /opt/agent-vocal-prospection/.env \
  -e SIP_OUTBOUND_TRUNK_ID="$(cat trunk-maquette.txt 2>/dev/null)" -e AGENT_NAME=avp-essais -e TRANSFER_TARGET= -e AXONAUT_API_KEY= \
  -e GOOGLE_CLIENT_ID= -e GOOGLE_CLIENT_SECRET= -e GOOGLE_CALENDAR_ID= -e DRY_RUN=false \
  -e DATA_DIR=/essai/data -e DB_PATH=/essai/data/avp.db -e CAMPAIGNS_DIR=/essai/campaigns -e SIMULATIONS_DIR=/essai/simulations \
  -e PROMPTS_DIR=/essai/prompts -e PYTHONPATH=/essai/src -v "$PWD:/essai" -w /essai \
  --entrypoint python ghcr.io/jbmarin-design/avp-agent-worker:main outils/essais_voix.py "$@"; }
if [ "$1" = trunk ]; then T=$(lancer trunk) && echo "$T" | tail -1 | tee trunk-maquette.txt; else lancer "$@"; fi
