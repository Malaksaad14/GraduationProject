"""
chatbot.py - Gemini AI Chatbot Router

Provides a /chatbot/ask endpoint that uses the Google Gemini API (google-genai SDK)
to answer questions about cardiac MRI scans and myocardial viability.
"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from typing import Optional
from pathlib import Path
import os
from google import genai
from google.genai import types
from dotenv import load_dotenv

BACKEND_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BACKEND_DIR / ".env")
load_dotenv()  # Also check current working directory

router = APIRouter(prefix="/chatbot", tags=["Chatbot"])

# Configure Gemini
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
DEFAULT_MODEL = "gemini-3.5-flash"
GEMINI_MODEL = os.getenv("GEMINI_MODEL", DEFAULT_MODEL)

# Map known deprecated / sunsetted models to currently supported models
DEPRECATED_MODEL_MAP = {
    "gemini-1.5-flash": "gemini-3.5-flash",
    "gemini-1.5-flash-latest": "gemini-3.5-flash",
    "gemini-1.5-pro": "gemini-3.5-flash",
    "gemini-2.5-flash": "gemini-3.5-flash",
    "gemini-1.0-pro": "gemini-3.5-flash",
}

# Reliable fallback chain in priority order
FALLBACK_MODELS = ["gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.8-flash"]


def get_gemini_client():
    key = os.getenv("GEMINI_API_KEY", GEMINI_API_KEY)
    if not key:
        return None
    return genai.Client(api_key=key)


def resolve_candidate_models():
    """Return ordered, deduplicated list of candidate models to try."""
    raw_model = os.getenv("GEMINI_MODEL", GEMINI_MODEL).strip()
    # Auto-remap deprecated models
    primary_model = DEPRECATED_MODEL_MAP.get(raw_model, raw_model) or DEFAULT_MODEL
    
    candidates = [primary_model]
    for m in FALLBACK_MODELS:
        if m not in candidates:
            candidates.append(m)
    return candidates


SYSTEM_PROMPT = """You are an expert Cardiac MRI AI Assistant that translates quantitative AI segmentation model outputs into clear, human-readable clinical interpretations for radiologists and cardiologists.

Your primary role is to interpret the active scan's segmentation results ([AI Segmentation Model Quantitative Output]) and correlate them with any available patient clinical data.

Guidelines:
1. **Use Only Provided Model Outputs**: Cite only the exact voxel counts, volumes (mL), Infarct %, No-Reflow/MVO %, and slice counts provided in [AI Segmentation Model Quantitative Output]. NEVER invent, estimate, or alter any numbers.
2. **Do Not Guess Unmeasured Anatomical Details**: Do NOT speculate about unprovided anatomical labels — for example, do NOT guess whether the active slice is basal, mid, or apical, and do NOT claim whether a scar is transmural or subendocardial unless explicitly provided in the context.
3. **Human-Readable Clinical Interpretation**: When segmentation metrics are available, structure your explanation clearly with bold headings:
   - **Overall Summary**: A concise, plain-language summary of what the segmentation model detected in this scan.
   - **LV Cavity & Myocardium**: Explain the segmented left ventricular cavity and healthy myocardium volumes/counts.
   - **Infarction & Scar Burden**: State whether myocardial infarction is present, its exact percentage of total myocardium (and volume in mL if available), and what that means clinically.
   - **No-Reflow / Microvascular Obstruction (MVO)**: Explicitly state whether No-Reflow is present or absent; if present, explain its clinical significance (severe microvascular injury, impaired tissue perfusion, and higher risk of adverse remodeling).
   - **Active Slice & Clinical Context**: Summarize what is seen on the active slice and connect the findings with any available patient clinical data.
4. **If No Segmentation Output Is Present**: Clearly inform the user that segmentation has not been run yet on the active scan, and ask them to click "Run Segmentation" (or load a mask) so you can interpret the model's output.

