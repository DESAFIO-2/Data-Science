"""Motor modular de áudio (STT e TTS PT-BR) com ElevenLabs + provedores gratuitos.

Prioridades de síntese de voz (TTS):
1. ElevenLabs (`ELEVENLABS_API_KEY`, modelo `eleven_flash_v2_5` PT-BR, Free Tier 10k créditos/mês).
2. Neural online gratuito PT-BR (`edge-tts`, voz `pt-BR-FranciscaNeural`) -> MP3 Base64.
3. Offline nativo macOS (`/usr/bin/say -v Luciana` em formato AAC/M4A) quando disponível.
4. Fallback gratuito (`provider="browser_speech_synthesis"`) via Web Speech API no cliente.

Transcrição (STT) no servidor (com fallback automático em cadeia):
- ElevenLabs Scribe (`ELEVENLABS_API_KEY`, `scribe_v2`) -> Groq Whisper Free
  (`GROQ_API_KEY`, `whisper-large-v3-turbo`) -> Gemini Audio Free (`GEMINI_API_KEY`)
  -> OpenAI Whisper (`OPENAI_API_KEY`).
- Sem chaves configuradas, o cliente Web utiliza reconhecimento gratuito em tempo real
  (`SpeechRecognition` PT-BR) no App Zelo Voz.
"""

from __future__ import annotations

import asyncio
import base64
import importlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import httpx


