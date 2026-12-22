"""Post-appel : analyse de la transcription par Claude Sonnet puis synchronisation Axonaut.

Chaîne : `process_pending` → `process_call` → `analyze_call` (LLM) → `sync_axonaut` (CRM).

- L'analyse passe par un outil dont le schéma d'entrée est celui de `CallAnalysis` : la sortie est
  donc du JSON structuré, validé par Pydantic (un réessai si invalide ou si l'outil n'est pas appelé).
  `tool_choice` reste en `auto` : Sonnet 5.5 et 5.6 refusent l'outil forcé (`tool`/`any`, erreur 400) ;
  c'est le prompt système qui exige l'appel de l'outil.
- Aucune dépendance LiveKit ; `anthropic` n'est importé que si aucun client n'est injecté.
- La synchronisation Axonaut n'est **jamais** rejouée automatiquement (pour éviter les doublons
  d'événements) : en cas d'erreur partielle, `calls.axonaut_synced=0` et `calls.error` décrit le problème.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from . import db
from .axonaut import AxonautClient, AxonautError
from .campaigns import CampaignNotFound, load_campaign
from .config import Settings, get_settings
from .models import (
    AnalysisStatus,
    AxonautMapping,
    CallAnalysis,
    CallOutcome,
    CallRecordFile,
    CallState,
    Campaign,
    ContactInfo,
    Rdv,
)
from .phone import is_mobile_fr, to_national_fr
from .prompts import format_slot_fr, slot_iso

log = logging.getLogger("avp.postcall")

ANALYSIS_TOOL_NAME = "enregistrer_analyse"
PROMPT_FILE = "analyse_post_appel.md"
# La réflexion (toujours active sur Sonnet 5.6) compte dans cette limite : large marge, sous le seuil
# de 21 333 au-delà duquel le SDK exige le streaming. On ne paie que les tokens réellement produits.
MAX_TOKENS = 16000

OUTCOME_LABELS: dict[CallOutcome, str] = {
    CallOutcome.NON_DECROCHE: "non décroché",
    CallOutcome.OCCUPE: "occupé",
    CallOutcome.MAUVAIS_NUMERO: "mauvais numéro",
    CallOutcome.REPONDEUR: "répondeur",
    CallOutcome.SVI: "serveur vocal",
    CallOutcome.BARRAGE: "barrage standard",
    CallOutcome.RAPPEL: "rappel convenu",
    CallOutcome.REFUS: "refus",
    CallOutcome.OPPOSITION: "opposition",
    CallOutcome.NON_QUALIFIE: "hors cible",
    CallOutcome.QUALIFIE: "qualifié",
    CallOutcome.RDV: "RDV pris",
    CallOutcome.TRANSFERT: "transféré",
    CallOutcome.ERREUR: "erreur technique",
}
SCORE_LABELS = {"chaud": "chaud", "tiede": "tiède", "froid": "froid"}

# Issues sans échange : rien n'est écrit dans Axonaut.
_NO_SYNC_OUTCOMES = {
    CallOutcome.NON_DECROCHE,
    CallOutcome.OCCUPE,
    CallOutcome.REPONDEUR,
    CallOutcome.SVI,
    CallOutcome.ERREUR,
}
# Issues pour lesquelles on ne crée jamais d'opportunité.
_NO_OPPORTUNITY_OUTCOMES = {CallOutcome.OPPOSITION, CallOutcome.MAUVAIS_NUMERO}


class AnalysisError(RuntimeError):
    """L'analyse LLM n'a pas produit de résultat exploitable."""


# ---------------------------------------------------------------------------
# Mapping Axonaut (logique pure)
# ---------------------------------------------------------------------------


def target_step(outcome: CallOutcome, analysis: CallAnalysis | None, mapping: AxonautMapping) -> str | None:
    """Étape Axonaut cible : d'abord selon l'issue, sinon selon le score ; None si rien n'est mappé."""
    step = mapping.etapes.get(outcome.value)
    if step:
        return step
    if analysis is not None:
        step = mapping.etapes.get(analysis.score)
        if step:
            return step
    return None


# ---------------------------------------------------------------------------
# Construction des messages pour le LLM
# ---------------------------------------------------------------------------


def _tz(settings: Settings) -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def _local(dt: datetime | None, tz: ZoneInfo) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(tz)


def _fmt_dt(dt: datetime | None, tz: ZoneInfo) -> str:
    loc = _local(dt, tz)
    return loc.strftime("%d/%m/%Y %H:%M") if loc else "inconnue"


def outcome_of(record: CallRecordFile) -> CallOutcome:
    return record.state.outcome or CallOutcome.ERREUR


def call_duration_s(record: CallRecordFile) -> float | None:
    start = record.answered_at or record.started_at
    if start and record.ended_at:
        return max(0.0, (record.ended_at - start).total_seconds())
    return None


def format_transcript(record: CallRecordFile, tz: ZoneInfo) -> str:
    """Transcription lisible : `[hh:mm:ss] Agent (accueil) : …` / `Prospect : …`."""
    lines: list[str] = []
    for turn in record.transcript:
        stamp = ""
        loc = _local(turn.ts, tz)
        if loc:
            stamp = f"[{loc.strftime('%H:%M:%S')}] "
        if turn.role == "agent":
            who = f"Agent IA ({turn.agent})" if turn.agent else "Agent IA"
        elif turn.role == "prospect":
            who = "Prospect"
        else:
            who = "Système"
        text = " ".join(turn.text.split())
        if text:
            lines.append(f"{stamp}{who} : {text}")
    return "\n".join(lines) if lines else "(transcription vide)"


