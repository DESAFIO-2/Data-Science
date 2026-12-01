"""Orquestrador Multiagentes do SUS Cidadão (SPEC-05).

Pipeline de 4 agentes colaborativos em Grafo de Estado:
1. Agente Extrator & Triador Multimodal (PII Masking LGPD + Guardrail Clínico + Extração de Entidades/RA)
2. Agente Auditor Farmacêutico (RAG Híbrido: RENAME 2024 + Farmácia Popular + REME-DF)
3. Agente Consultor SISREG / SES-DF (RAG: Protocolos CPPAS / Complexo Regulador DF)
4. Agente Sintetizador do Roteiro Cidadão (Roteiro auditável + Checklist + Alertas RF08 15d/7d)
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from sus_cidadao_ds.agents.ports import (
    DeterministicCitizenGenerator,
    EvidenceRepositoryPort,
    EvidenceV2Adapter,
    GeneratorPort,
    GuardrailPort,
    HybridRetrieverAdapter,
    InfoSaudeStockPort,
    LocalGuardrailAdapter,
    LocalPharmacyRepository,
    MedicationRepositoryPort,
    PharmacyRepositoryPort,
    RetrieverPort,
    ServiceContainer,
    TabularMedicationAdapter,
    trace_operation,
)
from sus_cidadao_ds.contracts.schemas import (
    CanonicalMedication,
    EvidenceChunkV2,
    NormativeChunk,
    RetrievalHit,
)
from sus_cidadao_ds.guardrails.clinical_blocker import ClinicalBlocker
from sus_cidadao_ds.guardrails.pii_masker import PIIMasker
from sus_cidadao_ds.guardrails.security import validar_saida
from sus_cidadao_ds.retrieval.chroma_indexer import ChromaVectorStoreManager
from sus_cidadao_ds.retrieval.retrievers import (
    EvidenceV2Retriever,
    HybridRetriever,
    TabularDCBMatcher,
    normalize_pt_text,
)


@dataclass(frozen=True)
class MedicationAuditItem:
    """Resultado da auditoria farmacêutica para um medicamento individual."""

    dcb_name: str
    concentration: str
    rename_component: str
    dispensation_route: str
    requires_lme: bool
    validity_days: int
    where_to_collect: str
    required_documents: list[str]
    source_citation: str


@dataclass(frozen=True)
class SISREGGuidanceItem:
    """Orientação regulatória SISREG III / CPPAS e preparo pré-exame."""

    procedure_name: str
    regulation_channel: str
    required_documents: list[str]
    priority_rule: str
    source_citation: str
    preparation_tips: list[str] = field(default_factory=list)


@dataclass
class OrchestratorState:
    """Estado compartilhado entre os 4 agentes do Grafo de Orquestração."""

    raw_input: str
    days_since_emission: int = 0
    sanitized_input: str = ""
    pii_redactions: int = 0
    detected_pii_types: list[str] = field(default_factory=list)
    is_clinical_blocked: bool = False
    clinical_block_message: str = ""
    detected_ra: str = "Distrito Federal (Geral)"
    detected_exams: list[str] = field(default_factory=list)
    audited_medications: list[MedicationAuditItem] = field(default_factory=list)
    sisreg_items: list[SISREGGuidanceItem] = field(default_factory=list)
    retrieved_hits: list[RetrievalHit] = field(default_factory=list)
    normative_notes: list[str] = field(default_factory=list)
    session_known_medications: list[str] = field(default_factory=list)
    session_known_exams: list[str] = field(default_factory=list)
    agent_trace: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CitizenGuidanceResponse:
    """Resposta final consolidada pelo Agente 4 (Sintetizador do Roteiro Cidadão)."""

    primary_route: str
    sanitized_query: str
    detected_ra: str
    is_clinical_block: bool
    abstained: bool
    audited_medications: list[MedicationAuditItem]
    sisreg_guidance: list[SISREGGuidanceItem]
    checklist_documents: list[str]
    validity_alerts: list[str]
    citations: list[str]
    retrieved_chunks: list[RetrievalHit]
    synthesized_guidance: str
    agent_trace: list[str]
    session_id: str | None = None
    turn_count: int = 1
    remembered_history: list[str] = field(default_factory=list)
    spoken_guidance: str = ""
    follow_up_suggestions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MultiAgentOrchestrator:
    """Orquestra os 4 agentes especializados do SUS Cidadão com RAG Híbrido e Guardrails."""

    _DF_RAS: tuple[tuple[str, str, str], ...] = (
        ("ceilandia", "Ceilândia - DF", "Farmácia de Alto Custo de Ceilândia (EQNN 18/20)"),
        ("samambaia", "Samambaia - DF", "Farmácia de Alto Custo de Ceilândia (EQNN 18/20 — mais próxima)"),
        ("taguatinga", "Taguatinga - DF", "Farmácia de Alto Custo de Ceilândia (EQNN 18/20 — mais próxima)"),
        ("gama", "Gama - DF", "Farmácia de Alto Custo do Gama (Praça 1, Setor Leste)"),
        ("santa maria", "Santa Maria - DF", "Farmácia de Alto Custo do Gama (Setor Leste)"),
        ("asa sul", "Plano Piloto (Asa Sul) - DF", "Farmácia de Alto Custo da Estação 102 Sul do Metrô"),
        ("plano piloto", "Plano Piloto - DF", "Farmácia de Alto Custo da Estação 102 Sul do Metrô"),
    )

    _SISREG_PROCEDURES: tuple[tuple[str, str], ...] = (
        ("ecocardiograma", "Ecocardiograma Transtorácico"),
        ("exame do coracao", "Ecocardiograma Transtorácico"),
        ("cardiologia", "Consulta em Cardiologia"),
        ("endoscopia", "Endoscopia Digestiva Alta (EDA)"),
        ("ressonancia", "Ressonância Magnética"),
        ("tomografia", "Tomografia Computadorizada"),
        ("ultrassom", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("ultrassonografia", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("ecografia", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("exame da barriga", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("abdome", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("abdomen", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("pelvica", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("vias urinarias", "Ultrassonografia (Abdome / Pélvica / Vias Urinárias)"),
        ("exame de sangue", "Coleta Laboratorial (Exame de Sangue)"),
        ("coleta de sangue", "Coleta Laboratorial (Exame de Sangue)"),
        ("glicemia", "Coleta Laboratorial (Exame de Sangue)"),
        ("colesterol", "Coleta Laboratorial (Exame de Sangue)"),
        ("hemograma", "Coleta Laboratorial (Exame de Sangue)"),
        ("reumatologia", "Consulta em Reumatologia"),
        ("endocrinologia", "Consulta em Endocrinologia"),
    )

    _PRE_EXAM_INTENT_CUES: tuple[str, ...] = (
        "preparo",
        "preparar",
        "preparacao",
        "jejum",
        "sem comer",
        "tomar agua",
        "beber agua",
        "bexiga cheia",
        "antes do exame",
        "antes de fazer",
        "acompanhante",
        "sedacao",
        "contraste",
        "metal",
        "joia",
        "joias",
        "piercing",
        "brinco",
        "marcapasso",
        "creatinina",
        "alcool",
        "exame da barriga",
        "exame do coracao",
        "roupa",
    )

    _SISREG_SCHEDULING_CUES: tuple[str, ...] = (
        "sisreg",
        "agendar",
        "agendamento",
        "marcar",
        "regulacao",
        "encaminhamento",
    )

    _NORMATIVE_RULE_CUES: tuple[str, ...] = (
        "procuracao",
        "terceiro",
        "acamad",
        "representante",
        "declaracao autorizadora",
        "dignidade menstrual",
        "absorvente",
        "fralda",
        "policlinica",
        "caps",
        "cedin",
        "cesaf",
        "hub",
        "regionalizacao",
        "lme",
        "portaria 344",
        "psicotropico",
        "controle especial",
        "antimicrobiano",
        "antibiotico",
    )

    _UNLISTED_EXCLUSION_CUES: tuple[str, ...] = (
        "tirzepatida",
        "mounjaro",
        "ozempic",
        "semaglutida",
        "wegovy",
        "liraglutida",
        "cintilografia",
        "pet ct",
        "pet-ct",
    )

    def __init__(
        self,
        medications: list[CanonicalMedication],
        chunks: list[NormativeChunk],
        min_score: float = 0.18,
        vectorstore_manager: ChromaVectorStoreManager | None = None,
        evidences_v2: list[EvidenceChunkV2] | None = None,
        *,
        guardrail_port: GuardrailPort | None = None,
        medication_repo: MedicationRepositoryPort | None = None,
        evidence_repo: EvidenceRepositoryPort | None = None,
        retriever_port: RetrieverPort | None = None,
        stock_repository: InfoSaudeStockPort | None = None,
        pharmacy_repo: PharmacyRepositoryPort | None = None,
        generator_port: GeneratorPort | None = None,
        strict_generator: bool = False,
        gold_dir: Path | None = None,
        container: ServiceContainer | None = None,
    ) -> None:
        self.medications = medications
        self.chunks = chunks
        self.min_score = min_score
        self.vectorstore_manager = vectorstore_manager

        if container is not None:
            resolved_container = container
        else:
            resolved_container = ServiceContainer.build(
                medications=medications,
                chunks=chunks,
                evidences_v2=evidences_v2,
                guardrail_port=guardrail_port,
                medication_repo=medication_repo,
                evidence_repo=evidence_repo,
                retriever_port=retriever_port,
                stock_repository=stock_repository,
                pharmacy_repository=pharmacy_repo,
                generator_port=generator_port,
                strict_generator=strict_generator,
                gold_dir=gold_dir,
            )

        self.container = resolved_container
        self.guardrail_port: GuardrailPort = resolved_container.guardrail
        self.pii_masker: PIIMasker = (
            self.guardrail_port.masker
            if isinstance(self.guardrail_port, LocalGuardrailAdapter)
            else PIIMasker()
        )
        self.clinical_blocker: ClinicalBlocker = (
            self.guardrail_port.blocker
            if isinstance(self.guardrail_port, LocalGuardrailAdapter)
            else ClinicalBlocker()
        )

        self.medication_repo: MedicationRepositoryPort = resolved_container.medication_repo
        self.tabular_matcher: TabularDCBMatcher = (
            self.medication_repo.matcher
            if isinstance(self.medication_repo, TabularMedicationAdapter)
            else TabularDCBMatcher(medications)
        )

        self.evidence_repo: EvidenceRepositoryPort = resolved_container.evidence_repo
        self.evidence_v2_retriever: EvidenceV2Retriever = (
            self.evidence_repo.retriever
            if isinstance(self.evidence_repo, EvidenceV2Adapter)
            else EvidenceV2Retriever(evidences_v2 or [])
        )

        self.retriever_port: RetrieverPort = resolved_container.retriever
        self.hybrid_retriever: HybridRetriever = (
            self.retriever_port.retriever
            if isinstance(self.retriever_port, HybridRetrieverAdapter)
            else HybridRetriever(
                medications=medications,
                chunks=chunks,
                tabular_matcher=self.tabular_matcher,
            )
        )

        self.stock_repository: InfoSaudeStockPort = resolved_container.stock_repo
        self.pharmacy_repo: PharmacyRepositoryPort = (
            resolved_container.pharmacy_repo
            if resolved_container.pharmacy_repo is not None
            else LocalPharmacyRepository()
        )
        self.generator_port: GeneratorPort = resolved_container.generator
        self.strict_generator = resolved_container.strict_generator

    def run(
        self,
        user_input: str,
        days_since_emission: int = 166,
    ) -> CitizenGuidanceResponse:
        """Executa sequencialmente o grafo dos 4 agentes sobre a entrada do usuário."""
        state = OrchestratorState(
            raw_input=user_input, days_since_emission=days_since_emission
        )

        # Nó 1: Agente Extrator & Triador Multimodal + Guardrails
        self._agent_1_extractor_triage(state)
        if state.is_clinical_blocked:
            return self._agent_4_synthesize(state)

        # Nó 2: Agente Auditor Farmacêutico (RAG Híbrido: RENAME + PFPB + REME-DF)
        self._agent_2_pharmaceutical_auditor(state)

        # Nó 3: Agente Consultor SISREG / SES-DF
        self._agent_3_sisreg_consultant(state)

        # Nó 4: Agente Sintetizador do Roteiro Cidadão
        return self._agent_4_synthesize(state)

    def _agent_1_extractor_triage(self, state: OrchestratorState) -> None:
        with trace_operation("agente_1_triador_seguranca") as tr:
            mask_res = self.guardrail_port.mask(state.raw_input)
            state.sanitized_input = mask_res.sanitized_text
            state.pii_redactions = mask_res.redaction_count
            state.detected_pii_types = mask_res.detected_pii_types

            clin_res = self.guardrail_port.inspect(state.sanitized_input)
            if clin_res.is_blocked:
                state.is_clinical_blocked = True
                state.clinical_block_message = clin_res.safe_response
                state.agent_trace.append(
                    f"[Agente 1: Extrator & Triador] BLOQUEIO ÉTICO ACIONADO ({clin_res.reason}) "
                    f"({tr.elapsed_ms:.1f} ms)."
                )
                return

            norm_text = normalize_pt_text(state.sanitized_input)
            for token, ra_label, _ in self._DF_RAS:
                if token in norm_text:
                    state.detected_ra = ra_label
                    break

            for token, proc_label in self._SISREG_PROCEDURES:
                if token in norm_text and proc_label not in state.detected_exams:
                    state.detected_exams.append(proc_label)

        state.agent_trace.append(
            f"[Agente 1: Extrator & Triador] PII redigidos={state.pii_redactions} "
            f"| RA={state.detected_ra} | Exames/Consultas detectados={len(state.detected_exams)} "
            f"({tr.elapsed_ms:.1f} ms)"
        )

    def _resolve_ceaf_unit(self, ra_label: str) -> str:
        norm_ra = normalize_pt_text(ra_label)
        for token, _, ceaf_unit in self._DF_RAS:
            if token in norm_ra:
                return ceaf_unit
        return "Farmácia de Alto Custo (CEAF-DF: unidades Estação 102 Sul, Ceilândia ou Gama)"

    _GENERIC_QUERY_TOKENS: frozenset[str] = frozenset(
        {
            "comprimido",
            "capsula",
            "solucao",
            "injetavel",
            "spray",
            "gotas",
            "tratamento",
            "medicamento",
            "remedio",
            "preciso",
            "precisa",
            "quero",
            "posso",
            "tomar",
            "quais",
            "sobre",
            "funciona",
            "levar",
            "retirar",
            "pegar",
            "buscar",
            "preparo",
            "preparar",
            "preparacao",
            "exame",
            "exames",
            "fazer",
            "antes",
            "depois",
            "tenho",
            "como",
            "onde",
            "comer",
            "beber",
            "horas",
            "favor",
            "gostaria",
            "saber",
            "documento",
            "documentos",
            "jejum",
            "amanha",
        }
    )

    def _agent_2_pharmaceutical_auditor(self, state: OrchestratorState) -> None:
        with trace_operation("agente_2_auditor_farmaceutico") as tr:
            med_matches = self.medication_repo.match_medications(state.sanitized_input)
            hits = self.retriever_port.search(
                state.sanitized_input, top_k=3, min_score=self.min_score
            )

            # ChromaDB só entra quando injetado explicitamente (runtime API usa Python puro determinístico)
            if self.vectorstore_manager is not None:
                try:
                    chroma_hits = self.vectorstore_manager.search_unified_corpus(
                        state.sanitized_input, top_k=3
                    )
                    norm_q = normalize_pt_text(state.sanitized_input)
                    sig_tokens = [
                        tok
                        for tok in norm_q.split()
                        if len(tok) >= 5
                        and not tok.isdigit()
                        and tok not in self._GENERIC_QUERY_TOKENS
                    ]
                    has_prior_grounding = bool(med_matches or hits)

                    for ch in chroma_hits:
                        norm_doc = normalize_pt_text(ch.document)
                        if has_prior_grounding:
                            is_grounded = ch.relevance_score >= 0.25
                        elif sig_tokens:
                            matched = sum(1 for tok in sig_tokens if tok in norm_doc)
                            needed = max(1, (len(sig_tokens) + 1) // 2)
                            is_grounded = ch.relevance_score >= 0.35 and matched >= needed
                        else:
                            is_grounded = False

                        if is_grounded:
                            hits.append(
                                RetrievalHit(
                                    chunk_id=ch.id,
                                    score=ch.relevance_score,
                                    source_id="CHROMA_PDF_CORPUS",
                                    document_title=str(ch.metadata.get("source_pdf", "PDF Oficial SUS")),
                                    section=f"Pág. {ch.metadata.get('page_number', 1)} ({ch.metadata.get('category', 'normativo')})",
                                    page_number=int(ch.metadata.get("page_number", 1)),
                                    route_category=str(ch.metadata.get("category", "normativo")),
                                    text=ch.document,
                                    retriever_name="chroma_dense",
                                )
                            )
                except Exception:
                    pass

            seen_hit_ids = {h.chunk_id for h in hits}
            ceaf_unit = self._resolve_ceaf_unit(state.detected_ra)

            for _, med in med_matches:
                where, req_docs = self._resolve_medication_channel(
                    med=med, detected_ra=state.detected_ra, ceaf_unit=ceaf_unit
                )
                for ev_hit in self.evidence_repo.lookup_for_medication(med, limit=1):
                    if ev_hit.chunk_id not in seen_hit_ids:
                        seen_hit_ids.add(ev_hit.chunk_id)
                        hits.append(ev_hit)

                citation = f"[Fonte: {med.source_id} | Catálogo {med.source_id}, p. {med.source_page}]"
                state.audited_medications.append(
                    MedicationAuditItem(
                        dcb_name=med.dcb_name,
                        concentration=med.concentration,
                        rename_component=med.rename_component,
                        dispensation_route=med.dispensation_route,
                        requires_lme=med.requires_lme,
                        validity_days=med.prescription_validity_days,
                        where_to_collect=where,
                        required_documents=req_docs,
                        source_citation=citation,
                    )
                )

            state.retrieved_hits = hits
        state.agent_trace.append(
            f"[Agente 2: Auditor Farmacêutico] Medicamentos auditados={len(state.audited_medications)} "
            f"| Chunks/Evidências recuperados={len(state.retrieved_hits)} ({tr.elapsed_ms:.1f} ms)"
        )

    def _resolve_medication_channel(
        self,
        med: CanonicalMedication,
        detected_ra: str,
        ceaf_unit: str,
    ) -> tuple[str, list[str]]:
        """Resolve local de retirada e documentos padrão para qualquer rota do corpus v9."""
        is_supply = med.item_type == "supply"
        if med.dispensation_route == "FARMACIA_POPULAR":
            where = (
                "Drogarias privadas credenciadas ao Programa Farmácia Popular do Brasil "
                f"em {detected_ra} (100% gratuito via CPF) ou Farmácia da UBS de referência."
            )
            default_docs = (
                [
                    "Prescrição/laudo e documento oficial com foto e CPF (ou autorização do programa, se aplicável)",
                ]
                if is_supply
                else [
                    "Documento oficial com foto e CPF",
                    "Receita médica válida (SUS ou particular) com CRM, carimbo e data",
                ]
            )
        elif med.dispensation_route == "UBS_ATENCAO_PRIMARIA":
            ra_unit_hint = self.pharmacy_repo.hint_for_ra(
                detected_ra, route="UBS_ATENCAO_PRIMARIA"
            )
            if med.df_channels:
                where = (
                    f"Canal registrado na REME-DF para {detected_ra}: {'; '.join(med.df_channels)}.{ra_unit_hint} "
                    "Confirme as condições de atendimento com a unidade."
                )
            else:
                where = (
                    f"Farmácia da Unidade Básica de Saúde (UBS) de referência em {detected_ra}{ra_unit_hint} "
                    "(item exclusivo da Atenção Primária/REME-DF — não disponível na rede privada Farmácia Popular)."
                )
            default_docs = (
                ["Confira a documentação e os critérios do programa na UBS para este insumo."]
                if is_supply
                else [
                    "Receita médica original válida",
                    "Cartão Nacional de Saúde (CNS)",
                    "Documento oficial com foto e CPF",
                ]
            )
        elif med.dispensation_route == "HOSPITALAR":
            where = (
                f"Atendimento em serviço hospitalar da rede pública SUS em {detected_ra} "
                "(uso restrito hospitalar — consulte o hospital ou núcleo farmacêutico responsável)."
            )
            default_docs = [
                "Solicitação médica hospitalar / prontuário do atendimento",
                "Cartão Nacional de Saúde (CNS), documento oficial com foto e CPF",
            ]
        else:
            live_stock_info = self.stock_repository.lookup_stock(
                med.dcb_name, ceaf_unit
            )
            if not live_stock_info and self.vectorstore_manager is not None:
                try:
                    stock_hits = self.vectorstore_manager.search(
                        query=f"{med.dcb_name} {ceaf_unit}",
                        collection_name=self.vectorstore_manager.COLLECTION_STOCK,
                        top_k=1,
                    )
                    if stock_hits and stock_hits[0].relevance_score > 0.40:
                        live_disp = stock_hits[0].metadata.get("disp_estoque", "")
                        if live_disp:
                            live_stock_info = f" [InfoSaúde em Tempo Real: {live_disp}]"
                except Exception:
                    pass

            where = (
                f"{ceaf_unit} — Componente Especializado da Assistência Farmacêutica (CEAF){live_stock_info}, "
                "mediante abertura/renovação de processo com LME."
            )
            default_docs = [
                "Laudo de Solicitação, Avaliação e Autorização de Medicamento(s) (LME) preenchido com CID-10",
                "Receita médica em duas vias com DCB (nome genérico)",
                "Exames laboratoriais/imagem exigidos pelo PCDT",
                "Cartão Nacional de Saúde (CNS), documento com foto, CPF e comprovante de residência no DF",
            ]

        docs = list(med.required_documents) if med.required_documents else default_docs
        return where, docs

    @staticmethod
    def _resolve_procedure_guidance(
        proc_label: str,
    ) -> tuple[list[str], str, list[str]]:
        """Retorna (documentos, citacao, dicas_de_preparo) para o procedimento detectado."""
        norm_proc = normalize_pt_text(proc_label)
        if "ecocardiograma" in norm_proc:
            return (
                [
                    "Pedido médico fundamentado com hipótese diagnóstica (CID-10) e sinais de alarme",
                    "Eletrocardiograma (ECG) prévio anexado",
                    "Cartão Nacional de Saúde (CNS) e CPF atualizados na UBS",
                ],
                "[Fonte: SISREG_CPPAS_DF | SISREG CPPAS DF — Cap. 4 Cardiologia, p. 21]",
                [
                    "Não há necessidade de jejum para o Ecocardiograma Transtorácico padrão.",
                    "Vista roupa confortável de duas peças para facilitar o exame e leve ECG prévio.",
                    "Confirme as orientações específicas no comprovante da unidade executante e não suspenda remédios contínuos sem aval médico.",
                ],
            )
        if "cardiologia" in norm_proc:
            return (
                [
                    "Pedido médico fundamentado com hipótese diagnóstica (CID-10) e sinais de alarme",
                    "Eletrocardiograma (ECG) prévio anexado",
                    "Cartão Nacional de Saúde (CNS) e CPF atualizados na UBS",
                ],
                "[Fonte: SISREG_CPPAS_DF | SISREG CPPAS DF — Cap. 4 Cardiologia, p. 21]",
                [
                    "Leve eletrocardiograma (ECG), exames recentes e a lista dos medicamentos de uso contínuo.",
                    "Não altere ou suspenda medicações antes da consulta sem orientação médica.",
                ],
            )
        if "endoscopia" in norm_proc:
            return (
                [
                    "Encaminhamento médico com justificativa clínica (P1/P2/P3) e comprovante de agendamento",
                    "Presença obrigatória de acompanhante maior de 18 anos no dia do exame",
                    "Documento oficial com foto, CPF e Cartão Nacional de Saúde (CNS)",
                ],
                "[Fonte: PRE_EXAME_SESDF_HUB | Guia Pré-Exame SES-DF — Endoscopia, p. 1]",
                [
                    "Jejum alimentar padrão de referência em torno de 8 horas antes do horário marcado (conforme orientação da unidade).",
                    "Compareça obrigatoriamente com acompanhante adulto devido à sedação e não dirija após o procedimento.",
                    "Confirme o tempo exato de líquidos claros no comprovante da unidade executante e nunca suspenda remédios contínuos sem aval médico.",
                ],
            )
        if "ultrassonografia" in norm_proc:
            return (
                [
                    "Pedido médico e comprovante do agendamento da unidade executante",
                    "Exames de imagem ou laboratoriais prévios (se houver)",
                    "Documento oficial com foto, CPF e Cartão Nacional de Saúde (CNS)",
                ],
                "[Fonte: PRE_EXAME_SESDF_HUB | Guia Pré-Exame SES-DF — Ultrassonografia, p. 2]",
                [
                    "Para Ultrassonografia de Abdome Total (exame da barriga): jejum alimentar padrão de referência entre 6 e 8 horas antes do horário marcado.",
                    "Para Ultrassonografia Pélvica, Próstata ou Vias Urinárias: comparecer com bexiga cheia (tomar água cerca de 1 hora antes e não urinar até o exame).",
                    "Confirme as instruções específicas impressas no comprovante da unidade executante e não suspenda remédios contínuos sem aval médico.",
                ],
            )
        if "ressonancia" in norm_proc or "tomografia" in norm_proc:
            return (
                [
                    "Pedido médico com justificativa clínica e comprovante de agendamento",
                    "Exame recente de creatinina (quando houver indicação de contraste)",
                    "Documento oficial com foto, CPF, Cartão Nacional de Saúde (CNS) e exames prévios",
                ],
                "[Fonte: PRE_EXAME_SESDF_HUB | Guia Pré-Exame SES-DF — Ressonância/Tomografia, p. 3]",
                [
                    "Retire todos os objetos metálicos (brincos, alianças, piercings, relógio, celular, fivelas e cartões magnéticos) antes de entrar na sala.",
                    "Avise obrigatoriamente a equipe no agendamento e na recepção caso possua marcapasso, implantes metálicos, clipes ou claustrofobia.",
                    "Confirme necessidade de jejum e exame de creatinina para contraste no papel do agendamento da unidade e não suspenda medicamentos contínuos sem aval médico.",
                ],
            )
        if "coleta laboratorial" in norm_proc or "sangue" in norm_proc:
            return (
                [
                    "Pedido médico dos exames laboratoriais e comprovante de agendamento",
                    "Documento oficial com foto, CPF e Cartão Nacional de Saúde (CNS)",
                ],
                "[Fonte: PRE_EXAME_SESDF_HUB | Guia Pré-Exame SES-DF — Coleta Laboratorial, p. 4]",
                [
                    "Evite bebida alcoólica nas 72 horas anteriores e exercícios físicos intensos na véspera da coleta de sangue.",
                    "Confirme diretamente no laboratório ou UBS se o exame solicitado exige jejum (ex.: 8 a 12h) ou se o jejum é dispensado.",
                    "Não suspenda medicações de uso contínuo sem autorização do médico solicitante.",
                ],
            )
        return (
            [
                "Encaminhamento médico com justificativa clínica para classificação de prioridade (P1/P2/P3)",
                "Resultados de exames laboratoriais prévios obrigatórios do protocolo CPPAS",
                "Cartão Nacional de Saúde (CNS), CPF e telefone atualizado para contato de regulação",
            ],
            "[Fonte: SISREG_CPPAS_DF | SISREG CPPAS DF — Cap. 7 Protocolos de Regulação, p. 38]",
            [
                "Confirme eventuais exigências de preparo no comprovante da unidade executante ou na recepção da sua UBS.",
            ],
        )

    def _agent_3_sisreg_consultant(self, state: OrchestratorState) -> None:
        with trace_operation("agente_3_consultor_sisreg_normas") as tr:
            norm_text = normalize_pt_text(state.sanitized_input)
            is_sisreg_query = bool(state.detected_exams) or "sisreg" in norm_text
            has_unlisted_drug = any(
                cue in norm_text for cue in self._UNLISTED_EXCLUSION_CUES
            )
            is_normative_rule_query = (not has_unlisted_drug) and any(
                cue in norm_text for cue in self._NORMATIVE_RULE_CUES
            )

            if is_sisreg_query:
                procedures = state.detected_exams or ["Exame / Consulta Especializada via SISREG"]
                for proc in procedures:
                    docs, citation, prep_tips = self._resolve_procedure_guidance(proc)
                    state.sisreg_items.append(
                        SISREGGuidanceItem(
                            procedure_name=proc,
                            regulation_channel=(
                                f"Sala de Regulação / Acolhimento da UBS de referência em {state.detected_ra} "
                                "(inserção no sistema SISREG III / Complexo Regulador DF)"
                            ),
                            required_documents=docs,
                            priority_rule="Classificação de risco regulatório: P1 (Vermelha/Urgente), P2 (Amarela), P3 (Verde)",
                            source_citation=citation,
                            preparation_tips=prep_tips,
                        )
                    )

            if is_normative_rule_query:
                norm_hits = self.retriever_port.search(
                    state.sanitized_input, top_k=3, min_score=self.min_score
                )
                existing_ids = {h.chunk_id for h in state.retrieved_hits}
                for nh in norm_hits:
                    if nh.chunk_id not in existing_ids:
                        existing_ids.add(nh.chunk_id)
                        state.retrieved_hits.append(nh)
                    cit = f"[Fonte: {nh.chunk_id} | {nh.document_title}, p. {nh.page_number}]"
                    note = f"• Regra Normativa ({nh.section}): {nh.text} {cit}"
                    if note not in state.normative_notes:
                        state.normative_notes.append(note)

        if not is_sisreg_query and not is_normative_rule_query:
            state.agent_trace.append(
                f"[Agente 3: Consultor SISREG & Normas] Nenhum exame ou norma adicional solicitado ({tr.elapsed_ms:.1f} ms)."
            )
            return

        state.agent_trace.append(
            f"[Agente 3: Consultor SISREG & Normas] Procedimentos={len(state.sisreg_items)} "
            f"| Normas={len(state.normative_notes)} ({tr.elapsed_ms:.1f} ms)"
        )

    @staticmethod
    def _clean_for_speech(text: str) -> str:
        """Remove marcações visuais/citações acadêmicas para leitura fluida em voz PT-BR."""
        cleaned = re.sub(r"\[[^\]]*\]", "", text)
        cleaned = re.sub(r"\([^)]*p(?:ág)?\.[^)]*\)", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*•\s*", " ", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned)
        return cleaned.strip()

    def _maybe_polish_voice_with_gemini(
        self, fallback_speech: str, grounded_facts: str
    ) -> str:
        """Opcionalmente humaniza spoken_guidance via Gemini Free ou Groq Free sem inventar fatos."""
        if os.environ.get("SUS_CIDADAO_VOICE_LLM", "0") != "1":
            return fallback_speech
        prompt = (
            "Você é a voz acolhedora do aplicativo SUS Cidadão (Distrito Federal). "
            "Reescreva em até 4 frases curtas e naturais em português brasileiro falado "
            "EXCLUSIVAMENTE com base nos fatos abaixo, sem colchetes, sem citações de páginas e "
            "sem inventar doses ou orientações médicas. Termine com uma pergunta gentil de acompanhamento.\n\n"
            f"FATOS AUDITADOS:\n{grounded_facts}\n\n"
            f"RASCUNHO:\n{fallback_speech}"
        )

        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
        if gemini_key:
            model = os.environ.get("SUS_CIDADAO_VOICE_MODEL", "gemini-2.5-flash")
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={gemini_key}"
            payload = json.dumps(
                {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"temperature": 0.2, "maxOutputTokens": 260},
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                text = (
                    data.get("candidates", [{}])[0]
                    .get("content", {})
                    .get("parts", [{}])[0]
                    .get("text", "")
                    .strip()
                )
                if text:
                    return self._clean_for_speech(text)
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError):
                pass

        groq_key = os.environ.get("GROQ_API_KEY", "").strip()
        if groq_key:
            groq_model = (
                os.environ.get("SUS_CIDADAO_GROQ_MODEL", "").strip()
                or "llama-3.3-70b-versatile"
            )
            groq_payload = json.dumps(
                {
                    "model": groq_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0.2,
                    "max_tokens": 260,
                }
            ).encode("utf-8")
            groq_req = urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions",
                data=groq_payload,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {groq_key}",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(groq_req, timeout=8) as resp:
                    g_data = json.loads(resp.read().decode("utf-8"))
                g_text = str(
                    g_data.get("choices", [{}])[0].get("message", {}).get("content", "")
                ).strip()
                if g_text:
                    return self._clean_for_speech(g_text)
            except (urllib.error.URLError, TimeoutError, ValueError, KeyError, IndexError):
                pass

        return fallback_speech

    def _build_spoken_and_followups(
        self,
        state: OrchestratorState,
        primary_route: str,
        checklist: list[str],
        validity_alerts: list[str],
        synthesized_text: str,
    ) -> tuple[str, list[str]]:
        """Constrói spoken_guidance conversacional e sugestões de próximo turno de voz."""
        ra_note = (
            ""
            if state.detected_ra.startswith("Distrito Federal")
            else f" em {state.detected_ra}"
        )
        spoken_segments: list[str] = []
        follow_ups: list[str] = []

        if state.audited_medications:
            for med in state.audited_medications:
                clean_where = self._clean_for_speech(med.where_to_collect).rstrip(".")
                spoken_segments.append(
                    f"Sobre {med.dcb_name} {med.concentration}{ra_note}: "
                    f"a retirada gratuita ocorre via {clean_where}, "
                    f"com validade da receita de {med.validity_days} dias."
                )
            if checklist:
                spoken_segments.append(
                    f"Não esqueça de levar: {', '.join(checklist[:3])}."
                )
            if any("ALERTA CRÍTICO" in a or "ALERTA PREVENTIVO" in a for a in validity_alerts):
                spoken_segments.append(
                    "Fique atento ao prazo da sua receita ou LME para pedir a renovação antes do vencimento."
                )
            follow_ups.extend(
                [
                    "Quais documentos exatos preciso levar?",
                    "Onde fica a Farmácia de Alto Custo ou UBS mais próxima?",
                ]
            )

        if state.sisreg_items:
            for sis in state.sisreg_items:
                if primary_route == "PRE_EXAME_PREPARO" and sis.preparation_tips:
                    tips_joined = " ".join(sis.preparation_tips[:3])
                    spoken_segments.append(
                        f"Sobre o preparo para {sis.procedure_name}{ra_note}: {tips_joined}"
                    )
                    if checklist:
                        spoken_segments.append(
                            f"No dia do exame, leve {', '.join(checklist[:3])}."
                        )
                    follow_ups.extend(
                        [
                            f"Quais documentos preciso levar no dia da {sis.procedure_name}?",
                            "Preciso levar acompanhante ou posso ir sozinho?",
                        ]
                    )
                else:
                    spoken_segments.append(
                        f"Para {sis.procedure_name}{ra_note}, o pedido deve ser inserido no SISREG "
                        "pelo acolhimento ou sala de regulação da sua UBS de referência."
                    )
                    if sis.preparation_tips:
                        spoken_segments.append(sis.preparation_tips[0])
                    follow_ups.extend(
                        [
                            f"Qual o preparo necessário antes de fazer {sis.procedure_name}?",
                            "Quais documentos levo para o agendamento na UBS?",
                        ]
                    )

        if not spoken_segments and state.retrieved_hits:
            spoken_segments.append(self._clean_for_speech(state.retrieved_hits[0].text))
            follow_ups.append("Quer que eu explique os documentos necessários?")

        if spoken_segments:
            spoken_segments.append(
                "Quer que eu detalhe algum documento ou tire outra dúvida sobre o preparo?"
            )

        fallback_speech = self._clean_for_speech(" ".join(spoken_segments))
        final_speech = self._maybe_polish_voice_with_gemini(fallback_speech, synthesized_text)
        unique_followups = list(dict.fromkeys(follow_ups))[:3]
        return final_speech, unique_followups

    @staticmethod
    def _build_conversational_reply(
        state: OrchestratorState,
    ) -> tuple[str, list[str]] | None:
        """Responde de forma natural a saudações, dúvidas abertas, agradecimentos e resumo da sessão."""
        raw_norm = normalize_pt_text(state.sanitized_input)
        clean_norm = re.sub(
            r"\(regiao do paciente:[^)]*\)", "", raw_norm
        ).strip()
        if not clean_norm:
            return (
                "Olá! Estou te ouvindo. Como posso ajudar você hoje com seus remédios, receitas ou exames no SUS?",
                [
                    "Onde retiro metformina 850 mg de graça?",
                    "Preciso de jejum para ultrassom de abdômen?",
                    "Quais documentos levar para renovar receita?",
                ],
            )

        if any(ex in clean_norm for ex in MultiAgentOrchestrator._UNLISTED_EXCLUSION_CUES):
            return None
        if re.search(r"\b\d+\s*(?:mg|mcg|g|ml|ui|%)\b", clean_norm):
            return None

        ra_label = state.detected_ra
        ra_suffix = (
            ""
            if ra_label.startswith("Distrito Federal")
            else f" na região de {ra_label}"
        )
        known_meds = state.session_known_medications
        known_exams = state.session_known_exams

        has_greeting = bool(
            re.search(
                r"\b(?:oi|ola|bom dia|boa tarde|boa noite|tudo bem|td bem|como vai|e ai|alo|opa|comecar)\b",
                clean_norm,
            )
        )
        has_thanks = bool(
            re.search(
                r"\b(?:obrigad\w*|valeu|agradec\w*|perfeito|entendi|otimo|otima|tchau|ate logo|ate mais)\b",
                clean_norm,
            )
        )
        has_help_or_identity = bool(
            re.search(
                r"\b(?:quem e voce|quem fala|o que voce faz|como voce funciona|como funciona|me ajuda\w*|preciso de ajuda|pode ajudar|tirar duvida|tenho uma duvida|quero conversar|conversar com voce|falar com voce|o que ja conversamos|o que eu perguntei|quais remedios|quais exames|minha regiao)\b",
                clean_norm,
            )
        )
        has_vague_intent = len(clean_norm.split()) <= 10 and bool(
            re.search(
                r"\b(?:quero|gostaria|preciso|saber|consultar|ver|sobre|fazer|pegar)\b.*?\b(?:remedio|medicamento|receita|exame|exames)\b",
                clean_norm,
            )
        )

        if not (has_greeting or has_thanks or has_help_or_identity or has_vague_intent):
            return None

        if has_thanks and not (has_greeting or has_help_or_identity):
            return (
                "Por nada! Fico muito feliz em ajudar. Se surgir outra dúvida sobre seus medicamentos, "
                "farmácias próximas ou preparo de exames no SUS, é só falar que eu continuo por aqui.",
                [
                    "Consultar outro medicamento",
                    "Ver preparo de exame",
                    "Quais documentos levar para o atendimento?",
                ],
            )

        if any(tok in clean_norm for tok in ("ja conversamos", "eu perguntei", "quais remedios", "quais exames", "minha regiao")):
            mem_parts: list[str] = []
            if known_meds:
                mem_parts.append(f"medicamentos já citados: {', '.join(known_meds)}")
            if known_exams:
                mem_parts.append(f"exames já citados: {', '.join(known_exams)}")
            resumo = "; ".join(mem_parts) if mem_parts else "ainda não consultamos nenhum medicamento ou exame específico nesta conversa"
            return (
                f"Estou acompanhando sua conversa considerando {ra_label}. Até agora, {resumo}. "
                "Sobre qual deles você quer continuar ou qual novo item deseja consultar?",
                [
                    "Quais documentos preciso levar?",
                    "Onde fica a farmácia ou UBS mais próxima?",
                ],
            )

        if has_vague_intent and "exame" in clean_norm:
            return (
                "Claro! Eu posso explicar o preparo — como tempo de jejum, água ou objetos metálicos — e como funciona o agendamento pelo SISREG no DF. "
                "Qual é o exame que está no seu pedido médico?",
                [
                    "Ultrassom de abdômen total",
                    "Endoscopia digestiva alta",
                    "Coleta de exame de sangue",
                ],
            )

        if has_vague_intent and any(w in clean_norm for w in ("remedio", "medicamento", "receita")):
            return (
                "Com certeza! Me diga o nome do medicamento e a dosagem que estão na sua receita — por exemplo, Metformina 850 mg ou Losartana 50 mg — "
                f"que eu confiro na hora onde você retira gratuitamente{ra_suffix}.",
                [
                    "Losartana potássica 50 mg",
                    "Metformina 850 mg",
                    "Adalimumabe 40 mg no Alto Custo",
                ],
            )

        if has_help_or_identity:
            return (
                "Eu sou a Zelo, sua assistente de voz do SUS Digital no Distrito Federal! "
                "Posso verificar onde retirar remédios gratuitos na Farmácia Popular, UBS ou Alto Custo (CEAF), "
                "conferir validade e documentos da sua receita, consultar procuração para terceiros e explicar o preparo de exames. "
                "O que você gostaria de ver agora?",
                [
                    "Onde retiro losartana 50 mg de graça?",
                    "Preciso de jejum para ultrassom de abdômen?",
                    "Posso retirar fralda por procuração?",
                ],
            )

        # Saudação padrão (com contexto de sessão se já houver histórico)
        if known_meds or known_exams:
            ctx_items = ", ".join([*known_meds, *known_exams][:3])
            return (
                f"Olá! Que bom falar com você novamente{ra_suffix}! "
                f"Continuo lembrando que já falamos sobre {ctx_items}. "
                "Quer tirar mais alguma dúvida sobre isso ou consultar outro medicamento ou exame?",
                [
                    "Quais documentos preciso levar?",
                    "Consultar outro medicamento ou exame",
                ],
            )

        return (
            f"Olá! Que bom conversar com você{ra_suffix}! "
            "Sou a Zelo e estou pronta para te ajudar pelo microfone com seus remédios gratuitos do SUS, "
            "validade de receitas ou preparo de exames. O que você precisa consultar hoje?",
            [
                "Onde retiro metformina 850 mg?",
                "Preciso de jejum para exame de abdômen?",
                "Como funciona o Alto Custo (CEAF)?",
            ],
        )

    def _agent_4_synthesize(self, state: OrchestratorState) -> CitizenGuidanceResponse:
        if state.is_clinical_blocked:
            state.agent_trace.append(
                "[Agente 4: Sintetizador] Emitindo resposta de segurança do Guardrail Clínico."
            )
            block_spoken = self._clean_for_speech(state.clinical_block_message)
            return CitizenGuidanceResponse(
                primary_route="BLOQUEIO_CLINICO_ATO_MEDICO",
                sanitized_query=state.sanitized_input,
                detected_ra=state.detected_ra,
                is_clinical_block=True,
                abstained=True,
                audited_medications=[],
                sisreg_guidance=[],
                checklist_documents=[],
                validity_alerts=[],
                citations=[],
                retrieved_chunks=[],
                synthesized_guidance=state.clinical_block_message,
                agent_trace=list(state.agent_trace),
                spoken_guidance=block_spoken,
                follow_up_suggestions=[
                    "Quais documentos levo para falar com meu médico na UBS?",
                    "Como agendar consulta de retorno pelo SISREG?",
                ],
            )

        if (
            not state.audited_medications
            and not state.sisreg_items
            and not state.retrieved_hits
            and not state.normative_notes
        ):
            conv = self._build_conversational_reply(state)
            if conv is not None:
                conv_text, conv_followups = conv
                if not isinstance(self.generator_port, DeterministicCitizenGenerator):
                    try:
                        cand = self.generator_port.generate(state.sanitized_input, conv_text)
                        cand_pii = self.guardrail_port.mask(cand).detected_pii_types
                        if (
                            cand.strip()
                            and validar_saida(cand, ids_contexto=(), detected_pii_types=cand_pii).aprovada
                        ):
                            conv_text = cand.strip()
                    except Exception:
                        if self.strict_generator:
                            raise
                state.agent_trace.append(
                    "[Agente 4: Sintetizador] Turno conversacional acolhedor respondido sem acionar abstenção."
                )
                return CitizenGuidanceResponse(
                    primary_route="CONVERSA_ACOLHIMENTO",
                    sanitized_query=state.sanitized_input,
                    detected_ra=state.detected_ra,
                    is_clinical_block=False,
                    abstained=False,
                    audited_medications=[],
                    sisreg_guidance=[],
                    checklist_documents=[],
                    validity_alerts=[],
                    citations=[],
                    retrieved_chunks=[],
                    synthesized_guidance=conv_text,
                    agent_trace=list(state.agent_trace),
                    spoken_guidance=self._clean_for_speech(conv_text),
                    follow_up_suggestions=conv_followups,
                )

            abstention_msg = (
                "ABSTENÇÃO SEGURA: Não foram encontradas evidências nas bases oficiais auditadas "
                "(RENAME 2024, Programa Farmácia Popular do Brasil, REME-DF, Protocolos SISREG-DF ou Guia de Pré-Exames SUS-DF) "
                "de cobertura gratuita ou protocolo validado para os itens consultados. Consulte a farmácia ou o acolhimento da sua UBS."
            )
            state.agent_trace.append(
                "[Agente 4: Sintetizador] Abstenção segura acionada (score abaixo do limiar e sem match DCB)."
            )
            abstention_spoken = (
                "Não encontrei esse medicamento ou procedimento nas bases oficiais do SUS que consultei. "
                "Para sua segurança, confirme diretamente na farmácia ou no acolhimento da sua UBS se há protocolo ou cobertura específica na sua região."
            )
            return CitizenGuidanceResponse(
                primary_route="ABSTENCAO_FORA_ELENCO",
                sanitized_query=state.sanitized_input,
                detected_ra=state.detected_ra,
                is_clinical_block=False,
                abstained=True,
                audited_medications=[],
                sisreg_guidance=[],
                checklist_documents=[],
                validity_alerts=[],
                citations=[],
                retrieved_chunks=[],
                synthesized_guidance=abstention_msg,
                agent_trace=list(state.agent_trace),
                spoken_guidance=abstention_spoken,
                follow_up_suggestions=[
                    "Posso consultar outro exame ou medicamento?",
                    "Quais documentos levar para atendimento na UBS?",
                ],
            )

        norm_q = normalize_pt_text(state.sanitized_input)
        has_pre_exam_intent = any(cue in norm_q for cue in self._PRE_EXAM_INTENT_CUES)
        has_sisreg_scheduling = any(
            cue in norm_q for cue in self._SISREG_SCHEDULING_CUES
        )
        top_hit_is_pre_exam = bool(
            state.retrieved_hits
            and state.retrieved_hits[0].route_category
            in ("PRE_EXAME_PREPARO", "preparo_pre_exames")
        )

        # Determina rota primária preservando compatibilidade SISREG vs Pré-Exames
        if state.sisreg_items and not state.audited_medications:
            if has_pre_exam_intent or (
                top_hit_is_pre_exam and not has_sisreg_scheduling
            ):
                primary_route = "PRE_EXAME_PREPARO"
            else:
                primary_route = "SISREG_EXAME_CONSULTA"
        elif any(m.dispensation_route == "ALTO_CUSTO_CEAF" for m in state.audited_medications):
            primary_route = (
                "ALTO_CUSTO_CEAF"
                if len({m.dispensation_route for m in state.audited_medications}) == 1
                else "ROTEIRO_MISTO_MULTICANAL"
            )
        elif any(
            m.dispensation_route == "UBS_ATENCAO_PRIMARIA"
            for m in state.audited_medications
        ):
            primary_route = (
                "UBS_ATENCAO_PRIMARIA"
                if len({m.dispensation_route for m in state.audited_medications}) == 1
                else "ROTEIRO_MISTO_MULTICANAL"
            )
        elif any(m.dispensation_route == "HOSPITALAR" for m in state.audited_medications):
            primary_route = (
                "HOSPITALAR"
                if len({m.dispensation_route for m in state.audited_medications}) == 1
                else "ROTEIRO_MISTO_MULTICANAL"
            )
        elif state.audited_medications:
            primary_route = "FARMACIA_POPULAR"
        elif top_hit_is_pre_exam:
            primary_route = "PRE_EXAME_PREPARO"
        else:
            primary_route = (
                state.retrieved_hits[0].route_category
                if state.retrieved_hits
                else "GERAL"
            )

        # Consolida checklist documental sem duplicatas
        checklist: list[str] = []
        for med in state.audited_medications:
            for doc in med.required_documents:
                if doc not in checklist:
                    checklist.append(doc)
        for sis in state.sisreg_items:
            for doc in sis.required_documents:
                if doc not in checklist:
                    checklist.append(doc)

        # Alertas preventivos da Carteira Digital (RF08: 15 e 7 dias antes do vencimento)
        validity_alerts: list[str] = []
        for med in state.audited_medications:
            remaining = med.validity_days - state.days_since_emission
            if remaining <= 7:
                validity_alerts.append(
                    f"ALERTA CRÍTICO (<= 7 dias): A receita/LME de {med.dcb_name} ({med.concentration}) "
                    f"vence em {max(0, remaining)} dias (validade total: {med.validity_days} dias). "
                    "Agende renovação imediata!"
                )
            elif remaining <= 15:
                validity_alerts.append(
                    f"ALERTA PREVENTIVO (<= 15 dias): A receita/LME de {med.dcb_name} ({med.concentration}) "
                    f"vence em {remaining} dias (validade total: {med.validity_days} dias). "
                    "Providencie renovação da receita/LME."
                )
            else:
                validity_alerts.append(
                    f"VIGÊNCIA ATIVA: Receita de {med.dcb_name} válida por {med.validity_days} dias."
                )

        with trace_operation("agente_4_sintetizador_cidadao") as tr:
            citations: list[str] = []
            allowed_ids: set[str] = set()
            for hit in state.retrieved_hits:
                cit = f"[Fonte: {hit.chunk_id} | {hit.document_title}, p. {hit.page_number}]"
                allowed_ids.add(hit.chunk_id)
                allowed_ids.add(hit.source_id)
                if cit not in citations:
                    citations.append(cit)
            for med in state.audited_medications:
                if med.source_citation not in citations:
                    citations.append(med.source_citation)
                if "|" in med.source_citation:
                    allowed_ids.add(med.source_citation.split(":", 1)[1].split("|", 1)[0].strip())
            for sis in state.sisreg_items:
                if sis.source_citation not in citations:
                    citations.append(sis.source_citation)
                if "|" in sis.source_citation:
                    allowed_ids.add(sis.source_citation.split(":", 1)[1].split("|", 1)[0].strip())

            # Constrói texto sintetizado claro e fiel às evidências (núcleo determinístico)
            parts: list[str] = []
            for med in state.audited_medications:
                parts.append(
                    f"• {med.dcb_name} ({med.concentration}) [{med.rename_component}]: "
                    f"Retirada em {med.where_to_collect} Documentos exigidos: {', '.join(med.required_documents)}. "
                    f"Validade da receita/LME: {med.validity_days} dias {med.source_citation}."
                )
            for sis in state.sisreg_items:
                if primary_route == "PRE_EXAME_PREPARO" and sis.preparation_tips:
                    parts.append(
                        f"• {sis.procedure_name} [Preparo Pré-Exame SUS-DF]: "
                        f"{' '.join(sis.preparation_tips)} "
                        f"Documentos para levar: {', '.join(sis.required_documents)} {sis.source_citation}."
                    )
                else:
                    parts.append(
                        f"• {sis.procedure_name} [Regulação SISREG III]: Solicitar na {sis.regulation_channel}. "
                        f"Critério: {sis.priority_rule}. Documentos exigidos: {', '.join(sis.required_documents)} "
                        f"{sis.source_citation}."
                    )
            for note in state.normative_notes:
                if note not in parts:
                    parts.append(note)
            if not parts and state.retrieved_hits:
                top_hit = state.retrieved_hits[0]
                parts.append(
                    f"{top_hit.text} [Fonte: {top_hit.chunk_id} | {top_hit.document_title}, p. {top_hit.page_number}]"
                )

            deterministic_synthesized = "\n".join(parts)
            synthesized = deterministic_synthesized

            if not isinstance(self.generator_port, DeterministicCitizenGenerator):
                try:
                    candidate = self.generator_port.generate(
                        state.sanitized_input, deterministic_synthesized
                    )
                except Exception as exc:
                    if self.strict_generator:
                        raise RuntimeError(
                            f"Falha no GeneratorPort em modo estrito (ADR 0004): {exc}"
                        ) from exc
                    candidate = deterministic_synthesized

                cand_pii = self.guardrail_port.mask(candidate).detected_pii_types
                cand_check = validar_saida(
                    candidate,
                    ids_contexto=allowed_ids,
                    detected_pii_types=cand_pii,
                )
                if cand_check.aprovada and candidate.strip():
                    synthesized = candidate.strip()
                    if citations and "[Fonte:" not in synthesized:
                        synthesized = f"{synthesized}\nReferências oficiais: {' '.join(citations)}"
                elif self.strict_generator:
                    raise RuntimeError(
                        f"Saída LLM bloqueada por validar_saida: {cand_check.motivos}"
                    )

            spoken_guidance, follow_ups = self._build_spoken_and_followups(
                state=state,
                primary_route=primary_route,
                checklist=checklist,
                validity_alerts=validity_alerts,
                synthesized_text=synthesized,
            )
            # Portão de validação de saída (OWASP LLM02/LLM05/LLM09) antes da entrega ao cidadão
            spoken_pii = self.guardrail_port.mask(spoken_guidance).detected_pii_types
            out_check = validar_saida(
                spoken_guidance,
                ids_contexto=allowed_ids,
                detected_pii_types=spoken_pii,
            )
            if not out_check.aprovada:
                spoken_guidance = (
                    "Encontrei orientações administrativas nas bases oficiais do SUS para sua consulta. "
                    "Confira o roteiro documental na tela e confirme detalhes com sua UBS."
                )

        state.agent_trace.append(
            f"[Agente 4: Sintetizador] Roteiro Cidadão gerado com rota={primary_route} "
            f"e {len(citations)} citações ({tr.elapsed_ms:.1f} ms)."
        )

        return CitizenGuidanceResponse(
            primary_route=primary_route,
            sanitized_query=state.sanitized_input,
            detected_ra=state.detected_ra,
            is_clinical_block=False,
            abstained=False,
            audited_medications=list(state.audited_medications),
            sisreg_guidance=list(state.sisreg_items),
            checklist_documents=checklist,
            validity_alerts=validity_alerts,
            citations=citations,
            retrieved_chunks=list(state.retrieved_hits),
            synthesized_guidance=synthesized,
            agent_trace=list(state.agent_trace),
            spoken_guidance=spoken_guidance,
            follow_up_suggestions=follow_ups,
        )

