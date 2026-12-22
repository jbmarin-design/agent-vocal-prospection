# Essais en voix, par le XiVO de maquette

Avant tout vrai appel, une campagne se joue deux fois : en texte (`avp simulation <id>`), puis en voix par le XiVO.
En voix, Sarah est la vraie : même transcription, même Claude, même voix, même détection de répondeur. Le faux
prospect est joué par Claude avec une autre voix. L'appel, lui, passe vraiment par le XiVO de maquette.

    Sarah (LiveKit) ──► pre-xivo ──► faux prospect (LiveKit)
                           └─ enregistrement par le XiVO CC de maquette ──► transcription ──► notes ──► Metabase

L'enregistrement est celui du XiVO CC, pas du banc d'essai. La transcription et la notation sont dans le dépôt
`analyse-appels` (entrée `avp_mairies` de `grilles.json`, barème dans `procedures/prospection-mairies.md`).

## Sécurité

- `outils/essais_voix.py` refuse tout trunk dont l'adresse n'est pas 10.64.0.20 (maquette), et tout agent autre que `avp-essais`.
- Aucun vrai numéro : le XiVO relie Sarah au faux prospect par un code propre à l'appel.
- Données à part (`/opt/avp-essais/data`), pas d'Axonaut, pas d'agenda. L'agent en service n'est pas touché.

## Sur le XiVO de maquette

`xivo/maquette/pjsip-avp-essais.conf` → `/etc/asterisk/pjsip.d/90-avp-essais.conf`, et `xivo/maquette/avp-essais.conf` →
`/etc/asterisk/extensions_extra.d/`. Ces fichiers ne se voient pas dans l'interface web. Retrait : les supprimer, puis
recharger pjsip et le dialplan.

## Lancer (sur la sandbox)

Copier `src campaigns simulations prompts outils` dans `/opt/avp-essais`, puis, depuis ce dossier :

    bash outils/essais-voix.sh trunk                         # une seule fois : crée ou retrouve le trunk de maquette
    bash outils/essais-voix.sh worker                        # l'agent d'essai, en tâche de fond
    bash outils/essais-voix.sh jouer mairies --parallele 3   # tous les scénarios ; -s <id> pour un seul
    docker rm -f avp-essais-worker                           # quand c'est fini
    systemctl start analyse-appels                           # transcrire (sinon 21 h 30)

Puis sur le VPS de l'agent : `systemctl --user start analyse-robot` (sinon 6 h 45).
Le worker relit `src` au démarrage ; les consignes de campagne sont relues à chaque appel.

## Écouter et lire

Metabase de la maquette, tableau « Prospection : appels de Sarah » : note, résumé, conversation et lien vers l'enregistrement.

## Ce qui est contrôlé

- à la fin de chaque appel : le résultat attendu (`attendu` : issue, rendez-vous, e-mail exact, mots interdits, longueur) ;
- ensuite, sur l'enregistrement : six critères notés par Claude, chaque note appuyée sur une phrase retrouvée dans l'appel.

## Limites

Le faux prospect est poli, parle net et sans bruit de fond. Sa dictée d'e-mail est une voix de synthèse : elle ne prouve
pas que Sarah comprend une vraie personne. Les notes viennent d'une IA : réécouter l'appel avant de conclure.