def build_system_prompt(campaign: Campaign, settings: Settings) -> str:
    """Prompt système : prompts/analyse_post_appel.md + contexte de la campagne."""
    path = Path(settings.prompts_dir) / PROMPT_FILE
    base = path.read_text(encoding="utf-8").strip() if path.exists() else _FALLBACK_PROMPT
    parts = [base, "", f"# Campagne : {campaign.nom} (`{campaign.id}`)", f"Objectif de l'appel : {campaign.objectif}"]
    cible = campaign.cible.interlocuteur
    if campaign.cible.alternatives:
        cible += f" (ou : {', '.join(campaign.cible.alternatives)})"
    parts.append(f"Interlocuteur cible : {cible}")
    parts.append(f"Offre : {campaign.offre.resume}")
    if campaign.scoring:
        parts.append("\n## Critères de score propres à la campagne")
        for key in ("chaud", "tiede", "froid"):
            if key in campaign.scoring:
                parts.append(f"- **{SCORE_LABELS[key]}** : {campaign.scoring[key]}")  # type: ignore[index]
    if campaign.qualification:
        parts.append("\n## Questions de qualification (id : question — but)")
        for q in campaign.qualification:
            flag = " [obligatoire]" if q.obligatoire else ""
            but = f" — {q.but}" if q.but else ""
            parts.append(f"- `{q.id}` : {q.question}{but}{flag}")
    if campaign.objections:
        parts.append("\n## Objections attendues et réponses prévues au script")
        for o in campaign.objections:
            parts.append(f"- « {o.objection} » → {o.reponse}")
    parts.append(
        f"\nRends ton analyse **uniquement** en appelant l'outil `{ANALYSIS_TOOL_NAME}`, en français."
    )
    return "\n".join(parts)


def build_user_message(record: CallRecordFile, settings: Settings) -> str:
    tz = _tz(settings)
    p = record.metadata.prospect
    dur = call_duration_s(record)
    fiche = [
        f"- Établissement : {p.name}",
        f"- Ville : {p.city or 'inconnue'}",
        f"- Contact connu : {p.contact_name or 'aucun'}{f' ({p.contact_role})' if p.contact_role else ''}",
        f"- Tentative n° : {record.metadata.attempt}",
    ]
    if p.notes:
        fiche.append(f"- Notes / historique : {p.notes}")
    state_json = record.state.model_dump_json(indent=2)
    return "\n".join(
        [
            "# Appel à analyser",
            f"Date de l'appel ({settings.timezone}) : {_fmt_dt(record.started_at or record.answered_at, tz)}",
            f"Durée de conversation : {round(dur) if dur is not None else 'inconnue'} s",
            f"Issue enregistrée par l'agent : {outcome_of(record).value}",
            "",
            "## Fiche prospect",
            *fiche,
            "",
            "## Créneaux de rendez-vous proposables pendant l'appel (valeur iso à recopier pour `rdv.start`)",
            *([f"- {format_slot_fr(x, settings.timezone)} — iso {slot_iso(x, settings.timezone)}"
               for x in sorted(record.metadata.rdv_slots)] or ["- aucun"]),
            "",
            "## État enregistré par les outils de l'agent (CallState)",
            "```json",
            state_json,
            "```",
            "",
            "## Transcription",
            format_transcript(record, tz),
        ]
    )


def analysis_tool() -> dict[str, Any]:
    return {
        "name": ANALYSIS_TOOL_NAME,
        "description": "Enregistre l'analyse structurée de l'appel de prospection (score, résumé, objections…).",
        "input_schema": CallAnalysis.model_json_schema(),
    }


# ---------------------------------------------------------------------------
# Appel LLM
# ---------------------------------------------------------------------------


def _get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _find_tool_use(response: Any) -> Any | None:
    for block in _get(response, "content", None) or []:
        if _get(block, "type") == "tool_use" and _get(block, "name") == ANALYSIS_TOOL_NAME:
            return block
    return None


def _make_anthropic_client(settings: Settings) -> Any:
    try:
        import anthropic  # import paresseux : non requis pour les tests
    except ImportError as exc:  # pragma: no cover - dépend de l'installation
        raise AnalysisError("paquet `anthropic` non installé (pip install anthropic)") from exc
    if not settings.anthropic_api_key:
        raise AnalysisError("ANTHROPIC_API_KEY absente du .env")
    return anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)


def _postprocess(analysis: CallAnalysis, record: CallRecordFile, tz: ZoneInfo) -> CallAnalysis:
    """Ajustements déterministes : fuseau de date_relance, cohérence avec l'état des outils."""
    updates: dict[str, Any] = {}
    if analysis.date_relance is not None and analysis.date_relance.tzinfo is None:
        updates["date_relance"] = analysis.date_relance.replace(tzinfo=tz)
    if analysis.rdv is not None and analysis.rdv.start.tzinfo is None:
        updates["rdv"] = analysis.rdv.model_copy(update={"start": analysis.rdv.start.replace(tzinfo=tz)})
    if analysis.rappel and analysis.rappel.when is not None and analysis.rappel.when.tzinfo is None:
        updates["rappel"] = analysis.rappel.model_copy(update={"when": analysis.rappel.when.replace(tzinfo=tz)})
    # Le RDV confirmé par l'outil fait foi.
    if record.state.rdv is not None and outcome_of(record) is CallOutcome.RDV and not analysis.rdv_confirme:
        updates["rdv_confirme"] = True
    return analysis.model_copy(update=updates) if updates else analysis


def name_email_mismatch(name: str, email: str) -> str:
    """Signale un email qui ressemble au nom de la personne sans lui correspondre (« Hamelin » et
    « jl.amelin@… », test du 20/10) : probable erreur de dictée. Chaîne vide si rien à signaler.

    Un email sans rapport avec le nom (direction@, accueil@) n'est pas signalé.
    """
    import difflib
    import re
    import unicodedata

    def norm(s: str) -> str:
        s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
        return re.sub(r"[^a-z]", "", s)

    local = (email or "").split("@")[0].lower()
    tokens = [norm(t) for t in re.split(r"[._\-+]", local) if len(norm(t)) >= 3]
    for part in (norm(w) for w in (name or "").split()):
        if len(part) < 4 or any(part in t for t in tokens):
            continue
        for t in tokens:
            if difflib.SequenceMatcher(None, part, t).ratio() >= 0.75:
                return f"le nom « {part} » et l'email « {local} » ne concordent pas"
    return ""


