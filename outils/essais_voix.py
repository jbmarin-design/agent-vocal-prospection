"""Essais en voix à travers le XiVO de maquette : Sarah appelle un faux prospect joué par Claude.

    python outils/essais_voix.py worker                      # l'agent d'essai (à lancer d'abord)
    python outils/essais_voix.py jouer mairies [-s id ...]   # joue les appels

Sarah compose un vrai numéro SIP vers pre-xivo, qui fait sonner le faux prospect et déclenche l'enregistrement
standard du XiVO CC. Le programme ne garde aucun son : les enregistrements sont dans le XiVO CC de maquette, puis
transcrits, notés et affichés dans Metabase par le projet analyse-appels.
Aucun appel ne peut sortir : le programme refuse tout autre trunk que la maquette, dont le plan d'appel
(xivo/maquette/avp-essais.conf) n'accepte que des numéros fictifs. Mode d'emploi : docs/campagnes/essais-voix.md.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import secrets
import sys
import time
from pathlib import Path

from livekit import api, rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    cli,
    function_tool,
    room_io,
)
from livekit.agents.utils import http_context
from livekit.plugins import cartesia

from avp import db
from avp.agent import worker as prod
from avp.agent.session import build_llm, build_stt, load_vad
from avp.campaigns import load_campaign
from avp.config import get_settings
from avp.livekit_admin import dispatch_call, participant_identity_for, room_name_for
from avp.models import CallMetadata, CallRecordFile, Prospect
from avp.orchestrator.slots import compute_rdv_slots
from avp.postcall import _make_anthropic_client, analyze_call, apply_analysis
from avp.simulation import (
    PROSPECT_SYSTEM,
    Scenario,
    SimulationResult,
    evaluate,
    format_result,
    load_scenarios,
)

logger = logging.getLogger("avp.essais")
MAQUETTE = "10.64.0.20"  # pre-xivo
AGENT_ESSAIS = "avp-essais"

VOIX = {  # voix françaises Cartesia
    "femme_posee": "735287ee-ce91-4b08-8de4-63315c5ba1fb",
    "femme_vive": "2f8e82c4-cb94-4e6d-8b6a-29bf58ceb60a",
    "femme_jeune": "6d912a43-805f-4673-bbc8-a9e6c45a6ad0",
    "femme_agee": "3b7d569e-01fc-45ef-b74b-29460956c691",
    "femme_seche": "dd951538-c475-4bde-a3f7-9fd7b3e4d8f5",
    "homme_pose": "ce74c4da-4aee-435d-bc6d-81d1a9367e12",
    "homme_grave": "5deeaea9-c3cf-4288-82ec-22d8f04eb158",
    "homme_age": "500d5ceb-6a05-41a1-9cf8-e1562a03ca89",
    "homme_sec": "80e11491-2d8a-4361-ac61-c4f3e0a4f7e7",
    "homme_jeune": "68db3d29-e0ab-4d4f-a5d5-e34ee47d38b7",
}

CONSIGNES_VOIX = """

Tu parles vraiment, ta réponse est lue par une voix de synthèse : pas de symboles, pas de crochets. Une adresse
email se dit toujours épelée, comme dans ton rôle, jamais écrite avec le signe arobase.
Une lettre isolée se dit « la lettre m, comme Marcel ». Quand l'agent relit ton adresse lettre par lettre, tu l'entends
par une transcription imparfaite : les accents, les espaces, les
majuscules et les traits d'union ne s'entendent pas, « Saint-Aubin » et « s a i n t a u b i n » sont la même chose. Si
l'adresse ressemble à la tienne, dis seulement « oui, c'est ça ». Ne corrige qu'un mot vraiment différent.
Quand tout est convenu, laisse l'agent faire son récapitulatif et ses au revoir avant de raccrocher, sauf si ton rôle
est pressé ou fâché. Pour raccrocher : dis au revoir en quelques mots, puis utilise l'outil raccrocher. N'écris jamais [RACCROCHE]."""


async def verifier_trunk() -> None:
    """Le seul trunk admis est celui de la maquette ; sinon on s'arrête avant toute numérotation."""
    s = get_settings()
    if s.agent_name != AGENT_ESSAIS or s.transfer_target:
        sys.exit(f"Refus : il faut AGENT_NAME={AGENT_ESSAIS} et aucun transfert.")
    async with api.LiveKitAPI(s.livekit_url, s.livekit_api_key, s.livekit_api_secret) as lk:
        trunks = (await lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())).items
    if not any(t.sip_trunk_id == s.sip_outbound_trunk_id and t.address == MAQUETTE for t in trunks):
        sys.exit(f"Refus : SIP_OUTBOUND_TRUNK_ID n'est pas le trunk de la maquette ({MAQUETTE}).")


