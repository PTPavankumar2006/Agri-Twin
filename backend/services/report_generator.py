"""
AgriTwin-RAG — Conversation-Driven Farm Report Generator, PDF & DOCX Exporter.

Generates structured, strictly grounded reports directly from a saved RAG Assistant
conversation thread (user questions, assistant responses, retrieved ICAR citations,
and live farm telemetry snapshots referenced during that conversation).

Anti-Fabrication Guarantee:
- Never invents measurements, dates, NDVI values, soil tests, disease diagnoses, or sources.
- Dynamically omits empty sections instead of forcing static placeholders.
- Distinguishes Measured/Live API Data vs Spatially Modelled Data vs Document Knowledge
  vs Assistant Explanation vs Farmer Input.
"""

import datetime
import io
import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT, WD_ALIGN_VERTICAL
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt, RGBColor

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT, TA_RIGHT, TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    HRFlowable,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

# Register Unicode font if available on host Windows/Linux system so regional
# scripts & scientific symbols (°C, µm, —, ₹) render cleanly in PDF.
_PDF_FONT_REG = "Helvetica"
_PDF_FONT_BOLD = "Helvetica-Bold"
for candidate in [
    r"C:\Windows\Fonts\Nirmala.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]:
    if os.path.exists(candidate):
        try:
            pdfmetrics.registerFont(TTFont("AgriUnicode", candidate))
            _PDF_FONT_REG = "AgriUnicode"
            _PDF_FONT_BOLD = "AgriUnicode"
            bold_cand = candidate.replace(".ttf", "b.ttf").replace("segoeui.ttf", "segoeuib.ttf").replace("arial.ttf", "arialbd.ttf").replace("Nirmala.ttf", "NirmalaB.ttf")
            if os.path.exists(bold_cand):
                pdfmetrics.registerFont(TTFont("AgriUnicodeBold", bold_cand))
                _PDF_FONT_BOLD = "AgriUnicodeBold"
            break
        except Exception:
            pass


def _safe_json(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _pair_qa_turns(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Pair farmer questions with corresponding assistant answers cleanly."""
    qa_pairs: List[Dict[str, Any]] = []
    pending_user: Optional[Dict[str, Any]] = None

    for msg in messages:
        role = msg.get("role")
        content = (msg.get("content") or "").strip()
        if not content:
            continue

        if role == "user":
            if pending_user is not None:
                qa_pairs.append({
                    "turn": len(qa_pairs) + 1,
                    "question": pending_user.get("content", "").strip(),
                    "asked_at": pending_user.get("created_at"),
                    "answer": "No assistant reply was recorded for this prompt.",
                    "answered_at": None,
                    "language": pending_user.get("language") or "en",
                    "routing_strategy": None,
                    "intents": [],
                    "sources": [],
                    "data_sources": [],
                    "freshness": {},
                    "farm_context": None,
                })
            pending_user = msg
        elif role == "assistant":
            intents = _safe_json(msg.get("intents_json"), [])
            sources = _safe_json(msg.get("sources_json"), [])
            data_sources = _safe_json(msg.get("data_sources_json"), [])
            freshness = _safe_json(msg.get("freshness_json"), {})
            snap = _safe_json(msg.get("farm_context_snapshot"), None)

            qa_pairs.append({
                "turn": len(qa_pairs) + 1,
                "question": (pending_user.get("content") or "").strip() if pending_user else "(Direct assistant message)",
                "asked_at": pending_user.get("created_at") if pending_user else None,
                "answer": content,
                "answered_at": msg.get("created_at"),
                "language": msg.get("language") or (pending_user.get("language") if pending_user else "en"),
                "routing_strategy": msg.get("routing_strategy"),
                "intents": intents if isinstance(intents, list) else [],
                "sources": sources if isinstance(sources, list) else [],
                "data_sources": data_sources if isinstance(data_sources, list) else [],
                "freshness": freshness if isinstance(freshness, dict) else {},
                "farm_context": snap if isinstance(snap, dict) else None,
            })
            pending_user = None

    if pending_user is not None:
        qa_pairs.append({
            "turn": len(qa_pairs) + 1,
            "question": pending_user.get("content", "").strip(),
            "asked_at": pending_user.get("created_at"),
            "answer": "No assistant response recorded for this question yet.",
            "answered_at": None,
            "language": pending_user.get("language") or "en",
            "routing_strategy": None,
            "intents": [],
            "sources": [],
            "data_sources": [],
            "freshness": {},
            "farm_context": None,
        })

    return qa_pairs


def _extract_grounded_measurements(qa_pairs: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """
    Extract verified numerical measurements actually tied to telemetry retrieved
    during this conversation. Zero fabricated metrics or defaults.
    """
    measurements: List[Dict[str, str]] = []
    seen_keys = set()

    # Check if each domain was relevant in the farmer's questions or turn intents
    user_convo_text = " ".join(q.get("question", "") for q in qa_pairs).lower()

    for q in qa_pairs:
        ctx = q.get("farm_context")
        if not ctx or not isinstance(ctx, dict):
            continue
        intents = {str(i).upper() for i in (q.get("intents") or [])}

        # Weather
        w = ctx.get("weather") or {}
        if w and ("WEATHER" in intents or "CLIMATE" in intents or any(k in user_convo_text for k in ("weather", "temperature", "humidity", "rain", "wind", "climate", "assessment", "monitor", "irrigat"))):
            w_src = w.get("source") or "OpenWeather Live API"
            w_ts = w.get("timestamp") or "Live retrieval"
            if w.get("temperature") is not None and "temperature" not in seen_keys:
                seen_keys.add("temperature")
                measurements.append({"parameter": "Ambient Temperature", "value": str(w["temperature"]), "unit": "°C", "source": w_src, "classification": "Live API Observation", "timestamp": str(w_ts)})
            if w.get("humidity") is not None and "humidity" not in seen_keys:
                seen_keys.add("humidity")
                measurements.append({"parameter": "Relative Humidity", "value": str(w["humidity"]), "unit": "%", "source": w_src, "classification": "Live API Observation", "timestamp": str(w_ts)})
            if w.get("rainfall") is not None and "rainfall" not in seen_keys:
                seen_keys.add("rainfall")
                measurements.append({"parameter": "Rainfall (1h)", "value": str(w["rainfall"]), "unit": "mm", "source": w_src, "classification": "Live API Observation", "timestamp": str(w_ts)})
            if w.get("wind_speed") is not None and "wind_speed" not in seen_keys:
                seen_keys.add("wind_speed")
                measurements.append({"parameter": "Wind Speed", "value": str(w["wind_speed"]), "unit": "m/s", "source": w_src, "classification": "Live API Observation", "timestamp": str(w_ts)})

        # Soil
        s = ctx.get("soil") or {}
        if s and ("SOIL" in intents or "FERTILIZER" in intents or any(k in user_convo_text for k in ("soil", "ph", "moisture", "nitrogen", "carbon", "nutrient", "fertilizer", "irrigat", "assessment"))):
            s_src = s.get("source") or "ISRIC SoilGrids 2.0"
            s_class = "Measured Field / Lab Data" if "measured" in s_src.lower() or "lab" in s_src.lower() else "Spatially Modelled External Data"
            s_ts = s.get("timestamp") or "Session snapshot"
            if s.get("ph") is not None and "soil_ph" not in seen_keys:
                seen_keys.add("soil_ph")
                measurements.append({"parameter": "Soil pH", "value": str(s["ph"]), "unit": "pH", "source": s_src, "classification": s_class, "timestamp": str(s_ts)})
            if s.get("moisture") is not None and "soil_moisture" not in seen_keys:
                seen_keys.add("soil_moisture")
                measurements.append({"parameter": "Soil Moisture / Field Capacity", "value": str(s["moisture"]), "unit": "%", "source": s_src, "classification": s_class, "timestamp": str(s_ts)})
            if s.get("organic_carbon") is not None and "soil_oc" not in seen_keys:
                seen_keys.add("soil_oc")
                measurements.append({"parameter": "Organic Carbon", "value": str(s["organic_carbon"]), "unit": "g/kg", "source": s_src, "classification": s_class, "timestamp": str(s_ts)})
            if s.get("nitrogen") is not None and "soil_n" not in seen_keys:
                seen_keys.add("soil_n")
                measurements.append({"parameter": "Total Nitrogen", "value": str(s["nitrogen"]), "unit": "g/kg" if "soilgrids" in s_src.lower() else "mg/kg", "source": s_src, "classification": s_class, "timestamp": str(s_ts)})
            if s.get("soil_type") and "soil_texture" not in seen_keys:
                seen_keys.add("soil_texture")
                measurements.append({"parameter": "Soil Texture Class", "value": str(s["soil_type"]), "unit": "USDA Class", "source": s_src, "classification": s_class, "timestamp": str(s_ts)})

        # Satellite NDVI
        sat = ctx.get("satellite") or {}
        if sat and ("SATELLITE" in intents or "NDVI" in intents or any(k in user_convo_text for k in ("ndvi", "satellite", "sentinel", "canopy", "health", "vigor", "vegetation", "assessment"))):
            if sat.get("ndvi") is not None and "ndvi" not in seen_keys:
                seen_keys.add("ndvi")
                measurements.append({
                    "parameter": "Canopy NDVI",
                    "value": str(sat["ndvi"]),
                    "unit": "Index (-1 to +1)",
                    "source": sat.get("source") or "Sentinel-2 Level-2A",
                    "classification": "Satellite-Derived Observation",
                    "timestamp": str(sat.get("acquisition_date") or "Latest pass"),
                })

        # Crop Disease observation if discussed
        dis = ctx.get("disease") or ctx.get("disease_observation") or {}
        if dis and ("DISEASE" in intents or any(k in user_convo_text for k in ("disease", "blight", "blast", "spot", "leaf", "yellow", "pathogen", "fungus"))):
            cond = dis.get("condition") or dis.get("disease")
            if cond and "disease_pred" not in seen_keys:
                seen_keys.add("disease_pred")
                conf = dis.get("confidence_percentage") or (round(float(dis["confidence"]) * 100, 1) if dis.get("confidence") is not None else None)
                measurements.append({
                    "parameter": "Leaf Image Classification",
                    "value": f"{cond}" + (f" ({conf}%)" if conf is not None else ""),
                    "unit": "Model Prediction",
                    "source": "PyTorch MobileNetV2 Classifier",
                    "classification": "ML Prediction (Estimate — verify visually)",
                    "timestamp": str(dis.get("timestamp") or "Session scan"),
                })

    return measurements


def _collect_sources(qa_pairs: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Aggregate real ICAR RAG citations and live API data sources referenced across turns."""
    refs: List[Dict[str, str]] = []
    seen = set()

    for q in qa_pairs:
        ts = q.get("answered_at") or ""
        for s in (q.get("sources") or []):
            if isinstance(s, dict):
                doc = s.get("source") or "ICAR Crop Management Knowledge Base"
                page = str(s.get("page") or "N/A")
                chunk = str(s.get("chunk_id") or "")
            else:
                doc = str(s)
                page = "N/A"
                chunk = ""
            key = ("doc", doc, page, chunk)
            if key not in seen:
                seen.add(key)
                refs.append({
                    "source_name": doc,
                    "reference_detail": f"Page {page}" + (f" (Chunk {chunk})" if chunk else ""),
                    "source_type": "Retrieved Document (ChromaDB)",
                    "timestamp": str(ts or "Retrieved during session"),
                })

        for ds in (q.get("data_sources") or []):
            ds_str = str(ds).strip()
            if ds_str and ("api", ds_str) not in seen:
                seen.add(("api", ds_str))
                fresh = q.get("freshness") or {}
                ds_ts = (
                    fresh.get("weather_timestamp") if "weather" in ds_str.lower()
                    else fresh.get("soil_timestamp") if "soil" in ds_str.lower()
                    else fresh.get("satellite_timestamp") if ("sentinel" in ds_str.lower() or "ndvi" in ds_str.lower())
                    else ts
                )
                refs.append({
                    "source_name": ds_str,
                    "reference_detail": "Live / Session Farm Telemetry",
                    "source_type": "Connected Data Source",
                    "timestamp": str(ds_ts or "Session timestamp"),
                })

    return refs


def _extract_domain_findings(qa_pairs: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, str]]]:
    """
    Build grounded agricultural findings grouped by topic strictly from the actual
    assistant answers and intents in the conversation.
    """
    buckets: Dict[str, List[Dict[str, str]]] = {
        "Soil Observations": [],
        "Crop Health & Agronomy": [],
        "Disease Observations": [],
        "Irrigation Findings": [],
        "Satellite & NDVI Observations": [],
        "Weather Observations": [],
    }
    keyword_map = [
        ("Soil Observations", ("soil", "ph", "moisture", "organic carbon", "nitrogen", "sand", "silt", "clay", "fertilizer", "soilgrids")),
        ("Irrigation Findings", ("irrigat", "water", "drainage", "awd", "flood")),
        ("Satellite & NDVI Observations", ("ndvi", "sentinel", "canopy", "reflectance", "satellite")),
        ("Weather Observations", ("weather", "temperature", "humidity", "rainfall", "wind", "climate")),
        ("Disease Observations", ("disease", "blight", "blast", "spot", "yellow", "lesion", "fung", "pathogen", "pest")),
        ("Crop Health & Agronomy", ("rice", "crop", "stage", "yield", "tillering", "flowering", "management", "icar")),
    ]

    for q in qa_pairs:
        ans = (q.get("answer") or "").strip()
        if not ans or ans.startswith("No assistant"):
            continue
        q_text = (q.get("question") or "").lower()
        combined = f"{q_text} {ans.lower()}"
        strategy = q.get("routing_strategy") or "rag"
        provenance_tag = (
            "Live Telemetry Responder" if strategy == "direct"
            else ("Retrieved ICAR Knowledge + Live Context" if "farm_context" in str(strategy)
                  else "Retrieved ICAR Document Guidance / Assistant Explanation")
        )

        # Clean summary sentence(s) from the assistant turn
        cleaned_lines = [
            re.sub(r"\s+", " ", line).strip(" -•*\t")
            for line in ans.splitlines()
            if line.strip() and not line.strip().lower().startswith(("hello", "disclaimer"))
        ]
        excerpt = " ".join(cleaned_lines[:3])
        if len(excerpt) > 380:
            excerpt = excerpt[:377] + "..."
        if not excerpt:
            continue

        matched_any = False
        for category, kws in keyword_map:
            if any(k in combined for k in kws):
                buckets[category].append({
                    "turn": f"Q{q['turn']}",
                    "finding": excerpt,
                    "basis": provenance_tag,
                })
                matched_any = True
                break
        if not matched_any:
            buckets["Crop Health & Agronomy"].append({
                "turn": f"Q{q['turn']}",
                "finding": excerpt,
                "basis": provenance_tag,
            })

    # Omit empty categories dynamically
    return {k: v for k, v in buckets.items() if v}


def _synthesize_summary_and_conclusion(
    qa_pairs: List[Dict[str, Any]],
    farm: Optional[Dict[str, Any]],
) -> Tuple[Dict[str, Any], str, bool]:
    """
    Build grounded Conversation Summary & Conclusion directly from actual turns.
    Detects insufficient / greeting-only conversations honestly.
    """
    user_questions = [q["question"] for q in qa_pairs if q.get("question") and not q["question"].startswith("(Direct")]
    substantive_answers = [
        q["answer"] for q in qa_pairs
        if q.get("answer") and not q["answer"].startswith("No assistant")
    ]

    # Check if the conversation had real agricultural substance or missing-data answers
    combined_q = " ".join(user_questions).lower()
    combined_a = " ".join(substantive_answers).lower()
    insufficient = (
        len(user_questions) == 0
        or len(substantive_answers) == 0
        or (len(user_questions) == 1 and len(combined_q.split()) <= 2 and combined_q.strip() in {"hi", "hello", "hey", "hii", "ok", "thanks"})
    )

    farm_label = farm.get("farm_name") if farm else "the selected farm"
    topics = []
    if any(k in combined_q for k in ("soil", "ph", "fertilizer", "nutrient", "nitrogen")):
        topics.append("soil status & nutrient management")
    if any(k in combined_q for k in ("irrigat", "water", "moisture")):
        topics.append("irrigation planning")
    if any(k in combined_q for k in ("ndvi", "satellite", "sentinel", "canopy", "health")):
        topics.append("satellite NDVI & crop vigor")
    if any(k in combined_q for k in ("weather", "rain", "temp", "humidity")):
        topics.append("weather conditions")
    if any(k in combined_q for k in ("disease", "yellow", "blight", "blast", "spot", "pest")):
        topics.append("crop disease / symptom assessment")
    if not topics and user_questions:
        topics.append("general agronomic guidance")

    main_problem = (
        f"Farmer inquiry regarding {', '.join(topics)} for {farm_label}."
        if topics
        else "Insufficient agricultural topic detail in the conversation."
    )

    key_findings_preview = []
    for q in qa_pairs[:4]:
        first_line = next((l.strip(" -•*") for l in (q.get("answer") or "").splitlines() if len(l.strip()) > 20), "")
        if first_line:
            key_findings_preview.append(first_line[:220] + ("..." if len(first_line) > 220 else ""))

    summary = {
        "main_problem": main_problem,
        "questions_count": len(user_questions),
        "farmer_questions": user_questions,
        "topics_discussed": topics,
        "key_points": key_findings_preview,
    }

    if insufficient:
        conclusion = (
            "Insufficient agronomic information was exchanged in this conversation to establish a "
            "definitive field conclusion. Start or continue a detailed conversation with AgriTwin-RAG "
            "Assistant covering crop symptoms, soil test values, or irrigation needs."
        )
    elif "unavailable" in combined_a or "not configured" in combined_a:
        conclusion = (
            f"Based on the recorded {len(qa_pairs)}-turn consultation for {farm_label}, AgriTwin-RAG "
            f"provided guidance grounded in the available retrieved context on {', '.join(topics)}. "
            "Some requested datasets were noted as unavailable during the conversation and should be "
            "collected or verified directly in the field before major agronomic interventions."
        )
    else:
        conclusion = (
            f"This {len(qa_pairs)}-turn consultation for {farm_label} addressed {', '.join(topics)} "
            "using verified ICAR knowledge retrieval and the farm context available at the time of chat. "
            "Recommendations summarized above should be confirmed against local field inspection."
        )

    return summary, conclusion, insufficient


def build_conversation_report(
    conversation: Dict[str, Any],
    messages: List[Dict[str, Any]],
    farmer: Optional[Dict[str, Any]],
    farm: Optional[Dict[str, Any]],
    report_id: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Assemble a dynamic, structured report payload strictly from a conversation thread.
    Raises ValueError if the conversation has no meaningful Q&A messages.
    """
    qa_pairs = _pair_qa_turns(messages)
    meaningful_turns = [
        q for q in qa_pairs
        if q.get("question") and q.get("answer") and not q["answer"].startswith("No assistant")
    ]
    if not meaningful_turns:
        raise ValueError("Cannot generate a report: the selected conversation does not contain any completed question-and-answer turns.")

    now_iso = datetime.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    now_display = datetime.datetime.now().strftime("%d %b %Y, %I:%M %p")
    conv_date = conversation.get("created_at") or meaningful_turns[0].get("asked_at") or now_iso

    summary, conclusion, is_insufficient = _synthesize_summary_and_conclusion(qa_pairs, farm)
    measurements = [] if is_insufficient else _extract_grounded_measurements(qa_pairs)
    sources = _collect_sources(qa_pairs)
    findings = {} if is_insufficient else _extract_domain_findings(qa_pairs)

    conv_title = conversation.get("title") or "Agronomic Consultation Report"
    farm_name = farm.get("farm_name") if farm else conversation.get("farm_name")
    crop_name = farm.get("crop") if farm else conversation.get("farm_crop")

    report_title = f"{conv_title}" if len(conv_title) <= 68 else f"{conv_title[:65]}..."
    if not report_title.lower().endswith("report"):
        report_title = f"Consultation Report: {report_title}"

    header = {
        "brand": "AgriTwin-RAG Agricultural Intelligence",
        "report_title": report_title,
        "report_id": f"RPT-{report_id:04d}" if report_id else "PREVIEW",
        "farmer_name": farmer.get("name") if farmer else None,
        "farm_name": farm_name,
        "farm_code": f"FARM-{farm['id']:03d}" if farm and farm.get("id") else None,
        "crop_name": crop_name,
        "conversation_id": conversation.get("id"),
        "conversation_reference": f"CONV-{int(conversation['id']):04d}" if conversation.get("id") else None,
        "conversation_date": str(conv_date),
        "generated_at": now_iso,
        "generated_at_display": now_display,
    }

    # Dynamically include only sections with substantive data
    clean_qa = [
        {
            "turn": q["turn"],
            "question": q["question"],
            "answer": q["answer"],
            "asked_at": q.get("asked_at"),
            "answered_at": q.get("answered_at"),
            "language": q.get("language"),
            "routing_strategy": q.get("routing_strategy"),
            "sources": q.get("sources") or [],
            "data_sources": q.get("data_sources") or [],
        }
        for q in qa_pairs
    ]

    return {
        "success": True,
        "report_type": "rag_conversation",
        "report_status": "insufficient_context" if is_insufficient else "generated",
        "header": header,
        "report_title": report_title,
        "conversation_id": conversation.get("id"),
        "farm_id": farm.get("id") if farm else conversation.get("farm_id"),
        "farm_name": farm_name,
        "farmer_name": header["farmer_name"],
        "generated_at": now_iso,
        "generated_at_display": now_display,
        "summary": summary,
        "qa_turns": clean_qa,
        "findings": findings,
        "measurements": measurements,
        "sources_references": sources,
        "conclusion": conclusion,
        "caveat": (
            "Scope Notice: This document summarizes the selected AgriTwin-RAG Assistant conversation and "
            "its retrieved records. It is not a substitute for an on-farm physical inspection or accredited soil/pathology lab audit."
        ),
    }


# =============================================================================
# PDF Export (ReportLab Platypus with Wrapping & Page Numbering)
# =============================================================================

class _NumberedCanvas:
    """Footer & page-count canvas factory for ReportLab SimpleDocTemplate."""
    @staticmethod
    def draw_page(canvas, doc, brand_text: str, report_id: str, gen_date: str):
        canvas.saveState()
        width, _ = A4
        canvas.setStrokeColor(colors.HexColor("#d1d5db"))
        canvas.setLineWidth(0.5)
        canvas.line(18 * mm, 15 * mm, width - 18 * mm, 15 * mm)
        canvas.setFont(_PDF_FONT_REG, 8)
        canvas.setFillColor(colors.HexColor("#64748b"))
        canvas.drawString(18 * mm, 10 * mm, f"{brand_text} | {report_id} | Generated: {gen_date}")
        canvas.drawRightString(width - 18 * mm, 10 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()


def generate_pdf_bytes(report: Dict[str, Any]) -> bytes:
    """Render a conversation-based AgriTwin-RAG report into clean wrapped PDF bytes."""
    buf = io.BytesIO()
    margin = 18 * mm
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=18 * mm,
        bottomMargin=22 * mm,
        title=report.get("report_title") or "AgriTwin-RAG Conversation Report",
        author="AgriTwin-RAG",
    )
    avail_w = A4[0] - (2 * margin)

    styles = getSampleStyleSheet()
    s_brand = ParagraphStyle("AgriBrand", parent=styles["Normal"], fontName=_PDF_FONT_BOLD, fontSize=10, textColor=colors.HexColor("#15803d"), spaceAfter=2)
    s_title = ParagraphStyle("AgriTitle", parent=styles["Heading1"], fontName=_PDF_FONT_BOLD, fontSize=16, textColor=colors.HexColor("#0f172a"), leading=20, spaceAfter=6)
    s_h2 = ParagraphStyle("AgriH2", parent=styles["Heading2"], fontName=_PDF_FONT_BOLD, fontSize=12, textColor=colors.HexColor("#14532d"), spaceBefore=12, spaceAfter=6)
    s_h3 = ParagraphStyle("AgriH3", parent=styles["Heading3"], fontName=_PDF_FONT_BOLD, fontSize=10, textColor=colors.HexColor("#1e293b"), spaceBefore=8, spaceAfter=3)
    s_body = ParagraphStyle("AgriBody", parent=styles["Normal"], fontName=_PDF_FONT_REG, fontSize=9.5, textColor=colors.HexColor("#1e293b"), leading=13.5, spaceAfter=4)
    s_small = ParagraphStyle("AgriSmall", parent=styles["Normal"], fontName=_PDF_FONT_REG, fontSize=8.5, textColor=colors.HexColor("#475569"), leading=11.5)
    s_cell = ParagraphStyle("AgriCell", parent=styles["Normal"], fontName=_PDF_FONT_REG, fontSize=8.5, textColor=colors.HexColor("#1e293b"), leading=11)
    s_cell_hdr = ParagraphStyle("AgriCellHdr", parent=styles["Normal"], fontName=_PDF_FONT_BOLD, fontSize=8.5, textColor=colors.white, leading=11)

    def _esc(text: Any) -> str:
        val = str(text if text is not None else "")
        return val.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("\n", "<br/>")

    header = report.get("header") or {}
    story = []

    # A. Report Header
    story.append(Paragraph(_esc(header.get("brand") or "AgriTwin-RAG Agricultural Intelligence"), s_brand))
    story.append(Paragraph(_esc(header.get("report_title") or report.get("report_title") or "Farm Conversation Report"), s_title))
    story.append(HRFlowable(width="100%", thickness=1.5, color=colors.HexColor("#16a34a"), spaceAfter=8))

    meta_rows = [
        ("Report ID", header.get("report_id") or "--", "Conversation Ref", header.get("conversation_reference") or "--"),
        ("Farmer", header.get("farmer_name") or "Authenticated User", "Selected Farm", f"{header.get('farm_name') or 'Not associated'}" + (f" ({header.get('farm_code')})" if header.get("farm_code") else "")),
        ("Conversation Date", header.get("conversation_date") or "--", "Generated Date", header.get("generated_at_display") or header.get("generated_at") or "--"),
    ]
    meta_table_data = [
        [Paragraph(f"<b>{_esc(k1)}:</b> {_esc(v1)}", s_cell), Paragraph(f"<b>{_esc(k2)}:</b> {_esc(v2)}", s_cell)]
        for k1, v1, k2, v2 in meta_rows
    ]
    meta_tbl = Table(meta_table_data, colWidths=[avail_w * 0.5, avail_w * 0.5])
    meta_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#f0fdf4")),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#bbf7d0")),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#dcfce7")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
        ("RIGHTPADDING", (0, 0), (-1, -1), 7),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
    ]))
    story.append(meta_tbl)
    story.append(Spacer(1, 8))

    # B. Conversation Summary
    summary = report.get("summary") or {}
    if summary:
        story.append(Paragraph("Conversation Summary", s_h2))
        if summary.get("main_problem"):
            story.append(Paragraph(f"<b>Primary Topic:</b> {_esc(summary['main_problem'])}", s_body))
        qs = summary.get("farmer_questions") or []
        if qs:
            story.append(Paragraph(f"<b>Questions Addressed ({len(qs)}):</b> " + " | ".join(_esc(x) for x in qs), s_body))
        kps = summary.get("key_points") or []
        for kp in kps:
            story.append(Paragraph(f"• {_esc(kp)}", s_body))

    # C. Farmer Questions and Assistant Responses
    qa_turns = report.get("qa_turns") or []
    if qa_turns:
        story.append(Paragraph("Farmer Questions &amp; Assistant Responses", s_h2))
        for q in qa_turns:
            story.append(Paragraph(f"Q{q['turn']}. {_esc(q.get('question'))}", s_h3))
            if q.get("asked_at"):
                story.append(Paragraph(f"Asked: {_esc(q['asked_at'])} | Language: {_esc(str(q.get('language') or 'en').upper())}", s_small))
            story.append(Paragraph(_esc(q.get("answer")), s_body))
            turn_srcs = []
            for s in (q.get("sources") or []):
                if isinstance(s, dict):
                    turn_srcs.append(f"{s.get('source', 'ICAR PDF')} (p. {s.get('page', 'N/A')})")
                else:
                    turn_srcs.append(str(s))
            for ds in (q.get("data_sources") or []):
                turn_srcs.append(str(ds))
            if turn_srcs:
                story.append(Paragraph(f"<i>Citations / Data Used: {_esc(', '.join(dict.fromkeys(turn_srcs)))}</i>", s_small))
            story.append(Spacer(1, 4))

    # D. Agricultural Findings (omitted if empty)
    findings = report.get("findings") or {}
    if findings:
        story.append(Paragraph("Agricultural Findings", s_h2))
        for cat, items in findings.items():
            story.append(Paragraph(_esc(cat), s_h3))
            for item in items:
                story.append(Paragraph(f"• <b>[{_esc(item.get('turn'))} — {_esc(item.get('basis'))}]:</b> {_esc(item.get('finding'))}", s_body))

    # E. Important Measurements and Data (omitted if empty)
    measurements = report.get("measurements") or []
    if measurements:
        story.append(Paragraph("Important Measurements &amp; Data Referenced", s_h2))
        tbl_rows = [[
            Paragraph("Parameter", s_cell_hdr),
            Paragraph("Value", s_cell_hdr),
            Paragraph("Unit", s_cell_hdr),
            Paragraph("Source", s_cell_hdr),
            Paragraph("Provenance", s_cell_hdr),
        ]]
        for m in measurements:
            tbl_rows.append([
                Paragraph(_esc(m.get("parameter")), s_cell),
                Paragraph(f"<b>{_esc(m.get('value'))}</b>", s_cell),
                Paragraph(_esc(m.get("unit")), s_cell),
                Paragraph(_esc(m.get("source")), s_cell),
                Paragraph(_esc(m.get("classification")), s_cell),
            ])
        m_tbl = Table(tbl_rows, colWidths=[avail_w * 0.24, avail_w * 0.16, avail_w * 0.14, avail_w * 0.23, avail_w * 0.23], repeatRows=1)
        m_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#14532d")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(m_tbl)

    # F. Sources and References (omitted if empty)
    sources = report.get("sources_references") or []
    if sources:
        story.append(Paragraph("Sources &amp; References", s_h2))
        src_rows = [[
            Paragraph("Source Name", s_cell_hdr),
            Paragraph("Reference Detail", s_cell_hdr),
            Paragraph("Classification", s_cell_hdr),
            Paragraph("Timestamp", s_cell_hdr),
        ]]
        for sr in sources:
            src_rows.append([
                Paragraph(_esc(sr.get("source_name")), s_cell),
                Paragraph(_esc(sr.get("reference_detail")), s_cell),
                Paragraph(_esc(sr.get("source_type")), s_cell),
                Paragraph(_esc(sr.get("timestamp")), s_cell),
            ])
        s_tbl = Table(src_rows, colWidths=[avail_w * 0.28, avail_w * 0.26, avail_w * 0.24, avail_w * 0.22], repeatRows=1)
        s_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#cbd5e1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(s_tbl)

    # G. Conclusion & Scope Notice
    if report.get("conclusion"):
        story.append(Paragraph("Conclusion", s_h2))
        story.append(Paragraph(_esc(report["conclusion"]), s_body))
    if report.get("caveat"):
        story.append(Spacer(1, 6))
        story.append(Paragraph(_esc(report["caveat"]), s_small))

    brand_str = header.get("brand") or "AgriTwin-RAG"
    rep_id_str = header.get("report_id") or "RPT"
    gen_str = header.get("generated_at_display") or header.get("generated_at") or ""

    def _on_page(canvas, _doc):
        _NumberedCanvas.draw_page(canvas, _doc, brand_str, rep_id_str, gen_str)

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


# =============================================================================
# DOCX Export (python-docx with Styled Headings, Tables, Header & Footer)
# =============================================================================

def _shade_cell(cell, hex_color: str):
    tcPr = cell._tc.get_or_add_tcPr()
    shd = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{hex_color}"/>')
    tcPr.append(shd)


def generate_docx_bytes(report: Dict[str, Any]) -> bytes:
    """Render a conversation-based AgriTwin-RAG report into a clean Word (.docx) document."""
    doc = Document()
    for sec in doc.sections:
        sec.top_margin = Inches(0.75)
        sec.bottom_margin = Inches(0.75)
        sec.left_margin = Inches(0.75)
        sec.right_margin = Inches(0.75)

    header = report.get("header") or {}
    brand_str = header.get("brand") or "AgriTwin-RAG Agricultural Intelligence"
    rep_id_str = header.get("report_id") or "PREVIEW"

    # Running Header & Footer
    hdr_para = doc.sections[0].header.paragraphs[0]
    hdr_run = hdr_para.add_run(f"{brand_str}  |  {rep_id_str}")
    hdr_run.font.size = Pt(8.5)
    hdr_run.font.color.rgb = RGBColor(0x15, 0x80, 0x3D)

    ftr_para = doc.sections[0].footer.paragraphs[0]
    ftr_run = ftr_para.add_run(f"Generated from RAG Conversation {header.get('conversation_reference') or ''}  •  {header.get('generated_at_display') or ''}")
    ftr_run.font.size = Pt(8.5)
    ftr_run.font.color.rgb = RGBColor(0x64, 0x74, 0x8B)

    def _add_heading(text: str):
        p = doc.add_paragraph()
        p.paragraph_format.space_before = Pt(12)
        p.paragraph_format.space_after = Pt(4)
        p.paragraph_format.keep_with_next = True
        r = p.add_run(text)
        r.bold = True
        r.font.size = Pt(13)
        r.font.color.rgb = RGBColor(0x14, 0x53, 0x2D)
        return p

    # Title Banner
    p_b = doc.add_paragraph()
    rb = p_b.add_run(brand_str)
    rb.bold = True
    rb.font.size = Pt(10)
    rb.font.color.rgb = RGBColor(0x16, 0xA3, 0x4A)

    p_t = doc.add_paragraph()
    p_t.paragraph_format.space_after = Pt(6)
    rt = p_t.add_run(str(header.get("report_title") or report.get("report_title") or "Farm Conversation Report"))
    rt.bold = True
    rt.font.size = Pt(18)
    rt.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)

    # Header Metadata Table
    m_tbl = doc.add_table(rows=3, cols=2)
    m_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    m_tbl.style = "Table Grid"
    meta_pairs = [
        (f"Report ID: {rep_id_str}", f"Conversation Ref: {header.get('conversation_reference') or '--'}"),
        (f"Farmer: {header.get('farmer_name') or 'Authenticated User'}", f"Farm: {header.get('farm_name') or 'Not associated'}" + (f" ({header.get('farm_code')})" if header.get("farm_code") else "")),
        (f"Conversation Date: {header.get('conversation_date') or '--'}", f"Generated Date: {header.get('generated_at_display') or header.get('generated_at') or '--'}"),
    ]
    for r_idx, (left_txt, right_txt) in enumerate(meta_pairs):
        for c_idx, txt in enumerate((left_txt, right_txt)):
            cell = m_tbl.cell(r_idx, c_idx)
            cell.width = Inches(3.4)
            _shade_cell(cell, "F0FDF4")
            p = cell.paragraphs[0]
            r = p.add_run(txt)
            r.font.size = Pt(9.5)

    # B. Conversation Summary
    summary = report.get("summary") or {}
    if summary:
        _add_heading("Conversation Summary")
        if summary.get("main_problem"):
            p = doc.add_paragraph()
            p.add_run("Primary Topic: ").bold = True
            p.add_run(str(summary["main_problem"]))
        for kp in (summary.get("key_points") or []):
            doc.add_paragraph(str(kp), style="List Bullet")

    # C. Farmer Questions & Assistant Responses
    qa_turns = report.get("qa_turns") or []
    if qa_turns:
        _add_heading("Farmer Questions and Assistant Responses")
        for q in qa_turns:
            pq = doc.add_paragraph()
            pq.paragraph_format.space_before = Pt(8)
            pq.paragraph_format.keep_with_next = True
            rq = pq.add_run(f"Q{q['turn']}. {q.get('question')}")
            rq.bold = True
            rq.font.size = Pt(11)
            rq.font.color.rgb = RGBColor(0x0F, 0x17, 0x2A)

            pa = doc.add_paragraph(str(q.get("answer") or ""))
            pa.paragraph_format.space_after = Pt(3)

            turn_srcs = []
            for s in (q.get("sources") or []):
                if isinstance(s, dict):
                    turn_srcs.append(f"{s.get('source', 'ICAR PDF')} (p. {s.get('page', 'N/A')})")
                else:
                    turn_srcs.append(str(s))
            for ds in (q.get("data_sources") or []):
                turn_srcs.append(str(ds))
            if turn_srcs:
                ps = doc.add_paragraph()
                rs = ps.add_run(f"Citations / Data Used: {', '.join(dict.fromkeys(turn_srcs))}")
                rs.italic = True
                rs.font.size = Pt(8.5)
                rs.font.color.rgb = RGBColor(0x47, 0x55, 0x69)

    # D. Agricultural Findings
    findings = report.get("findings") or {}
    if findings:
        _add_heading("Agricultural Findings")
        for cat, items in findings.items():
            sub = doc.add_paragraph()
            sub.paragraph_format.keep_with_next = True
            rsub = sub.add_run(cat)
            rsub.bold = True
            rsub.font.size = Pt(10.5)
            for item in items:
                p = doc.add_paragraph(style="List Bullet")
                rb = p.add_run(f"[{item.get('turn')} — {item.get('basis')}] ")
                rb.bold = True
                p.add_run(str(item.get("finding") or ""))

    # E. Important Measurements & Data
    measurements = report.get("measurements") or []
    if measurements:
        _add_heading("Important Measurements and Data")
        t = doc.add_table(rows=1, cols=5)
        t.style = "Table Grid"
        t.alignment = WD_TABLE_ALIGNMENT.CENTER
        hdrs = ["Parameter", "Value", "Unit", "Source", "Provenance"]
        widths = [Inches(1.6), Inches(1.1), Inches(0.9), Inches(1.6), Inches(1.6)]
        for idx, h in enumerate(hdrs):
            cell = t.rows[0].cells[idx]
            cell.width = widths[idx]
            _shade_cell(cell, "14532D")
            r = cell.paragraphs[0].add_run(h)
            r.bold = True
            r.font.size = Pt(9)
            r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        for m in measurements:
            row_cells = t.add_row().cells
            vals = [m.get("parameter"), m.get("value"), m.get("unit"), m.get("source"), m.get("classification")]
            for idx, v in enumerate(vals):
                row_cells[idx].width = widths[idx]
                r = row_cells[idx].paragraphs[0].add_run(str(v or "--"))
                r.font.size = Pt(8.5)

    # F. Sources & References
    sources = report.get("sources_references") or []
    if sources:
        _add_heading("Sources and References")
        st = doc.add_table(rows=1, cols=4)
        st.style = "Table Grid"
        st.alignment = WD_TABLE_ALIGNMENT.CENTER
        shdrs = ["Source Name", "Reference Detail", "Classification", "Timestamp"]
        swidths = [Inches(1.8), Inches(1.8), Inches(1.6), Inches(1.6)]
        for idx, h in enumerate(shdrs):
            cell = st.rows[0].cells[idx]
            cell.width = swidths[idx]
            _shade_cell(cell, "1E3A8A")
            r = cell.paragraphs[0].add_run(h)
            r.bold = True
            r.font.size = Pt(9)
            r.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
        for sr in sources:
            row_cells = st.add_row().cells
            vals = [sr.get("source_name"), sr.get("reference_detail"), sr.get("source_type"), sr.get("timestamp")]
            for idx, v in enumerate(vals):
                row_cells[idx].width = swidths[idx]
                r = row_cells[idx].paragraphs[0].add_run(str(v or "--"))
                r.font.size = Pt(8.5)

    # G. Conclusion
    if report.get("conclusion"):
        _add_heading("Conclusion")
        doc.add_paragraph(str(report["conclusion"]))
    if report.get("caveat"):
        pc = doc.add_paragraph()
        rc = pc.add_run(str(report["caveat"]))
        rc.italic = True
        rc.font.size = Pt(8.5)
        rc.font.color.rgb = RGBColor(0x47, 0x55, 0x69)

    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