def apply_analysis(
    state: CallState,
    analysis: CallAnalysis,
    *,
    campaign: Campaign | None = None,
    slots: Sequence[datetime] = (),
    timezone: str = "Europe/Paris",
) -> list[str]:
    """Reporte dans l'état d'appel ce que l'analyse a extrait de la transcription.

    Pendant l'appel, l'agent ne note plus rien (outils retirés : latence et oublis) ; contacts,
    rappel, réponses et rendez-vous viennent donc de Sonnet. Ce qui a déjà été enregistré par un
    outil n'est jamais écrasé. Retourne la liste des éléments ajoutés (pour le journal).

    Rendez-vous : le créneau doit être l'un des créneaux proposés (`slots`, à 2 minutes près).
    Sinon, ou sans email valide, il est posé « à confirmer » : Jean-Baptiste valide avant l'invitation.
    """
    from .agent.logic import looks_like_email, merge_contact  # logique pure, sans LiveKit

    added: list[str] = []
    if analysis.rdv is not None and state.rdv is None:
        start = analysis.rdv.start
        aware = [s if s.tzinfo else s.replace(tzinfo=UTC) for s in slots]
        matched = next((s for s in aware if abs((s - start).total_seconds()) <= 120), None)
        email = analysis.rdv.email.strip().lower()
        notes = []
        if matched is None:
            notes.append("créneau absent de la liste proposée : à vérifier")
        if not looks_like_email(email):
            notes.append(f"email à vérifier ({email or 'non donné'})")
            email = ""
        elif mismatch := name_email_mismatch(analysis.rdv.avec or state.contact_name or analysis.interlocuteur, email):
            notes.append(f"email à vérifier : {mismatch}")
        policy = campaign.rdv if campaign else None
        state.rdv = Rdv(
            start=matched or start,
            duree_min=policy.duree_min if policy else 30,
            mode=policy.mode if policy else "",
            avec=analysis.rdv.avec or state.contact_name or analysis.interlocuteur,
            email=email,
            notes=" ; ".join(notes),
            a_confirmer=bool(notes) or bool(policy and policy.needs_confirmation(matched or start, timezone)),
        )
        if email and not state.contact_email:
            state.contact_email = email
        # Un RDV accepté prime sur l'issue déduite en fin d'appel (« refus » quand le décideur a été
        # joint sans terminer_appel : test du 20/10), sauf opposition ou transfert.
        if state.outcome not in (CallOutcome.OPPOSITION, CallOutcome.TRANSFERT):
            state.outcome = CallOutcome.RDV
        added.append("rdv" + (" à confirmer" if state.rdv.a_confirmer else ""))
    for c in analysis.contacts:
        if c.nom or c.prenom or c.email or c.telephone:
            merge_contact(state, c)
            added.append(f"contact {c.nom_complet or c.fonction or '?'}")
    if analysis.rappel is not None and state.callback is None:
        state.callback = analysis.rappel
        added.append("rappel")
    for qid, ans in analysis.reponses.items():
        if ans and qid not in state.answers:
            state.answers[qid] = ans
            added.append(f"réponse {qid}")
    if analysis.opposition and not state.optout:
        # Le prospect a dit « ne m'appelez plus » puis a raccroché avant que l'agent l'enregistre.
        state.optout = True
        state.optout_reason = state.optout_reason or "demande relevée dans la transcription"
        state.outcome = CallOutcome.OPPOSITION
        added.append("opposition")
    if analysis.decideur_joint and not state.decision_maker_reached:
        state.decision_maker_reached = True
        added.append("décideur joint")
    # « barrage » est l'issue par défaut quand l'agent n'a pas conclu (le prospect a raccroché) :
    # fausse si le décideur a été joint.
    if state.decision_maker_reached and state.outcome in (None, CallOutcome.BARRAGE):
        state.outcome = CallOutcome.QUALIFIE if analysis.score in ("chaud", "tiede") else CallOutcome.REFUS
        added.append(f"issue {state.outcome.value}")
    if not state.contact_name and analysis.interlocuteur:
        state.contact_name = analysis.interlocuteur
    if not state.contact_role and analysis.fonction:
        state.contact_role = analysis.fonction
    # Issue par défaut (« barrage ») alors qu'un rappel a été convenu : c'est un rappel.
    if state.callback is not None and state.outcome in (None, CallOutcome.BARRAGE):
        state.outcome = CallOutcome.RAPPEL
        added.append("issue rappel")
    return added


async def analyze_call(
    record: CallRecordFile, campaign: Campaign, *, client: Any = None, settings: Settings | None = None
) -> CallAnalysis:
    """Analyse un appel avec Claude (modèle `settings.llm_analysis_model`) et renvoie un `CallAnalysis`.

    `client` : objet compatible `anthropic.AsyncAnthropic` (`await client.messages.create(...)`).
    Lève `AnalysisError` si deux tentatives ne donnent pas de résultat valide.
    """
    settings = settings or get_settings()
    owns_client = client is None
    if client is None:
        client = _make_anthropic_client(settings)
    tz = _tz(settings)
    system = build_system_prompt(campaign, settings)
    tool = analysis_tool()
    messages: list[dict[str, Any]] = [{"role": "user", "content": build_user_message(record, settings)}]
    last_error = ""
    try:
        for attempt in (1, 2):
            response = await client.messages.create(
                model=settings.llm_analysis_model,
                max_tokens=MAX_TOKENS,
                system=system,
                tools=[tool],
                tool_choice={"type": "auto"},  # outil forcé refusé par Sonnet 5.5 et 5.6 (400)
                output_config={"effort": settings.llm_analysis_effort},
                messages=messages,
            )
            block = _find_tool_use(response)
            if block is None:
                last_error = "aucun appel à l'outil d'analyse dans la réponse"
                log.warning("analyse %s (essai %d) : %s", record.metadata.call_id, attempt, last_error)
                messages = [
                    *messages[:1],
                    {"role": "assistant", "content": "(réponse sans appel d'outil)"},
                    {"role": "user", "content": f"Appelle obligatoirement l'outil `{ANALYSIS_TOOL_NAME}`."},
                ]
                continue
            raw_input = _get(block, "input", {})
            if isinstance(raw_input, str):  # robustesse : certains clients renvoient une chaîne JSON
                try:
                    raw_input = json.loads(raw_input)
                except ValueError:
                    pass
            try:
                analysis = CallAnalysis.model_validate(raw_input)
            except ValidationError as exc:
                last_error = f"sortie invalide : {exc}"
                log.warning("analyse %s (essai %d) : %s", record.metadata.call_id, attempt, last_error)
                tool_id = _get(block, "id", "toolu_analyse")
                messages = [
                    *messages[:1],
                    {
                        "role": "assistant",
                        "content": [
                            {"type": "tool_use", "id": tool_id, "name": ANALYSIS_TOOL_NAME, "input": raw_input}
                        ],
                    },
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": tool_id,
                                "is_error": True,
                                "content": (
                                    "Ces données ne respectent pas le schéma. Corrige et rappelle l'outil.\n"
                                    f"Erreurs : {exc.errors(include_url=False)}"
                                ),
                            }
                        ],
                    },
                ]
                continue
            return _postprocess(analysis, record, tz)
    finally:
        if owns_client and hasattr(client, "close"):
            try:
                await client.close()
            except Exception:  # noqa: BLE001 - fermeture best-effort
                pass
    raise AnalysisError(f"analyse impossible après 2 essais : {last_error}")