async def creer_trunk() -> None:
    """Trunk LiveKit vers la maquette, créé une seule fois ; affiche son identifiant."""
    s = get_settings()
    async with api.LiveKitAPI(s.livekit_url, s.livekit_api_key, s.livekit_api_secret) as lk:
        trunks = (await lk.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())).items
        t = next((t for t in trunks if t.address == MAQUETTE), None)
        if t is None:
            info = api.SIPOutboundTrunkInfo(name="avp-essais-maquette", address=MAQUETTE, numbers=["0500000000"],
                                            transport=api.SIPTransport.SIP_TRANSPORT_UDP)
            t = await lk.sip.create_outbound_trunk(api.CreateSIPOutboundTrunkRequest(trunk=info))
    print(t.sip_trunk_id)


# --- Worker : le vrai agent, sur le trunk de la maquette --------------------------------------------


async def entree(ctx: JobContext) -> None:
    await verifier_trunk()
    await prod.entrypoint(ctx)


server = AgentServer(setup_fnc=prod.prewarm, port=8097, num_idle_processes=2, load_threshold=0.95)
server.rtc_session(entree, agent_name=AGENT_ESSAIS)


# --- Faux prospect ----------------------------------------------------------------------------------


class FauxProspect(Agent):
    def __init__(self, instructions: str, fin: asyncio.Event) -> None:
        super().__init__(instructions=instructions)
        self._fin = fin

    @function_tool
    async def raccrocher(self) -> None:
        """Raccroche le téléphone. À utiliser juste après avoir dit au revoir, ou si tu en as assez."""
        parole = self.session.current_speech

        async def _apres() -> None:
            if parole is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(parole.wait_for_playout(), 15)
            # Comme une vraie personne : laisse Sarah répondre à l'au revoir (4 s pour commencer, 12 s au plus).
            debut = time.monotonic()
            while self.session.user_state != "speaking" and time.monotonic() - debut < 4:
                await asyncio.sleep(0.1)
            while self.session.user_state == "speaking" and time.monotonic() - debut < 12:
                await asyncio.sleep(0.3)
            await asyncio.sleep(0.5)
            self._fin.set()

        self._tache = asyncio.create_task(_apres())


def jeton(s, room: str, identite: str, *, cache: bool = False) -> str:
    droits = api.VideoGrants(room_join=True, room=room, hidden=cache, can_publish=not cache, can_subscribe=True)
    return api.AccessToken(s.livekit_api_key, s.livekit_api_secret).with_identity(identite).with_grants(droits).to_jwt()


def session_prospect(s, campaign, sc: Scenario, vad) -> AgentSession:
    return AgentSession(
        stt=build_stt(s, campaign), llm=build_llm(s), vad=vad,
        tts=cartesia.TTS(model=s.cartesia_model, language="fr", voice=VOIX[sc.voix or "femme_posee"],
                         api_key=s.cartesia_api_key, sample_rate=24000),
        turn_handling={"turn_detection": "vad", "endpointing": {"min_delay": 0.9, "max_delay": 2.5},
                       "interruption": {"min_duration": 0.8}},
        user_away_timeout=None,
    )


