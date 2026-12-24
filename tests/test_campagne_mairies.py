"""Campagne mairies : scénarios, et réplique immédiate quand le maire ou la secrétaire de mairie décroche."""

from pathlib import Path

import pytest

from avp.agent.logic import CallUserData, is_self_identification, needs_reception_pitch
from avp.campaigns import load_campaign
from avp.config import Settings
from avp.simulation import load_scenarios

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("texte, attendu", [
    ("Oui, je suis le maire.", True),
    ("Je suis la secrétaire de mairie.", True),
    ("Je suis la secrétaire générale de mairie", True),
    ("Je suis le maire mais pas disponible", False),
    ("Le maire n'est pas là", False),
])
def test_le_maire_ou_la_secretaire_se_presente(texte, attendu):
    assert is_self_identification(texte) is attendu


def test_scenarios_mairies():
    s = Settings(_env_file=None, simulations_dir=ROOT / "simulations")
    scenarios = load_scenarios("mairies", s)
    assert len({x.id for x in scenarios}) == len(scenarios) >= 25
    assert all(x.etablissement.startswith("Mairie") for x in scenarios)  # champs communs repris
    assert load_scenarios("ehpad", s)[0].etablissement.startswith("EHPAD")  # inchangé


def test_campagne_mairies_ne_part_pas_seule():
    c = load_campaign("mairies", ROOT / "campaigns")
    assert c.actif is False
    assert "EHPAD" not in c.offre.resume


def test_analyse_accepte_une_liste_rendue_en_texte():
    from avp.models import CallAnalysis

    base = {"score": "tiede", "score_num": 50, "resume": "x"}
    assert CallAnalysis(**base, suggestions_script='["a", "b"]').suggestions_script == ["a", "b"]
    assert CallAnalysis(**base, suggestions_script="une phrase").suggestions_script == ["une phrase"]
    assert CallAnalysis(**base, suggestions_script=["c"]).suggestions_script == ["c"]


def test_creneaux_mairies_plusieurs_jeudis_sans_le_31_decembre():
    from datetime import datetime
    from pathlib import Path
    from zoneinfo import ZoneInfo

    import yaml

    from avp.models import Campaign
    from avp.orchestrator.slots import compute_rdv_slots

    c = Campaign(**yaml.safe_load(Path("campaigns/mairies.yaml").read_text()))
    jours = [d.date().isoformat() for d in compute_rdv_slots(c, datetime(2026, 12, 22, 18, tzinfo=ZoneInfo("Europe/Paris")))]
    assert "2026-12-31" not in jours and "2026-12-24" not in jours
    assert {"2027-01-07", "2027-01-14"} <= set(jours)


@pytest.mark.parametrize("texte, attendu", [
    ("Merci à vous, Madame Bon, à mardi !", True),
    ("Je vous souhaite de bonnes fêtes !", True),
    ("Il passera à la mairie. Vous préférez jeudi à mardi ?", False),
    ("Jean-Baptiste vous rappellera mardi à dix heures.", False),
])
def test_au_revoir_reconnu_une_seule_fois(texte, attendu):
    from avp.agent.logic import is_goodbye

    assert is_goodbye(texte) is attendu


@pytest.mark.parametrize("texte, attendu", [
    ("Je préfère être prudente avec ce genre de démarchage. Mais si monsieur Marin peut me rappeler mardi, je veux bien.", False),
    ("Encore du démarchage, c'est pénible.", True),
    ("Vous ne pouvez pas me rappeler sans arrêt, c'est du harcèlement.", True),
    ("C'est du démarchage, rappelez-moi jeudi, non en fait ne me rappelez plus.", True),
])
def test_prudence_avec_demande_de_rappel_n_est_pas_une_opposition(texte, attendu):
    from avp.agent.logic import is_complaint

    assert is_complaint(texte) is attendu


@pytest.mark.parametrize("texte, attendu", [
    ("C'est monsieur Delpech, le maire, mais il n'est pas là aujourd'hui.", True),
    ("Monsieur Delpech n'est pas là, c'est à quel sujet ?", True),
    ("Il est là le mardi matin et le vendredi.", True),
    ("Elle est en réunion, je peux prendre un message ?", True),
    ("Envoyez plutôt un mail à la mairie.", True),
    ("Il est absent, rappelez mardi.", True),
    ("Je n'ai pas le temps, envoyez plutôt un mail à la mairie.", True),
    ("Je n'ai pas le temps, il est absent.", False),
    ("Oui, c'est moi qui m'en occupe.", False),
    ("Il n'est pas là et j'ai du monde au guichet.", False),
    ("Encore du démarchage ! Il n'est pas là.", False),
    ("Internet est en panne, il n'est pas là.", False),
    ("Ne quittez pas, je vous le passe.", False),
    ("Il est absent, au revoir.", False),
])
def test_motif_dit_a_l_accueil(texte, attendu):
    ouverture = "Bonjour ! Ici Sarah. Pourrais-je parler à la personne qui suit les contrats ?"
    assert needs_reception_pitch(texte, [ouverture], 1) is attendu


def test_motif_dit_une_seule_fois_et_au_debut():
    absent = "Il n'est pas là."
    assert not needs_reception_pitch(absent, ["C'est pour un audit offert."], 2)
    assert not needs_reception_pitch(absent, [], 4)


def test_motif_accueil_reserve_aux_mairies():
    assert "audit offert" in load_campaign("mairies", ROOT / "campaigns").motif_accueil
    assert load_campaign("ehpad", ROOT / "campaigns").motif_accueil == ""


@pytest.mark.parametrize("campagne, dites", [("mairies", 1), ("ehpad", 0)])
async def test_l_agent_dit_le_motif_puis_laisse_claude_repondre(monkeypatch, campagne, dites):
    from types import SimpleNamespace

    pytest.importorskip("livekit.agents")  # présent dans l'image du worker, pas sur le poste
    from avp.agent import agents

    dit, consignes = [], []
    ud = CallUserData.__new__(CallUserData)
    camp = load_campaign(campagne, ROOT / "campaigns")
    ud.__dict__.update(
        campaign=camp, settings=SimpleNamespace(acquiescements=False), hangup_requested=False, closing=False,
        state=SimpleNamespace(decision_maker_reached=False), user_turns=1, reception_pitch_done=False,
    )
    session = SimpleNamespace(history=SimpleNamespace(items=[]), say=lambda t, **k: dit.append(t))
    monkeypatch.setattr(agents._BaseProspectAgent, "session", property(lambda self: session))
    agent = agents._BaseProspectAgent.__new__(agents._BaseProspectAgent)
    agent._ud = ud
    ctx = SimpleNamespace(add_message=lambda role, content: consignes.append(content))
    for _ in range(2):
        await agent.on_user_turn_completed(ctx, SimpleNamespace(text_content="Il n'est pas là aujourd'hui."))
    assert dit == [camp.motif_accueil.strip()] * dites and len(consignes) == dites