# ---------------------------------------------------------------------------
# Synchronisation Axonaut
# ---------------------------------------------------------------------------


def _id(resp: Any) -> Any:
    return resp.get("id") if isinstance(resp, dict) else None


def _event_title(outcome: CallOutcome, analysis: CallAnalysis | None) -> str:
    score = SCORE_LABELS.get(analysis.score, analysis.score) if analysis else "non analysé"
    if analysis:
        score = f"{score} ({analysis.score_num}/100)"
    return f"Appel IA — {OUTCOME_LABELS.get(outcome, outcome.value)} — {score}"


def _contact_line(c: ContactInfo) -> str:
    """« Mme Martin Claire (directrice) — 06 12 34 56 78 — c.martin@… — dispo : mardi matin »."""
    head = c.nom_complet or "(nom non donné)"
    if c.fonction:
        head += f" ({c.fonction})"
    parts = [head]
    if c.telephone:
        parts.append(to_national_fr(c.telephone))
    if c.email:
        parts.append(c.email)
    if c.disponibilites:
        parts.append(f"dispo : {c.disponibilites}")
    if c.notes:
        parts.append(c.notes)
    return " — ".join(parts)


async def _sync_contacts(axonaut: AxonautClient, company_id: int, contacts: list[ContactInfo]) -> list[Any]:
    """Crée dans Axonaut les contacts nommés (ou avec email) qui n'existent pas encore sur la société."""
    wanted = [c for c in contacts if c.nom or c.email]
    if not wanted:
        return []
    existing: list[dict] = []
    if hasattr(axonaut, "list_company_employees"):
        existing = await axonaut.list_company_employees(company_id)
    known_emails = {str(e.get("email") or "").lower() for e in existing} - {""}
    known_names = {str(e.get("lastname") or "").lower() for e in existing} - {""}
    ids: list[Any] = []
    for c in wanted:
        if (c.email and c.email.lower() in known_emails) or (c.nom and c.nom.lower() in known_names):
            continue
        mobile = c.telephone if c.telephone and is_mobile_fr(c.telephone) else ""
        fixe = c.telephone if c.telephone and not mobile else ""
        resp = await axonaut.create_employee(
            company_id=company_id, firstname=c.prenom, lastname=c.nom or c.fonction, email=c.email,
            phone_number=to_national_fr(fixe) if fixe else "",
            cellphone_number=to_national_fr(mobile) if mobile else "", job=c.fonction,
        )
        ids.append(_id(resp))
    return ids


def _event_content(
    record: CallRecordFile, analysis: CallAnalysis | None, campaign: Campaign, tz: ZoneInfo, transcript_path: str
) -> str:
    st = record.state
    lines: list[str] = []
    if analysis:
        lines += [f"Résumé : {analysis.resume}", ""]
    contact = analysis.interlocuteur if analysis and analysis.interlocuteur else st.contact_name
    fonction = analysis.fonction if analysis and analysis.fonction else st.contact_role
    if contact or fonction:
        lines.append(f"Interlocuteur : {contact}{f' ({fonction})' if fonction else ''}")
    if st.contact_email:
        lines.append(f"Email : {st.contact_email}")
    if st.contacts:
        lines += ["", "Contacts recueillis :"]
        lines += [f"- {_contact_line(c)}" for c in st.contacts]
    if analysis:
        for label, val in (
            ("Besoin", analysis.besoin),
            ("Équipement actuel", analysis.equipement_actuel),
            ("Prestataire actuel", analysis.prestataire_actuel),
            ("Échéance contrat", analysis.echeance_contrat),
        ):
            if val:
                lines.append(f"{label} : {val}")
    if st.answers:
        questions = {q.id: q.question for q in campaign.qualification}
        lines += ["", "Réponses de qualification :"]
        for qid, ans in st.answers.items():
            lines.append(f"- {questions.get(qid, qid)} → {ans}")
    if analysis and analysis.objections:
        lines += ["", "Objections :", *[f"- {o}" for o in analysis.objections]]
    if analysis and analysis.points_cles:
        lines += ["", "Points clés :", *[f"- {p}" for p in analysis.points_cles]]
    lines.append("")
    if analysis and analysis.prochaine_action:
        lines.append(f"Prochaine action : {analysis.prochaine_action}")
    if analysis and analysis.date_relance:
        lines.append(f"Date de relance : {_fmt_dt(analysis.date_relance, tz)}")
    if st.rdv:
        lines.append(
            f"RDV : {_fmt_dt(st.rdv.start, tz)} ({st.rdv.duree_min} min"
            f"{', ' + st.rdv.mode if st.rdv.mode else ''}){f' avec {st.rdv.avec}' if st.rdv.avec else ''}"
        )
    if st.callback:
        when = _fmt_dt(st.callback.when, tz) if st.callback.when else "date non fixée"
        lines.append(f"Rappel : {when}{f' — demander {st.callback.ask_for}' if st.callback.ask_for else ''}")
    if st.optout:
        lines.append(f"Opposition au démarchage{f' : {st.optout_reason}' if st.optout_reason else ''}")
    lines += [
        "",
        f"Campagne : {campaign.nom} — tentative {record.metadata.attempt} — appel {record.metadata.call_id}",
        f"Transcription locale : {transcript_path}",
    ]
    if record.transcript:
        lines += ["", "Transcription :", crm_transcript(record, tz)]
    return "\n".join(lines).strip()


CRM_TRANSCRIPT_MAX_CHARS = 12000


def crm_transcript(record: CallRecordFile, tz: ZoneInfo) -> str:
    """Transcription pour le CRM : une ligne par réplique, « Sarah » / « Prospect »."""
    lines = []
    for turn in record.transcript:
        text = " ".join(turn.text.split())
        if not text or turn.role not in ("agent", "prospect"):
            continue
        loc = _local(turn.ts, tz)
        stamp = f"[{loc.strftime('%H:%M')}] " if loc else ""
        lines.append(f"{stamp}{'Sarah' if turn.role == 'agent' else 'Prospect'} : {text}")
    out = "\n".join(lines)
    return out if len(out) <= CRM_TRANSCRIPT_MAX_CHARS else out[:CRM_TRANSCRIPT_MAX_CHARS] + "\n[…] (suite dans la transcription locale)"