async def jouer_appel(sc: Scenario, campaign, s, slots, vad) -> dict:
    code = f"{secrets.randbelow(10**7):07d}"
    call_id = f"essai_{sc.id}_{code}"  # repris par le XiVO dans avp_call_id : relie l'enregistrement au scénario
    prospect = Prospect(id=None, campaign_id=campaign.id, name=sc.etablissement, phone=f"+3359{code}", city=sc.ville,
                        contact_name=sc.contact, contact_role=campaign.cible.interlocuteur if sc.contact else "")
    meta = CallMetadata(call_id=call_id, campaign_id=campaign.id, prospect=prospect, test_mode=True, rdv_slots=slots)
    identite, salle, salle_prospect = participant_identity_for(call_id), room_name_for(call_id), f"faux-prospect-{code}"
    decroche, fini = asyncio.Event(), asyncio.Event()
    ecoute, ligne = rtc.Room(), rtc.Room()

    def etat(*_a) -> None:  # le XiVO a décroché côté Sarah
        p = ecoute.remote_participants.get(identite)
        if p is not None and p.attributes.get("sip.callStatus") == "active":
            decroche.set()

    for ev in ("participant_attributes_changed", "participant_connected"):
        ecoute.on(ev, etat)
    ecoute.on("disconnected", lambda *_: fini.set())
    ligne.on("participant_disconnected", lambda *_: fini.set())  # le XiVO a raccroché le prospect
    session, erreur, debut = None, "", None
    lk = api.LiveKitAPI(s.livekit_url, s.livekit_api_key, s.livekit_api_secret)
    try:
        # 1. Le faux prospect rejoint le XiVO et y attend l'appel.
        await ligne.connect(s.livekit_url, jeton(s, salle_prospect, "prospect"))
        await lk.sip.create_sip_participant(api.CreateSIPParticipantRequest(
            room_name=salle_prospect, sip_trunk_id=s.sip_outbound_trunk_id, sip_call_to=f"9{code}",
            participant_identity="xivo", wait_until_answered=True), timeout=20)
        session = session_prospect(s, campaign, sc, vad)
        role = PROSPECT_SYSTEM.format(persona=sc.prospect.strip(), hangup="(outil raccrocher)") + CONSIGNES_VOIX
        await session.start(
            agent=FauxProspect(role, fini) if not sc.message else Agent(instructions="Tu es un répondeur."),
            room=ligne,
            room_options=room_io.RoomOptions(audio_input=not sc.message, text_output=False, text_input=False,
                                             participant_identity="xivo"),
        )
        # 2. Sarah appelle, comme en campagne.
        db.create_call(call_id, campaign.id, prospect.phone, salle, None, test_mode=True, db_path=s.db_path)
        await dispatch_call(meta, s)
        await ecoute.connect(s.livekit_url, jeton(s, salle, f"ecoute-{code}", cache=True))
        etat()
        await asyncio.wait_for(decroche.wait(), 45)
        debut = time.monotonic()
        await asyncio.sleep(0.6)
        session.say(sc.message or sc.decroche, allow_interruptions=False)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(fini.wait(), 330)
    except Exception as e:  # noqa: BLE001 - un essai en échec n'arrête pas la série
        logger.exception("essai %s", sc.id)
        erreur = f"{type(e).__name__} : {e}"
    finally:
        duree = round(time.monotonic() - debut) if debut else 0
        with contextlib.suppress(Exception):
            await lk.room.delete_room(api.DeleteRoomRequest(room=salle_prospect))
        await lk.aclose()
        for ferme in (session.aclose() if session else None, ligne.disconnect(), ecoute.disconnect()):
            if ferme is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(ferme, 10)
    return {"scenario": sc.id, "call_id": call_id, "duree_s": duree, "erreur": erreur}


