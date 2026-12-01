# SPEC-10: Modo Voz Interativo, API FastAPI (`/v1/chat`, `/v1/voice-turn`) e Protótipo Conversacional

- **Status:** Implementado
- **Fase:** Semana 5/6 — Integração com o Aplicativo & Assistente de Voz Acessível
- **Dependências:** `SPEC-09-pre-exam-guardrails-rag.md`, Memória Persistente LangGraph (`SQLiteSessionStore`)

---

## 1. Objetivo

Conectar o cérebro científico (`LangGraphMultiAgentOrchestrator` + `ChromaVectorStoreManager` + `SQLiteSessionStore`) diretamente ao aplicativo mobile TSX (`prototype/`) e habilitar interação por **voz natural** em Português do Brasil voltada à acessibilidade (Persona Dona Helena):

1. **Modo Voz no Orquestrador (`spoken_guidance` + `follow_up_suggestions`):**
   - Além do roteiro estruturado em tela (`synthesized_guidance`), o Agente 4 gera `spoken_guidance`: texto curto, empático, sem colchetes/códigos normativos pesados, otimizado para síntese de fala (TTS), com convite natural para o próximo turno da conversa e humanização opcional gratuita via Gemini / Groq (`FallbackChainGenerator`).
2. **Motor de Áudio Modular (`src/sus_cidadao_ds/voice/audio_engine.py`):**
   - **STT:** Prioridade configurável para **ElevenLabs Scribe** (`ELEVENLABS_API_KEY`, `scribe_v2`) -> **Groq Whisper Free** (`GROQ_API_KEY`, `whisper-large-v3-turbo`) -> Gemini Audio Free -> OpenAI Whisper, além de captura gratuita nativa no navegador via Web Speech API.
   - **TTS:** Prioridade para **ElevenLabs Flash v2.5 PT-BR** (`eleven_flash_v2_5`, Free Tier 10k créditos/mês) quando `ELEVENLABS_API_KEY` estiver configurada, com fallback automático 100% gratuito para **`edge-tts`** (`pt-BR-FranciscaNeural`, `pt-BR-ThalitaMultilingualNeural`, `pt-BR-AntonioNeural`), `/usr/bin/say -v Luciana` (macOS offline) e Web Speech Synthesis.
3. **API FastAPI Pronta para o Aplicativo (`src/sus_cidadao_ds/api/app.py`):**
   - `GET /health` e `GET /v1/voice/providers` — Saúde do serviço, chaves ativas (ElevenLabs/Groq/Gemini) e catálogo de vozes disponíveis.
   - `POST /v1/tts` — Síntese neural isolada (ElevenLabs ou fallback gratuito).
   - `POST /v1/chat` — Turno textual com `session_id` persistente.
   - `POST /v1/voice-turn` — Turno de voz completo (recebe áudio ou transcrição + `session_id`, executa LangGraph RAG + guardrails, gera `spoken_guidance` + áudio MP3 Base64).
   - `GET /v1/sessions/{session_id}` e `DELETE /v1/sessions/{session_id}` — Gestão segura de sessão LGPD.

---

## 2. Critérios de Aceite
- [x] `CitizenGuidanceResponse` expõe `spoken_guidance` natural e `follow_up_suggestions`.
- [x] Endpoints `/health`, `/v1/voice/providers`, `/v1/tts`, `/v1/chat` e `/v1/voice-turn` respondem com contratos Pydantic validados via `TestClient`.
- [x] ElevenLabs TTS/STT + Groq Free + Gemini Free degradam automaticamente para `edge-tts` e RAG local gratuito quando sem chaves ou em falha/cota.
- [x] Fluxo multi-turno por voz preserva RA, medicamentos e exames em sessão persistente sem vazar PII (CPF/CNS/Nome).