def to_axonaut_html(text: str) -> str:
    """Axonaut affiche le contenu des événements en HTML : retours à la ligne en <br>, texte échappé."""
    import html

    return html.escape(text, quote=False).replace("\n", "<br>")


def confirmation_email_html(record: CallRecordFile, tz: ZoneInfo) -> str:
    """Email de confirmation de RDV envoyé au client depuis Axonaut, au nom de Jean-Baptiste."""
    from .prompts import HUMAN_NAME, format_slot_fr

    st, p = record.state, record.metadata.prospect
    rdv = st.rdv
    assert rdv is not None
    who = rdv.avec or st.contact_name
    lieu = f"dans votre établissement{f' à {p.city}' if p.city else ''}"
    text = (
        f"Bonjour{f' {who}' if who else ''},\n\n"
        f"Suite à votre échange avec Sarah, l'assistante virtuelle d'OpteoLink, je vous confirme notre "
        f"rendez-vous le {format_slot_fr(rdv.start, str(tz))}, {lieu}, pour l'audit gratuit et sans engagement "
        f"de vos télécoms (environ {rdv.duree_min} minutes).\n\n"
        "Si ce créneau ne vous convient plus, il vous suffit de répondre à ce message.\n\n"
        f"À très bientôt,\n{HUMAN_NAME}\nOpteoLink"
    )
    return to_axonaut_html(text)


async def _axonaut_rdv(
    axonaut: AxonautClient, record: CallRecordFile, analysis: CallAnalysis | None, campaign: Campaign,
    company_id: int, opp_id: int | None, tz: ZoneInfo, today: date, result: dict[str, Any], fail: Any,
) -> None:
    """RDV pris pendant l'appel → agenda Axonaut (et Google par synchronisation) + confirmation au client.

    RDV « à confirmer » (jour hors plages directes, créneau hors liste, email douteux) : pas d'email
    au client, une tâche pour Jean-Baptiste à la place.
    """
    from .prompts import format_slot_fr

    st, p = record.state, record.metadata.prospect
    rdv = st.rdv
    assert rdv is not None
    when = format_slot_fr(rdv.start, str(tz))
    details = [
        f"Avec : {rdv.avec or st.contact_name or 'à préciser'}",
        f"Email : {rdv.email or 'non relevé'}",
        f"Téléphone de l'établissement : {to_national_fr(p.phone)}",
        f"Lieu : dans l'établissement{f', {p.city}' if p.city else ''}",
        "Objet : audit télécom gratuit et sans engagement",
    ]
    if rdv.notes:
        details.append(f"À vérifier : {rdv.notes}")
    if analysis:
        details += ["", f"Résumé de l'appel : {analysis.resume}"]
    try:
        ev = await axonaut.create_event(
            company_id=company_id,
            title=f"{'[À CONFIRMER] ' if rdv.a_confirmer else ''}RDV audit télécom — {p.name}"[:255],
            content=to_axonaut_html("\n".join(details)),
            date=rdv.start,
            nature=1,
            duration_min=rdv.duree_min,
            opportunity_id=opp_id,
            is_done=False,
        )
        result["rdv_event_id"] = _id(ev)
    except AxonautError as exc:
        fail("rendez-vous dans l'agenda Axonaut", exc)

    async def confirm_task(why: str) -> None:
        try:
            task = await axonaut.create_task(
                title=f"Confirmer le RDV du {when} — {p.name}"[:255],
                company_id=company_id,
                description=f"{why}\nRDV pris par l'agent vocal ; envoyer la confirmation au client une fois validé.",
                due=today,
                priority="haute",
            )
            result["task_ids"].append(_id(task))
        except AxonautError as exc:
            fail("tâche de confirmation du RDV", exc)

    if rdv.a_confirmer or not rdv.email:
        await confirm_task(rdv.notes or "Jour hors des plages de RDV directs : à confirmer avant l'envoi.")
        return
    try:
        employees = await axonaut.list_company_employees(company_id)
        if not any((e.get("email") or "").lower() == rdv.email.lower() for e in employees):
            first, _, last = (rdv.avec or "").partition(" ")
            await axonaut.create_employee(company_id=company_id, firstname=first, lastname=last, email=rdv.email,
                                          job=st.contact_role)
        mail = await axonaut.create_event(
            company_id=company_id,
            title="Confirmation de votre rendez-vous avec OpteoLink",
            content=confirmation_email_html(record, tz),
            date=db.utcnow(),
            nature=2,
            opportunity_id=opp_id,
            is_done=True,
            employee_email=rdv.email,
        )
        result["confirmation_email_id"] = _id(mail)
        await axonaut.send_event(int(_id(mail)))
        result["confirmation_envoyee"] = rdv.email
    except AxonautError as exc:
        fail("email de confirmation du RDV", exc)
        await confirm_task(f"L'email de confirmation n'a pas pu partir ({exc}).")


def _opportunity_comment(outcome: CallOutcome, analysis: CallAnalysis | None, when: datetime, tz: ZoneInfo) -> str:
    loc = _local(when, tz) or when
    head = f"[{loc.strftime('%d/%m/%Y')} appel IA] {OUTCOME_LABELS.get(outcome, outcome.value)}"
    if analysis:
        head += f" — {SCORE_LABELS.get(analysis.score, analysis.score)} {analysis.score_num}/100 — {analysis.resume}"
        if analysis.prochaine_action:
            head += f" Prochaine action : {analysis.prochaine_action}"
    return head


def _date_in_tz(dt: datetime, tz: ZoneInfo) -> date:
    loc = _local(dt, tz)
    assert loc is not None
    return loc.date()