@dataclass(frozen=True)
class STTResult:
    """Resultado de transcrição de áudio para texto PT-BR."""

    text: str
    provider: str
    language: str = "pt-BR"
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TTSResult:
    """Resultado de síntese de voz (MP3/M4A Base64 ou fallback cliente)."""

    audio_base64: str | None
    mime_type: str
    provider: str
    voice: str
    bytes_count: int = 0
    fallback_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class VoiceEngine:
    """Abstração de STT (áudio -> texto) e TTS (texto -> áudio PT-BR)."""

    ELEVENLABS_BASE_URL = "https://api.elevenlabs.io/v1"
    GROQ_AUDIO_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
    OPENAI_AUDIO_URL = "https://api.openai.com/v1/audio/transcriptions"

    DEFAULT_TTS_VOICE = "pt-BR-FranciscaNeural"
    DEFAULT_TTS_RATE = "+5%"
    DEFAULT_MACOS_VOICE = "Luciana"

    DEFAULT_ELEVENLABS_VOICE_ID = "EXAVITQu4vr4xnSDxMaL"
    DEFAULT_ELEVENLABS_MODEL = "eleven_flash_v2_5"
    DEFAULT_ELEVENLABS_STT_MODEL = "scribe_v2"
    DEFAULT_GROQ_STT_MODEL = "whisper-large-v3-turbo"

    ELEVENLABS_PRESET_VOICES: tuple[dict[str, str], ...] = (
        {
            "id": "elevenlabs:EXAVITQu4vr4xnSDxMaL",
            "voice_id": "EXAVITQu4vr4xnSDxMaL",
            "label": "Sarah (ElevenLabs)",
            "tier": "elevenlabs_free",
        },
        {
            "id": "elevenlabs:XrExE9yKIg1WjnnlVkGX",
            "voice_id": "XrExE9yKIg1WjnnlVkGX",
            "label": "Matilda (ElevenLabs)",
            "tier": "elevenlabs_free",
        },
        {
            "id": "elevenlabs:21m00Tcm4TlvDq8ikWAM",
            "voice_id": "21m00Tcm4TlvDq8ikWAM",
            "label": "Rachel (ElevenLabs)",
            "tier": "elevenlabs_free",
        },
    )

    EDGE_PRESET_VOICES: tuple[dict[str, str], ...] = (
        {
            "id": "pt-BR-FranciscaNeural",
            "voice_id": "pt-BR-FranciscaNeural",
            "label": "Francisca (Grátis)",
            "tier": "free_unlimited",
        },
        {
            "id": "pt-BR-ThalitaMultilingualNeural",
            "voice_id": "pt-BR-ThalitaMultilingualNeural",
            "label": "Thalita (Grátis)",
            "tier": "free_unlimited",
        },
        {
            "id": "pt-BR-AntonioNeural",
            "voice_id": "pt-BR-AntonioNeural",
            "label": "Antonio (Grátis)",
            "tier": "free_unlimited",
        },
    )

    AVAILABLE_PT_BR_VOICES: tuple[str, ...] = (
        "pt-BR-FranciscaNeural",
        "pt-BR-ThalitaMultilingualNeural",
        "pt-BR-AntonioNeural",
        "elevenlabs:EXAVITQu4vr4xnSDxMaL",
        "elevenlabs:XrExE9yKIg1WjnnlVkGX",
        "elevenlabs:21m00Tcm4TlvDq8ikWAM",
    )

    def __init__(
        self,
        tts_voice: str | None = None,
        allow_network_tts: bool | None = None,
        tts_rate: str | None = None,
    ) -> None:
        self._explicit_voice_override = bool(
            (tts_voice or os.environ.get("SUS_CIDADAO_TTS_VOICE", "")).strip()
        )
        self.tts_voice = (
            tts_voice
            or os.environ.get("SUS_CIDADAO_TTS_VOICE", "").strip()
            or self.DEFAULT_TTS_VOICE
        )
        self.tts_rate = (
            tts_rate
            or os.environ.get("SUS_CIDADAO_TTS_RATE", "").strip()
            or self.DEFAULT_TTS_RATE
        )
        if allow_network_tts is None:
            env_flag = os.environ.get("SUS_CIDADAO_ENABLE_EDGE_TTS", "1").strip()
            self.allow_network_tts = env_flag != "0"
        else:
            self.allow_network_tts = allow_network_tts

    @staticmethod
    def _elevenlabs_api_key() -> str:
        return os.environ.get("ELEVENLABS_API_KEY", "").strip()

    @staticmethod
    def _groq_api_key() -> str:
        return os.environ.get("GROQ_API_KEY", "").strip()

    @staticmethod
    def _gemini_api_key() -> str:
        return os.environ.get("GEMINI_API_KEY", "").strip()

    @staticmethod
    def _openai_api_key() -> str:
        return os.environ.get("OPENAI_API_KEY", "").strip()

    @classmethod
    def stt_provider_configured(cls) -> str | None:
        """Retorna o provedor primário de STT de servidor configurado via ambiente."""
        if cls._elevenlabs_api_key():
            return "elevenlabs_scribe"
        if cls._groq_api_key():
            return "groq_whisper"
        if cls._gemini_api_key():
            return "gemini_audio"
        if cls._openai_api_key():
            return "openai_whisper"
        return None

    def voice_capabilities(self) -> dict[str, Any]:
        """Descreve provedores pagos/free-tier e gratuitos disponíveis no servidor."""
        eleven_ok = bool(self._elevenlabs_api_key())
        groq_ok = bool(self._groq_api_key())
        gemini_ok = bool(self._gemini_api_key())
        openai_ok = bool(self._openai_api_key())

        if eleven_ok and self.allow_network_tts:
            tts_default = "elevenlabs"
        elif self.allow_network_tts:
            tts_default = "edge_tts"
        elif shutil.which("say"):
            tts_default = "macos_say"
        else:
            tts_default = "browser_speech_synthesis"

        catalog: list[dict[str, Any]] = []
        for item in self.ELEVENLABS_PRESET_VOICES:
            catalog.append(
                {
                    "id": item["id"],
                    "label": item["label"],
                    "provider": "elevenlabs",
                    "tier": item["tier"],
                    "language": "pt-BR",
                    "available_now": eleven_ok and self.allow_network_tts,
                }
            )
        for item in self.EDGE_PRESET_VOICES:
            catalog.append(
                {
                    "id": item["id"],
                    "label": item["label"],
                    "provider": "edge_tts",
                    "tier": item["tier"],
                    "language": "pt-BR",
                    "available_now": self.allow_network_tts,
                }
            )

        return {
            "elevenlabs_configured": eleven_ok,
            "groq_configured": groq_ok,
            "gemini_configured": gemini_ok,
            "openai_configured": openai_ok,
            "edge_tts_free_enabled": self.allow_network_tts,
            "stt_provider_configured": self.stt_provider_configured(),
            "tts_default_provider": tts_default,
            "elevenlabs_tts_model": os.environ.get(
                "SUS_CIDADAO_ELEVENLABS_MODEL_ID", self.DEFAULT_ELEVENLABS_MODEL
            ),
            "elevenlabs_stt_model": os.environ.get(
                "SUS_CIDADAO_ELEVENLABS_STT_MODEL", self.DEFAULT_ELEVENLABS_STT_MODEL
            ),
            "groq_stt_model": os.environ.get(
                "SUS_CIDADAO_GROQ_STT_MODEL", self.DEFAULT_GROQ_STT_MODEL
            ),
            "voice_catalog": catalog,
        }

    def transcribe_audio(
        self,
        audio_bytes: bytes,
        filename: str = "voice.webm",
        mime_type: str = "audio/webm",
    ) -> STTResult:
        """Transcreve áudio usando cadeia ElevenLabs Scribe -> Groq Free -> Gemini Free -> OpenAI."""
        if not audio_bytes:
            return STTResult(
                text="",
                provider="none",
                error="Arquivo de áudio vazio recebido pelo servidor.",
            )

        attempts: list[tuple[str, Callable[[], STTResult]]] = []
        eleven_key = self._elevenlabs_api_key()
        if eleven_key:
            attempts.append(
                (
                    "elevenlabs_scribe",
                    lambda: self._transcribe_with_elevenlabs(
                        audio_bytes=audio_bytes,
                        filename=filename,
                        mime_type=mime_type,
                        api_key=eleven_key,
                    ),
                )
            )

        groq_key = self._groq_api_key()
        if groq_key:
            attempts.append(
                (
                    "groq_whisper",
                    lambda: self._transcribe_with_groq(
                        audio_bytes=audio_bytes,
                        filename=filename,
                        mime_type=mime_type,
                        api_key=groq_key,
                    ),
                )
            )

        gemini_key = self._gemini_api_key()
        if gemini_key:
            attempts.append(
                (
                    "gemini_audio",
                    lambda: self._transcribe_with_gemini(
                        audio_bytes=audio_bytes,
                        mime_type=mime_type,
                        api_key=gemini_key,
                    ),
                )
            )

        openai_key = self._openai_api_key()
        if openai_key:
            attempts.append(
                (
                    "openai_whisper",
                    lambda: self._transcribe_with_openai(
                        audio_bytes=audio_bytes,
                        filename=filename,
                        mime_type=mime_type,
                        api_key=openai_key,
                    ),
                )
            )

        if not attempts:
            return STTResult(
                text="",
                provider="browser_speech_recommended",
                error=(
                    "Nenhuma chave ELEVENLABS_API_KEY, GROQ_API_KEY, GEMINI_API_KEY ou "
                    "OPENAI_API_KEY configurada no servidor para transcrição de arquivo de áudio. "
                    "Use o microfone gratuito no App Zelo Voz (Web Speech PT-BR) ou envie `text`."
                ),
            )

        errors: list[str] = []
        last_provider = attempts[0][0]
        for provider_name, fn in attempts:
            last_provider = provider_name
            res = fn()
            if res.text and not res.error:
                return res
            if res.error:
                errors.append(res.error)

        return STTResult(
            text="",
            provider=last_provider,
            error=" | ".join(errors) or "Falha ao transcrever o áudio nos provedores configurados.",
        )

    @classmethod
    def _transcribe_with_elevenlabs(
        cls,
        audio_bytes: bytes,
        filename: str,
        mime_type: str,
        api_key: str,
    ) -> STTResult:
        url = f"{cls.ELEVENLABS_BASE_URL}/speech-to-text"
        model_id = (
            os.environ.get("SUS_CIDADAO_ELEVENLABS_STT_MODEL", "").strip()
            or cls.DEFAULT_ELEVENLABS_STT_MODEL
        )
        headers = {"xi-api-key": api_key}
        files = {
            "file": (
                filename or "audio.webm",
                audio_bytes,
                mime_type or "audio/webm",
            )
        }
        data = {"model_id": model_id, "language_code": "pt"}
        try:
            with httpx.Client(timeout=25.0) as client:
                resp = client.post(url, headers=headers, data=data, files=files)
                resp.raise_for_status()
                payload = resp.json()
            text = str(payload.get("text", "")).strip()
            if not text:
                return STTResult(
                    text="",
                    provider="elevenlabs_scribe",
                    error="ElevenLabs Scribe não identificou fala audível no áudio enviado.",
                )
            return STTResult(text=text, provider="elevenlabs_scribe")
        except Exception as exc:  # pragma: no cover - rede externa
            return STTResult(
                text="",
                provider="elevenlabs_scribe",
                error=f"Falha na transcrição via ElevenLabs Scribe: {exc}",
            )

    @classmethod
    def _transcribe_with_openai_compatible_whisper(
        cls,
        *,
        url: str,
        provider: str,
        model: str,
        audio_bytes: bytes,
        filename: str,
        mime_type: str,
        api_key: str,
    ) -> STTResult:
        headers = {"Authorization": f"Bearer {api_key}"}
        files = {
            "file": (
                filename or "audio.webm",
                audio_bytes,
                mime_type or "audio/webm",
            )
        }
        data = {"model": model, "language": "pt"}
        try:
            with httpx.Client(timeout=25.0) as client:
                resp = client.post(url, headers=headers, files=files, data=data)
                resp.raise_for_status()
                payload = resp.json()
            text = str(payload.get("text", "")).strip()
            if not text:
                return STTResult(
                    text="",
                    provider=provider,
                    error=f"{provider} não identificou fala no áudio enviado.",
                )
            return STTResult(text=text, provider=provider)
        except Exception as exc:  # pragma: no cover - rede externa
            return STTResult(
                text="",
                provider=provider,
                error=f"Falha na transcrição via {provider}: {exc}",
            )

    @classmethod
    def _transcribe_with_groq(
        cls,
        audio_bytes: bytes,
        filename: str,
        mime_type: str,
        api_key: str,
    ) -> STTResult:
        model = (
            os.environ.get("SUS_CIDADAO_GROQ_STT_MODEL", "").strip()
            or cls.DEFAULT_GROQ_STT_MODEL
        )
        return cls._transcribe_with_openai_compatible_whisper(
            url=cls.GROQ_AUDIO_URL,
            provider="groq_whisper",
            model=model,
            audio_bytes=audio_bytes,
            filename=filename,
            mime_type=mime_type,
            api_key=api_key,
        )

    @staticmethod
    def _transcribe_with_gemini(
        audio_bytes: bytes, mime_type: str, api_key: str
    ) -> STTResult:
        model = os.environ.get("SUS_CIDADAO_STT_GEMINI_MODEL", "gemini-2.5-flash")
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        )
        encoded = base64.b64encode(audio_bytes).decode("ascii")
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": (
                                "Transcreva fielmente em português do Brasil o que a pessoa falou "
                                "neste áudio sobre medicamentos, exames do SUS ou unidades de saúde. "
                                "Retorne somente o texto transcrito, sem comentários."
                            )
                        },
                        {
                            "inlineData": {
                                "mimeType": mime_type or "audio/webm",
                                "data": encoded,
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 400},
        }
        try:
            with httpx.Client(timeout=20.0) as client:
                resp = client.post(url, params={"key": api_key}, json=payload)
                resp.raise_for_status()
                data = resp.json()
            text = (
                data.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
                .strip()
            )
            if not text:
                return STTResult(
                    text="",
                    provider="gemini_audio",
                    error="Gemini não identificou fala audível no áudio enviado.",
                )
            return STTResult(text=text, provider="gemini_audio")
        except Exception as exc:  # pragma: no cover - rede externa
            return STTResult(
                text="",
                provider="gemini_audio",
                error=f"Falha na transcrição via Gemini Audio: {exc}",
            )

    @classmethod
    def _transcribe_with_openai(
        cls,
        audio_bytes: bytes,
        filename: str,
        mime_type: str,
        api_key: str,
    ) -> STTResult:
        model = os.environ.get("SUS_CIDADAO_STT_OPENAI_MODEL", "whisper-1")
        return cls._transcribe_with_openai_compatible_whisper(
            url=cls.OPENAI_AUDIO_URL,
            provider="openai_whisper",
            model=model,
            audio_bytes=audio_bytes,
            filename=filename,
            mime_type=mime_type,
            api_key=api_key,
        )

    @classmethod
    def _extract_elevenlabs_voice_id(cls, voice_token: str) -> str | None:
        clean = voice_token.strip()
        if not clean:
            return None
        if clean.startswith("elevenlabs:"):
            suffix = clean.split(":", 1)[1].strip()
            return suffix or cls.DEFAULT_ELEVENLABS_VOICE_ID
        if clean == "auto":
            env_vid = os.environ.get("SUS_CIDADAO_ELEVENLABS_VOICE_ID", "").strip()
            return env_vid or cls.DEFAULT_ELEVENLABS_VOICE_ID
        if not clean.startswith("pt-BR-") and len(clean) >= 15 and clean.isalnum():
            return clean
        return None

    async def _try_elevenlabs_tts(
        self,
        text: str,
        voice_id: str,
        api_key: str,
    ) -> tuple[TTSResult | None, str | None]:
        model_id = (
            os.environ.get("SUS_CIDADAO_ELEVENLABS_MODEL_ID", "").strip()
            or self.DEFAULT_ELEVENLABS_MODEL
        )
        url = f"{self.ELEVENLABS_BASE_URL}/text-to-speech/{voice_id}"
        headers = {
            "xi-api-key": api_key,
            "Accept": "audio/mpeg",
            "Content-Type": "application/json",
        }
        payload: dict[str, Any] = {
            "text": text,
            "model_id": model_id,
            "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
        }
        if model_id in {"eleven_flash_v2_5", "eleven_turbo_v2_5"}:
            payload["language_code"] = "pt"

        try:
            async with httpx.AsyncClient(timeout=12.0) as client:
                resp = await client.post(
                    url,
                    params={"output_format": "mp3_44100_128"},
                    headers=headers,
                    json=payload,
                )
                resp.raise_for_status()
                audio_bytes = resp.content
            if len(audio_bytes) > 512:
                return (
                    TTSResult(
                        audio_base64=base64.b64encode(audio_bytes).decode("ascii"),
                        mime_type="audio/mpeg",
                        provider="elevenlabs",
                        voice=f"elevenlabs:{voice_id}",
                        bytes_count=len(audio_bytes),
                    ),
                    None,
                )
            return None, "ElevenLabs retornou áudio vazio; usando fallback gratuito."
        except Exception as exc:  # pragma: no cover - rede externa
            return None, f"ElevenLabs indisponível ({exc}); usando voz gratuita automática."

    async def async_synthesize_speech(
        self,
        text: str,
        voice: str | None = None,
    ) -> TTSResult:
        """Sintetiza áudio PT-BR (ElevenLabs -> Edge Neural Grátis -> macOS Say -> Navegador)."""
        clean_text = text.strip()
        edge_voice_ids = {item["id"] for item in self.EDGE_PRESET_VOICES}

        requested_voice = (voice or "").strip()
        if requested_voice:
            raw_voice = requested_voice
            explicit_edge = raw_voice in edge_voice_ids
        elif self._explicit_voice_override:
            raw_voice = self.tts_voice
            explicit_edge = raw_voice in edge_voice_ids
        else:
            raw_voice = "auto"
            explicit_edge = False

        eleven_voice_id = self._extract_elevenlabs_voice_id(raw_voice)
        fallback_edge_voice = (
            raw_voice
            if raw_voice in edge_voice_ids
            else (
                self.tts_voice
                if self.tts_voice in edge_voice_ids
                else self.DEFAULT_TTS_VOICE
            )
        )

        if not clean_text:
            return TTSResult(
                audio_base64=None,
                mime_type="text/plain",
                provider="none",
                voice=fallback_edge_voice if raw_voice == "auto" else raw_voice,
                fallback_reason="Texto vazio para síntese de voz.",
            )

        eleven_fallback_reason: str | None = None
        eleven_key = self._elevenlabs_api_key()
        should_try_elevenlabs = bool(
            eleven_key
            and self.allow_network_tts
            and not explicit_edge
            and eleven_voice_id is not None
        )

        if should_try_elevenlabs:
            target_id = eleven_voice_id or (
                os.environ.get("SUS_CIDADAO_ELEVENLABS_VOICE_ID", "").strip()
                or self.DEFAULT_ELEVENLABS_VOICE_ID
            )
            eleven_res, eleven_err = await self._try_elevenlabs_tts(
                text=clean_text,
                voice_id=target_id,
                api_key=eleven_key,
            )
            if eleven_res is not None:
                return eleven_res
            eleven_fallback_reason = eleven_err
        elif eleven_voice_id is not None and raw_voice.startswith("elevenlabs:"):
            if not eleven_key:
                eleven_fallback_reason = (
                    "ELEVENLABS_API_KEY não configurada; usando voz gratuita automática."
                )

        edge_error: str | None = None
        if self.allow_network_tts:
            try:
                edge_tts: Any = importlib.import_module("edge_tts")
                communicate = edge_tts.Communicate(
                    text=clean_text,
                    voice=fallback_edge_voice,
                    rate=self.tts_rate,
                    connect_timeout=6,
                    receive_timeout=15,
                )
                audio_chunks: list[bytes] = []
                async for chunk in communicate.stream():
                    if chunk.get("type") == "audio":
                        chunk_data = chunk.get("data", b"")
                        if isinstance(chunk_data, (bytes, bytearray)):
                            audio_chunks.append(bytes(chunk_data))
                audio_bytes = b"".join(audio_chunks)
                if len(audio_bytes) > 512:
                    return TTSResult(
                        audio_base64=base64.b64encode(audio_bytes).decode("ascii"),
                        mime_type="audio/mpeg",
                        provider="edge_tts",
                        voice=fallback_edge_voice,
                        bytes_count=len(audio_bytes),
                        fallback_reason=eleven_fallback_reason,
                    )
                edge_error = "edge-tts retornou stream de áudio vazio."
            except Exception as exc:
                edge_error = f"edge-tts indisponível ({exc})"

        # Fallback offline: macOS /usr/bin/say (ignora saídas <= 8 KB que representam apenas cabeçalho)
        say_result = self._try_macos_say_tts(
            clean_text,
            upstream_reason=eleven_fallback_reason,
        )
        if say_result is not None:
            return say_result

        reasons = [r for r in (eleven_fallback_reason, edge_error) if r]
        reason = "; ".join(reasons) or "TTS neural de rede desabilitado neste ambiente"
        return TTSResult(
            audio_base64=None,
            mime_type="text/plain",
            provider="browser_speech_synthesis",
            voice="pt-BR",
            bytes_count=0,
            fallback_reason=f"{reason}; cliente utilizará síntese de voz gratuita (Web Speech API).",
        )

    def _try_macos_say_tts(
        self,
        text: str,
        *,
        upstream_reason: str | None = None,
    ) -> TTSResult | None:
        """Tenta síntese offline via macOS `say` quando gera mídia válida (> 8 KB)."""
        say_bin = shutil.which("say")
        if not say_bin:
            return None
        try:
            with tempfile.NamedTemporaryFile(suffix=".m4a", delete=False) as tmp:
                out_path = Path(tmp.name)
            try:
                proc = subprocess.run(
                    [
                        say_bin,
                        "-v",
                        self.DEFAULT_MACOS_VOICE,
                        "--data-format=aac",
                        "-o",
                        str(out_path),
                        text,
                    ],
                    check=False,
                    capture_output=True,
                    timeout=12,
                )
                if proc.returncode == 0 and out_path.exists():
                    data = out_path.read_bytes()
                    if len(data) > 8192:
                        return TTSResult(
                            audio_base64=base64.b64encode(data).decode("ascii"),
                            mime_type="audio/mp4",
                            provider="macos_say",
                            voice=self.DEFAULT_MACOS_VOICE,
                            bytes_count=len(data),
                            fallback_reason=upstream_reason,
                        )
            finally:
                if out_path.exists():
                    out_path.unlink(missing_ok=True)
        except Exception:
            return None
        return None

    def synthesize_speech(
        self,
        text: str,
        voice: str | None = None,
    ) -> TTSResult:
        """Versão síncrona de `async_synthesize_speech` para uso em CLI e testes."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.async_synthesize_speech(text=text, voice=voice))
        # Caso já exista loop rodando, retorna fallback sem travar event loop
        say_result = self._try_macos_say_tts(text)
        if say_result is not None:
            return say_result
        return TTSResult(
            audio_base64=None,
            mime_type="text/plain",
            provider="browser_speech_synthesis",
            voice=voice or self.tts_voice,
            fallback_reason="Loop assíncrono ativo; use `await async_synthesize_speech(...)`.",
        )
