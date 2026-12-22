"""Paramètres de l'application, lus depuis l'environnement et le fichier `.env`.

Toutes les briques (worker, orchestrateur, CLI) passent par `get_settings()`.
Aucune clé ne doit être écrite en dur ailleurs.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env",), env_file_encoding="utf-8", extra="ignore", case_sensitive=False,
        env_ignore_empty=True,  # une variable vide (ex. TTS_SPEED=) garde sa valeur par défaut
    )

    # --- Chemins ---------------------------------------------------------------
    data_dir: Path = Field(default=PROJECT_ROOT / "data", description="Base SQLite, transcriptions, rapports")
    campaigns_dir: Path = Field(default=PROJECT_ROOT / "campaigns")
    prompts_dir: Path = Field(default=PROJECT_ROOT / "prompts")
    simulations_dir: Path = Field(default=PROJECT_ROOT / "simulations", description="Scénarios de `avp simulation`")

    # --- LiveKit (auto-hébergé) -----------------------------------------------
    livekit_url: str = "ws://127.0.0.1:7880"
    livekit_api_key: str = "devkey"
    livekit_api_secret: str = "change-me-secret-de-32-caracteres-min"
    agent_name: str = "avp-prospection"

    # --- Trunk SIP sortant (LiveKit → XiVO) -------------------------------------
    sip_outbound_trunk_id: str = Field(default="", description="ID ST_xxx créé par `avp trunk create`")
    xivo_sip_address: str = Field(default="", description="IP ou FQDN du XiVO, ex. 10.0.0.10 ou xivo.opteolink.fr")
    xivo_sip_transport: Literal["udp", "tcp"] = "udp"
    sip_caller_number: str = Field(default="", description="Numéro présenté (E.164), ex. +33587140500")
    sip_trunk_username: str = ""
    sip_trunk_password: str = ""

    # --- Transfert vers un humain ---------------------------------------------
    transfer_target: str = Field(
        default="", description="URI SIP ou tel: de JB pour le transfert à chaud, ex. sip:1001@10.0.0.10"
    )

    # --- IA ------------------------------------------------------------------
    anthropic_api_key: str = ""
    llm_realtime_model: str = "claude-haiku-4-5-20251001"
    # Claude Haiku 5.5 et suivants uniquement (ignorés sur Haiku 4.5) : réflexion et effort.
    llm_realtime_thinking: Literal["disabled", "adaptive"] = "disabled"
    llm_realtime_effort: Literal["low", "medium", "high"] = "low"
    llm_analysis_model: str = "claude-sonnet-5-6"
    # Sonnet 5.6 réfléchit par défaut en `medium` (Sonnet 5.5 : `high`) : on garde `high` pour l'analyse.
    llm_analysis_effort: Literal["low", "medium", "high", "xhigh", "max"] = "high"
    stt_provider: Literal["deepgram", "cartesia"] = "deepgram"
    deepgram_api_key: str = ""
    stt_model: str = Field(default="nova-3", description="Deepgram : nova-3 ; Cartesia : ink-whisper")
    stt_language: str = "fr"
    tts_provider: Literal["cartesia", "elevenlabs"] = "cartesia"
    cartesia_api_key: str = ""
    cartesia_model: str = "sonic-3"
    cartesia_voice_id: str = ""
    tts_speed: float | None = Field(
        default=None, ge=0.6, le=2.0, description="Débit de la voix (Cartesia sonic-3) : 1.0 normal, 0.9 posé, >1.05 vite trop rapide"
    )
    tts_emotion: str = Field(
        default="",
        description="Émotion de la voix (Cartesia sonic-3.x) : content, calm, neutral… ; vide = déduite du texte",
    )
    elevenlabs_api_key: str = ""
    elevenlabs_model: str = "eleven_flash_v2_5"
    elevenlabs_voice_id: str = ""

    # --- Axonaut --------------------------------------------------------------
    axonaut_api_key: str = ""
    axonaut_base_url: str = "https://axonaut.com/api/v2"
    axonaut_user_email: str = Field(default="jbmarin@opteolink.fr", description="Responsable des opportunités")

    # --- Google Agenda + Gmail (RDV, disponibilités, emails de confirmation) ---------
    google_client_id: str = Field(default="", description="Client OAuth « Application de bureau » (Google Cloud)")
    google_client_secret: str = ""
    google_calendar_id: str = Field(default="primary", description="Agenda où poser les RDV")
    google_oauth_port: int = Field(default=8765, description="Port local de `avp google auth`")
    rdv_confirm_email: str = Field(default="", description="Destinataire des demandes de confirmation (défaut : AXONAUT_USER_EMAIL)")

    # --- Garde-fous d'appel ----------------------------------------------------
    timezone: str = "Europe/Paris"
    max_call_duration_s: int = 360
    ring_timeout_s: int = 40
    silence_timeout_s: int = 20
    # Le XiVO joue au décroché un message annonçant l'enregistrement : la phrase d'ouverture n'en parle
    # plus. À passer à false si ce message est retiré du XiVO (l'agent l'annonce alors lui-même).
    annonce_enregistrement_par_xivo: bool = True
    # Court « D'accord. » dit dès la fin de la phrase du prospect, pendant que Claude prépare la suite.
    acquiescements: bool = True
    max_concurrent_calls: int = 2
    amd_silence_s: float = Field(default=2.5, description="Silence au décroché avant de dire « Allô ? » (s)")
    presence_wait_s: float = Field(default=4.0, description="Attente d'une réponse après chaque « Allô ? » (s)")
    endpointing_min_delay: float = Field(
        default=0.3, ge=0.1, le=2.0, description="Délai mini après la fin de parole avant que l'agent réponde (s)"
    )
    endpointing_max_delay: float = Field(
        default=2.0, ge=0.5, le=6.0, description="Délai maxi si la phrase semble inachevée (s)"
    )
    # Pendant une dictée (email, épellation) : on attend plus longtemps avant de considérer que la
    # personne a fini, sinon ses pauses entre deux lettres la font couper (test du 20/10).
    endpointing_dictee_min_delay: float = Field(default=1.2, ge=0.3, le=4.0)
    endpointing_dictee_max_delay: float = Field(default=3.5, ge=1.0, le=8.0)
    dry_run: bool = Field(default=False, description="Si vrai : aucun appel réel, aucune écriture Axonaut")

    # --- Chemins dérivés ---------------------------------------------------------
    @property
    def db_path(self) -> Path:
        return self.data_dir / "avp.db"

    @property
    def transcripts_dir(self) -> Path:
        return self.data_dir / "transcripts"

    @property
    def reports_dir(self) -> Path:
        return self.data_dir / "reports"

    @property
    def google_token_file(self) -> Path:
        return self.data_dir / "google-token.json"

    @property
    def google_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret and self.google_token_file.exists())

    @property
    def confirm_email(self) -> str:
        return self.rdv_confirm_email or self.axonaut_user_email

    def ensure_dirs(self) -> None:
        for p in (self.data_dir, self.transcripts_dir, self.reports_dir):
            p.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