async def sync_axonaut(
    record: CallRecordFile,
    analysis: CallAnalysis | None,
    campaign: Campaign,
    *,
    axonaut: AxonautClient,
    transcript_path: str | Path | None = None,
    settings: Settings | None = None,
) -> dict:
    """Écrit le résultat de l'appel dans Axonaut. Retourne un récapitulatif des ids créés/mis à jour.

    Clés possibles : `skipped`, `event_id`, `opportunity_id`, `opportunity_action` (cree|maj),
    `rdv_event_id`, `optout_event_id`, `contact_ids`, `task_ids`, `erreurs` (liste de messages, vide si tout est passé).
    """
    meta = record.metadata
    if meta.test_mode:
        return {"skipped": "appel de test (test_mode)"}
    if campaign.axonaut is None:
        return {"skipped": "pas de mapping Axonaut dans la campagne"}
    company_id = meta.prospect.axonaut_company_id
    if not company_id:
        return {"skipped": "prospect sans axonaut_company_id"}
    outcome = outcome_of(record)
    if outcome in _NO_SYNC_OUTCOMES:
        return {"skipped": f"aucun échange ({outcome.value})"}

    mapping = campaign.axonaut
    settings = settings or get_settings()
    tz = _tz(settings)
    st = record.state
    p = meta.prospect
    call_date = record.started_at or record.answered_at or db.utcnow()
    dur = call_duration_s(record)
    duration_min = max(1, math.ceil(dur / 60)) if dur is not None else None
    transcript_path = str(transcript_path or settings.transcripts_dir / f"{meta.call_id}.json")
    result: dict[str, Any] = {"task_ids": [], "erreurs": []}

    def fail(what: str, exc: Exception) -> None:
        msg = f"{what} : {exc}"
        log.error("Axonaut, appel %s — %s", meta.call_id, msg)
        result["erreurs"].append(msg)

    # 1) Opportunité (traitée d'abord pour pouvoir y rattacher les événements)
    opp_id: int | None = p.axonaut_opportunity_id
    existing: dict | None = None
    try:
        if opp_id is None and hasattr(axonaut, "find_opportunity"):
            existing = await axonaut.find_opportunity(company_id, mapping.pipe)
            if existing and existing.get("id"):
                opp_id = int(existing["id"])
    except AxonautError as exc:
        fail("recherche d'opportunité", exc)

    step = target_step(outcome, analysis, mapping)
    probability = float(analysis.score_num) if analysis else None
    comment_line = _opportunity_comment(outcome, analysis, call_date, tz)
    try:
        if opp_id is not None:
            # PATCH `comments` remplace le commentaire existant : on préfixe l'historique lu au préalable,
            # et on n'écrit pas de commentaire si on n'a pas pu le relire.
            comments: str | None = None
            old: Any = existing.get("comments") if existing else None
            if existing is None and hasattr(axonaut, "get_opportunity"):
                try:
                    old = (await axonaut.get_opportunity(opp_id)).get("comments")
                    existing = {}
                except AxonautError as exc:
                    log.warning("lecture de l'opportunité %s impossible : %s", opp_id, exc)
            if existing is not None:
                comments = f"{comment_line}\n{old}".strip() if old else comment_line
            if step or probability is not None or comments:
                await axonaut.update_opportunity(opp_id, step_name=step, probability=probability, comments=comments)
                result["opportunity_action"] = "maj"
            result["opportunity_id"] = opp_id
        elif outcome not in _NO_OPPORTUNITY_OUTCOMES:
            created = await axonaut.create_opportunity(
                company_id=company_id,
                pipe_name=mapping.pipe,
                step_name=step or mapping.etape_initiale,
                name=f"{p.name} — {campaign.nom}",
                amount=mapping.montant_defaut,
                probability=probability,
                comments=comment_line,
            )
            new_id = _id(created)
            opp_id = int(new_id) if new_id else None
            result["opportunity_id"] = opp_id
            result["opportunity_action"] = "cree"
    except AxonautError as exc:
        fail("opportunité", exc)

    # 2) Événement « appel »
    try:
        ev = await axonaut.create_event(
            company_id=company_id,
            title=_event_title(outcome, analysis),
            content=to_axonaut_html(_event_content(record, analysis, campaign, tz, transcript_path)),
            date=call_date,
            nature=3,
            duration_min=duration_min,
            opportunity_id=opp_id,
            is_done=True,
        )
        result["event_id"] = _id(ev)
    except AxonautError as exc:
        fail("événement d'appel", exc)

    # 2 bis) Contacts recueillis → fiches contact de la société (pas en cas d'opposition)
    if st.contacts and not st.optout:
        try:
            result["contact_ids"] = await _sync_contacts(axonaut, company_id, st.contacts)
        except AxonautError as exc:
            fail("contacts", exc)

    today = datetime.now(tz).date()

    # 3) Suites : RDV, rappel, relance, opposition
    if outcome is CallOutcome.OPPOSITION or st.optout:
        try:
            ev = await axonaut.create_event(
                company_id=company_id,
                title="Opposition au démarchage",
                content=(
                    f"Demande de ne plus être appelé, exprimée lors de l'appel IA du {_fmt_dt(call_date, tz)}"
                    f"{f' : {st.optout_reason}' if st.optout_reason else ''}.\n"
                    f"Numéro {p.phone} ajouté à la liste d'opposition locale. Ne plus démarcher."
                ),
                date=call_date,
                nature=6,
                is_done=True,
            )
            result["optout_event_id"] = _id(ev)
        except AxonautError as exc:
            fail("événement d'opposition", exc)
        return result

    if st.rdv is not None and (outcome is CallOutcome.RDV or (analysis and analysis.rdv_confirme)):
        if settings.google_enabled:
            # RDV posé dans Google Agenda par avp.agenda.sync_agenda (process_call).
            pass
        else:
            # RDV dans l'agenda Axonaut, synchronisé avec Google Agenda par Axonaut (validé le 20/10).
            await _axonaut_rdv(axonaut, record, analysis, campaign, company_id, opp_id, tz, today, result, fail)

    elif outcome is CallOutcome.RAPPEL or st.callback is not None:
        cb = st.callback
        person = (cb.ask_for if cb and cb.ask_for else "") or st.contact_name or p.contact_name or "le décideur"
        when = (cb.when if cb else None) or (analysis.date_relance if analysis else None)
        if when:
            due = max(today, _date_in_tz(when, tz))
        else:
            due = today + timedelta(days=max(1, campaign.delai_entre_tentatives_h // 24))
        try:
            task = await axonaut.create_task(
                title=f"Rappeler {person} — {p.name}"[:255],
                company_id=company_id,
                description=(
                    f"Rappel convenu lors de l'appel IA du {_fmt_dt(call_date, tz)}"
                    f"{f', le {_fmt_dt(when, tz)}' if when else ' (date non fixée)'}.\n"
                    + (f"Notes : {cb.notes}\n" if cb and cb.notes else "")
                    + "La campagne replanifie l'appel automatiquement ; cette tâche sert au suivi."
                ),
                due=due,
                priority="normale",
            )
            result["task_ids"].append(_id(task))
        except AxonautError as exc:
            fail("tâche de rappel", exc)

    elif outcome in (CallOutcome.QUALIFIE, CallOutcome.TRANSFERT) and analysis and analysis.date_relance:
        try:
            task = await axonaut.create_task(
                title=f"Relancer {p.name}"[:255],
                company_id=company_id,
                description=f"{analysis.prochaine_action or 'Relance commerciale'}\nRésumé : {analysis.resume}",
                due=max(today, _date_in_tz(analysis.date_relance, tz)),
                priority="haute" if analysis.score == "chaud" else "normale",
            )
            result["task_ids"].append(_id(task))
        except AxonautError as exc:
            fail("tâche de relance", exc)

    # 3 bis) Documentation demandée : tâche pour Jean-Baptiste (en plus d'un éventuel rappel)
    if analysis and analysis.documentation_demandee:
        email = analysis.documentation_email or st.contact_email
        try:
            task = await axonaut.create_task(
                title=f"Envoyer la documentation — {p.name}"[:255],
                company_id=company_id,
                description=(
                    f"Documentation demandée lors de l'appel IA du {_fmt_dt(call_date, tz)}"
                    f"{f' par {st.contact_name}' if st.contact_name else ''}.\n"
                    f"Envoyer à : {email or 'email non relevé, voir la transcription'}\n"
                    f"Résumé : {analysis.resume}"
                ),
                due=today + timedelta(days=1),
                priority="normale",
            )
            result["task_ids"].append(_id(task))
        except AxonautError as exc:
            fail("tâche de documentation", exc)

    # 4) Échéance lointaine (fin de contrat, décision dans 1 ou 2 ans) : tâche de relance anticipée
    if analysis and analysis.date_decision and analysis.date_decision > today + timedelta(days=30):
        due = max(today + timedelta(days=7),
                  analysis.date_decision - timedelta(days=mapping.relance_avant_echeance_jours))
        objet = analysis.objet_decision or "échéance"
        try:
            task = await axonaut.create_task(
                title=f"Relance échéance : {objet} — {p.name}"[:255],
                company_id=company_id,
                description=(
                    f"Échéance mentionnée lors de l'appel IA du {_fmt_dt(call_date, tz)} : "
                    f"{objet}, le {analysis.date_decision.strftime('%d/%m/%Y')}.\n"
                    f"Relance prévue {mapping.relance_avant_echeance_jours} jours avant.\n"
                    f"Résumé : {analysis.resume}"
                ),
                due=due,
                priority="normale",
            )
            result["task_ids"].append(_id(task))
            result["echeance"] = analysis.date_decision.isoformat()
        except AxonautError as exc:
            fail("tâche d'échéance", exc)

    return result


# ---------------------------------------------------------------------------
# Traitement d'un appel / de la file
# ---------------------------------------------------------------------------


class _LazyAnthropic:
    """Crée le client Anthropic au premier usage (évite l'import si aucun appel n'est à analyser)."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client: Any = None

    @property
    def messages(self) -> Any:
        if self._client is None:
            self._client = _make_anthropic_client(self._settings)
        return self._client.messages

    async def close(self) -> None:
        if self._client is not None and hasattr(self._client, "close"):
            await self._client.close()


def _load_record(row: dict[str, Any], settings: Settings) -> tuple[CallRecordFile, Path]:
    path = Path(row["transcript_path"]) if row.get("transcript_path") else settings.transcripts_dir / f"{row['id']}.json"
    if not path.is_absolute() and not path.exists():
        candidate = settings.data_dir / path
        if candidate.exists():
            path = candidate
    if not path.exists():
        raise FileNotFoundError(f"transcription introuvable : {path}")
    return CallRecordFile.model_validate_json(path.read_text(encoding="utf-8")), path


def _update_prospect_after_analysis(
    prospect_id: int, record: CallRecordFile, campaign: Campaign, outcome_before: CallOutcome | None,
    settings: Settings, *, new_callback: bool = False,
) -> None:
    """Reporte sur la fiche prospect ce que l'analyse a relevé (l'agent ne note plus rien en direct).

    - décideur recueilli → contact de la fiche : la tentative suivante le demande par son nom ;
    - issue corrigée (rappel, RDV, opposition…) ou rappel daté relevé → statut et date de la prochaine
      tentative recalculés (sans compter de tentative supplémentaire : l'appel l'a déjà comptée).
      « Rappelez-moi demain à 11 h » donnait +48 h quand l'issue était déjà « rappel » (test du 20/10).
    """
    from . import outcomes
    from .agent.logic import contacts_note, pick_decision_contact

    st, tz = record.state, _tz(settings)
    try:
        if st.contacts and not st.optout:
            decider = pick_decision_contact(st.contacts)
            db.enrich_prospect_contact(
                prospect_id,
                contact_name=decider.nom_complet if decider else "",
                contact_role=decider.fonction if decider else "",
                note=contacts_note(st.contacts, datetime.now(tz)),
                db_path=settings.db_path,
            )
        if st.outcome is not None and (st.outcome != outcome_before or new_callback):
            status, next_at = outcomes.next_step(
                st.outcome, campaign, record.metadata.attempt, datetime.now(UTC), st.callback
            )
            db.release_prospect(prospect_id, status, next_at, outcome=st.outcome, increment_attempts=False,
                                db_path=settings.db_path)
    except Exception:  # noqa: BLE001 - la fiche se corrige au prochain appel ; l'analyse reste valable
        log.exception("mise à jour du prospect %s après analyse impossible", prospect_id)


async def process_call(
    call_id: str,
    *,
    llm_client: Any = None,
    axonaut: AxonautClient | None = None,
    settings: Settings | None = None,
) -> CallAnalysis | None:
    """Analyse (si un humain a été joint) puis synchronise Axonaut pour un appel ; met à jour la base.

    Retourne l'analyse, ou None (pas d'humain joint, ou erreur — consignée dans `calls.error`).
    """
    settings = settings or get_settings()
    db_path = settings.db_path
    row = db.get_call(call_id, db_path)
    if row is None:
        raise LookupError(f"appel inconnu : {call_id}")

    try:
        record, path = _load_record(row, settings)
        campaign = load_campaign(row["campaign_id"], settings.campaigns_dir)
    except (FileNotFoundError, CampaignNotFound, ValidationError, ValueError) as exc:
        log.error("post-appel %s : %s", call_id, exc)
        db.update_call(call_id, db_path, analysis_status=AnalysisStatus.ERREUR, error=f"post-appel : {exc}")
        return None

    if record.state.outcome is None and row.get("outcome"):
        try:
            record.state.outcome = CallOutcome(row["outcome"])
        except ValueError:
            pass
    if row.get("test_mode") and not record.metadata.test_mode:
        record.metadata.test_mode = True
    outcome = outcome_of(record)

    analysis: CallAnalysis | None = None
    if outcome.reached_human:
        try:
            analysis = await analyze_call(record, campaign, client=llm_client, settings=settings)
        except Exception as exc:  # noqa: BLE001 - toute erreur LLM est consignée, l'appel reste rejouable
            log.exception("analyse %s en échec", call_id)
            db.update_call(call_id, db_path, analysis_status=AnalysisStatus.ERREUR, error=f"analyse : {exc}")
            return None

    outcome_before, optout_before = record.state.outcome, record.state.optout
    callback_before = record.state.callback
    if analysis:
        added = apply_analysis(record.state, analysis, campaign=campaign, slots=record.metadata.rdv_slots,
                               timezone=settings.timezone)
        if added:
            log.info("post-appel %s : extrait de la transcription : %s", call_id, ", ".join(added))
        if record.state.optout and not optout_before and not record.metadata.test_mode:
            db.add_optout(record.metadata.prospect.phone, record.state.optout_reason, source="analyse",
                          db_path=db_path)
        if added and row.get("prospect_id") and not record.metadata.test_mode:
            _update_prospect_after_analysis(int(row["prospect_id"]), record, campaign, outcome_before, settings,
                                            new_callback=callback_before is None and record.state.callback is not None)

    # Synchronisation Axonaut
    sync: dict[str, Any]
    own_axonaut = False
    client = axonaut
    try:
        if client is None and not record.metadata.test_mode and campaign.axonaut is not None:
            if settings.axonaut_api_key or settings.dry_run:
                client = AxonautClient(
                    api_key=settings.axonaut_api_key,
                    base_url=settings.axonaut_base_url,
                    dry_run=settings.dry_run,
                    user_email=settings.axonaut_user_email,
                    timezone=settings.timezone,
                )
                own_axonaut = True
        if client is None:
            sync = {"skipped": "clé API Axonaut absente" if campaign.axonaut else "pas de mapping Axonaut"}
            if record.metadata.test_mode:
                sync = {"skipped": "appel de test (test_mode)"}
        else:
            sync = await sync_axonaut(
                record, analysis, campaign, axonaut=client, transcript_path=path, settings=settings
            )
    except Exception as exc:  # noqa: BLE001
        log.exception("synchronisation Axonaut %s en échec", call_id)
        sync = {"erreurs": [f"synchronisation Axonaut : {exc}"]}
    finally:
        if own_axonaut and client is not None:
            await client.aclose()

    # Google Agenda : RDV pris pendant l'appel (direct ou à confirmer par JB)
    if record.state.rdv is not None and not record.metadata.test_mode:
        try:
            agenda = await _sync_agenda(record, analysis, campaign, settings)
            sync["agenda"] = agenda
        except Exception as exc:  # noqa: BLE001
            log.exception("agenda %s en échec", call_id)
            sync.setdefault("erreurs", []).append(f"Google Agenda : {exc}")

    errors = sync.get("erreurs") or []
    synced = "skipped" not in sync and not errors and not getattr(client, "dry_run", False)
    fields: dict[str, Any] = {
        "analysis_status": AnalysisStatus.FAIT if analysis else AnalysisStatus.IGNORE,
        "axonaut_synced": synced,
        "error": "; ".join(errors) if errors else None,
    }
    if analysis:
        fields["analysis_json"] = analysis
        fields["score"] = analysis.score
        fields["state_json"] = record.state
        if record.state.outcome is not None and record.state.outcome != outcome_before:
            fields["outcome"] = record.state.outcome.value
    db.update_call(call_id, db_path, **fields)
    if analysis and row.get("prospect_id"):
        db.set_prospect_score(int(row["prospect_id"]), analysis.score, db_path)
    log.info("post-appel %s : issue=%s score=%s axonaut=%s", call_id, outcome_of(record).value,
             analysis.score if analysis else "-", sync)
    return analysis


async def _sync_agenda(record: CallRecordFile, analysis: CallAnalysis | None, campaign: Campaign,
                       settings: Settings) -> dict:
    from .agenda import GoogleClient, sync_agenda

    if not settings.google_enabled:
        return {"skipped": "Google Agenda non configuré (avp google auth)"}
    async with GoogleClient(settings) as g:
        return await sync_agenda(record, analysis, campaign, google=g, settings=settings)


async def process_pending(
    limit: int = 20,
    *,
    llm_client: Any = None,
    axonaut: AxonautClient | None = None,
    settings: Settings | None = None,
) -> dict[str, int]:
    """Traite les appels terminés en attente d'analyse. Retourne {"analyses", "erreurs", "synchro"}."""
    settings = settings or get_settings()
    rows = db.calls_to_analyze(limit, settings.db_path)
    counts = {"analyses": 0, "erreurs": 0, "synchro": 0}
    if not rows:
        return counts
    lazy = _LazyAnthropic(settings) if llm_client is None else None
    try:
        for row in rows:
            try:
                analysis = await process_call(
                    row["id"], llm_client=llm_client or lazy, axonaut=axonaut, settings=settings
                )
            except Exception:  # noqa: BLE001 - un appel en échec ne bloque pas la file
                log.exception("post-appel %s : erreur inattendue", row["id"])
                counts["erreurs"] += 1
                continue
            after = db.get_call(row["id"], settings.db_path) or {}
            if analysis is not None:
                counts["analyses"] += 1
            if after.get("analysis_status") == AnalysisStatus.ERREUR.value or after.get("error"):
                counts["erreurs"] += 1
            if after.get("axonaut_synced"):
                counts["synchro"] += 1
    finally:
        if lazy is not None:
            await lazy.close()
    return counts


_FALLBACK_PROMPT = (
    "Tu es analyste commercial chez OpteoLink. Analyse la transcription d'un appel de prospection "
    "passé par un agent vocal IA et remplis l'outil d'analyse sans rien inventer."
)