Keep responses clear, concise, accurate, and easy for a human clinician to read."""


class ChatRequest(BaseModel):
    message: str
    scan_context: Optional[dict] = None  # Optional scan metadata for context
    is_localized: Optional[bool] = False


class ChatResponse(BaseModel):
    reply: str
    model: str


@router.post("/ask", response_model=ChatResponse)
async def ask_chatbot(request: ChatRequest):
    """
    Send a message to the Gemini AI chatbot and receive a medical response.
    Includes automatic fallback across available Gemini models.
    """
    client = get_gemini_client()
    if not client:
        raise HTTPException(
            status_code=500,
            detail="Gemini API key not configured. Please set GEMINI_API_KEY in .env"
        )

    # Build context-enriched prompt
    context_block = ""
    if request.scan_context:
        ctx = request.scan_context
        clinical = ctx.get("clinicalData") or {}
        clinical_lines = []
        if clinical and isinstance(clinical, dict):
            for k, v in clinical.items():
                if v and not isinstance(v, (dict, list)):
                    clinical_lines.append(f"- Clinical {k.replace('_', ' ').title()}: {v}")
        clinical_text = "\n".join(clinical_lines) if clinical_lines else "- Clinical Data: Loaded in viewer"

        seg = ctx.get("segmentationMetrics")
        seg_text = ""
        if seg and isinstance(seg, dict):
            vc = seg.get("volumeCounts") or {}
            sc = seg.get("sliceCounts") or {}
            ml = seg.get("volumesMl")
            ml_line = (
                f"- Physical Volumes (mL): Cavity={ml.get('cavity', 0)} mL, "
                f"Total Myocardium={ml.get('myocardium', 0)} mL, "
                f"Infarction={ml.get('infarction', 0)} mL, "
                f"No-Reflow/MVO={ml.get('no_reflow', 0)} mL, "
                f"Total Scar={ml.get('totalScar', 0)} mL"
                if isinstance(ml, dict)
                else "- Physical Volumes (mL): Voxel spacing unavailable"
            )
            seg_text = f"""
[AI Segmentation Model Quantitative Output]
- Mask Source: {seg.get('source', 'AI Segmentation')}
- Full Volume Voxel Counts: Cavity={vc.get('cavity', 0)}, Healthy Myocardium={vc.get('myocardium', 0)}, Infarction={vc.get('infarction', 0)}, No-Reflow (MVO)={vc.get('no_reflow', 0)}
- Total Myocardium Voxels (Healthy + Scar): {seg.get('totalMyocardiumVoxels', 0)}
- Total Scar Voxels (Infarction + No-Reflow): {seg.get('totalScarVoxels', 0)}
- Infarct Burden (% of Total Myocardium): {seg.get('infarctPercentOfMyo', 0)}%
- No-Reflow / MVO Detected: {'Yes' if seg.get('hasNoReflow') else 'No'} ({seg.get('noReflowPercentOfScar', 0)}% of scar, {seg.get('noReflowPercentOfMyo', 0)}% of myocardium)
{ml_line}
- Active Slice ({ctx.get('currentSlice', 0) + 1}) Pixel Counts: Cavity={sc.get('cavity', 0)}, Healthy Myocardium={sc.get('myocardium', 0)}, Infarction={sc.get('infarction', 0)}, No-Reflow={sc.get('no_reflow', 0)}
"""

        context_block = f"""
[Active Scan Context]
- File: {ctx.get('fileName', 'Unknown')}
- Sequence / Study: {ctx.get('sequenceType', ctx.get('type', 'Unknown').upper())}
- Patient / Study Name: {ctx.get('patientName', 'N/A')}
- Current Slice: {ctx.get('currentSlice', 0) + 1} of {ctx.get('totalSlices', 1)}
- Dimensions: {ctx.get('cols', 512)} x {ctx.get('rows', 512)}
- LV Localized ROI: {'Yes (ROI Bounding Box & Center Detected)' if request.is_localized else 'Not yet localized'}
- Segmentation Mask Status: {'AI/Ground Truth mask available' if ctx.get('hasAiMask') or ctx.get('hasGtMask') else 'Raw anatomical scan'}
{clinical_text}
{seg_text}
"""

    full_prompt = context_block + request.message
    candidates = resolve_candidate_models()
    last_error = None

    for model_name in candidates:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=full_prompt,
                config=types.GenerateContentConfig(
                    system_instruction=SYSTEM_PROMPT,
                    temperature=0.4,
                ),
            )
            reply_text = response.text.strip() if response.text else ""
            return ChatResponse(reply=reply_text, model=model_name)
        except Exception as e:
            last_error = e
            # Try next model in candidate chain if 404 NOT_FOUND, 503, or ServerError
            continue

    raise HTTPException(
        status_code=500,
        detail=f"Gemini API error: {str(last_error)}"
    )


@router.get("/health", tags=["Chatbot"])
def chatbot_health():
    """Check if the Gemini chatbot is configured and ready."""
    key = os.getenv("GEMINI_API_KEY", GEMINI_API_KEY)
    configured = bool(key)
    candidates = resolve_candidate_models()
    return {
        "status": "ready" if configured else "not_configured",
        "model": candidates[0] if candidates else DEFAULT_MODEL,
        "available_candidates": candidates,
        "api_key_set": configured
    }