async def controler(essai: dict, sc: Scenario, campaign, client, s, slots) -> SimulationResult:
    """Analyse post-appel habituelle, puis contrôles automatiques du scénario (issue, email, mots interdits)."""
    fichier = Path(s.transcripts_dir) / f"{essai['call_id']}.json"
    for _ in range(120):  # l'agent écrit la transcription après avoir raccroché
        if fichier.exists() or essai["erreur"]:
            break
        await asyncio.sleep(0.5)
    if not fichier.exists():
        vide = CallMetadata(call_id=essai["call_id"], campaign_id=campaign.id,
                            prospect=Prospect(id=None, campaign_id=campaign.id, name="", phone=""))
        return SimulationResult(scenario=sc, record=CallRecordFile(metadata=vide, state={}),
                                erreur=essai["erreur"] or "aucune transcription écrite")
    record = CallRecordFile.model_validate_json(fichier.read_text(encoding="utf-8"))
    r = SimulationResult(scenario=sc, record=record, fin=record.state.end_reason or "", erreur=essai["erreur"])
    try:
        if not sc.message:
            analyse = await analyze_call(record, campaign, client=client, settings=s)
            apply_analysis(record.state, analyse, campaign=campaign, slots=slots, timezone=s.timezone)
            r.score, r.resume = f"{analyse.score} {analyse.score_num}", analyse.resume
            if analyse.documentation_demandee:
                r.documentation = analyse.documentation_email or "(sans email)"
        r.checks = evaluate(r)
    except Exception as e:  # noqa: BLE001
        r.erreur = f"analyse : {type(e).__name__} : {e}"
    return r


async def jouer(a: argparse.Namespace) -> int:
    # Bruit connu de la bibliothèque LiveKit à la fermeture des salles, sans effet sur l'appel.
    sys.unraisablehook = lambda u: None if u.exc_type is AssertionError else sys.__unraisablehook__(u)
    await verifier_trunk()
    s = get_settings()
    s.ensure_dirs()
    db.init_db(s.db_path)
    campaign = load_campaign(a.campagne, s.campaigns_dir)
    scenarios = [x for x in load_scenarios(campaign.id, s) if not a.scenario or x.id in a.scenario]
    if not scenarios:
        sys.exit("aucun scénario à jouer")
    slots = compute_rdv_slots(campaign, db.utcnow(), timezone=s.timezone)
    vad, client, places = load_vad(), _make_anthropic_client(s), asyncio.Semaphore(a.parallele)
    dossier = Path(s.data_dir) / "essais"
    dossier.mkdir(parents=True, exist_ok=True)

    async def un(rang: int, sc: Scenario) -> dict:
        async with places:
            await asyncio.sleep(3 * rang if rang < a.parallele else 0)  # départs décalés
            essai = await jouer_appel(sc, campaign, s, slots, vad)
            if essai["erreur"] and not essai["duree_s"]:  # l'appel n'a pas démarré : une seconde tentative
                essai = await jouer_appel(sc, campaign, s, slots, vad)
        r = await controler(essai, sc, campaign, client, s, slots)
        print(format_result(r) + f"\n   appel {essai['call_id']}, {essai['duree_s']} s\n", flush=True)
        sortie = json.loads(r.model_dump_json()) | {"ok": r.ok, "duree_s": essai["duree_s"]}
        (dossier / f"{essai['call_id']}.json").write_text(json.dumps(sortie, ensure_ascii=False, indent=1), encoding="utf-8")
        return sortie

    async with http_context.open():
        sorties = await asyncio.gather(*(un(i, x) for i, x in enumerate(scenarios)))
    await client.close()
    print(f"=== {sum(x['ok'] for x in sorties)}/{len(sorties)} conformes ===")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "WARNING"))
    if sys.argv[1:2] == ["worker"]:
        asyncio.run(verifier_trunk())
        sys.argv = [sys.argv[0], "start"]
        cli.run_app(server)
    elif sys.argv[1:2] == ["trunk"]:
        asyncio.run(creer_trunk())
    else:
        p = argparse.ArgumentParser(description="Essais en voix sur la maquette XiVO")
        p.add_argument("action", choices=["jouer"])
        p.add_argument("campagne")
        p.add_argument("-s", "--scenario", action="append")
        p.add_argument("--parallele", type=int, default=2)
        sys.exit(asyncio.run(jouer(p.parse_args())))
