"""Campagne mairies : scénarios, et réplique immédiate quand le maire ou la secrétaire de mairie décroche."""

from pathlib import Path

import pytest

from avp.agent.logic import is_self_identification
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
