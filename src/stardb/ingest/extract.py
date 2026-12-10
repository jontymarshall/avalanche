"""Read a paper's PDF with the Claude API and return the rows of a standard paper CSV.

This is what happens when a paper is ingested and has no CSV yet (`stardb.ingest.papers`). The whole PDF is
sent to Claude, which answers with one JSON row per measured value. Only directly measured quantities are
asked for: values this project derives itself (stellar and dust properties) and model predictions are not.

Credentials are the Anthropic SDK's: the ANTHROPIC_API_KEY environment variable, or an `ant auth login`
profile. Each call costs money and sends the paper to Anthropic.
"""

import base64
import json
import logging
from pathlib import Path

import anthropic

logger = logging.getLogger(__name__)

MODEL = "claude-opus-5-5"
MAX_TOKENS = 128_000

# the parameters a paper may give (see `papers.PARAMETERS`); anything derived by our own SED fit is left out
PARAMETERS_READ = [
    "flux",
    "radius_au",
    "width_au",
    "peak_radius_au",
    "inner_slope",
    "outer_slope",
    "aspect_ratio",
    "inclination_deg",
    "position_angle_deg",
    "eccentricity",
    "age_myr",
]


def _nullable(kind: str) -> dict[str, object]:
    return {"anyOf": [{"type": kind}, {"type": "null"}]}


_ROW_PROPERTIES: dict[str, dict[str, object]] = {
    "object": {"type": "string"},
    "parameter": {"type": "string", "enum": PARAMETERS_READ},
    "value": {"type": "number"},
    "err_lo": _nullable("number"),
    "err_hi": _nullable("number"),
    "is_upper_limit": {"type": "boolean"},
    "is_lower_limit": {"type": "boolean"},
    "unit": {"type": "string", "enum": ["", "au", "deg", "Myr", "Jy", "mJy", "uJy"]},
    "regime": {"type": "string", "enum": ["", "scattered_light", "thermal_ir", "far_ir", "mm"]},
    "instrument": {"type": "string"},
    "wavelength_um": _nullable("number"),
    "component": {"type": "string"},
    "page": _nullable("integer"),
    "table": {"type": "string"},
    "note": {"type": "string"},
    "limit_sigma": _nullable("number"),
}

SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        "rows": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": _ROW_PROPERTIES,
                "required": list(_ROW_PROPERTIES),
                "additionalProperties": False,
            },
        }
    },
    "required": ["rows"],
    "additionalProperties": False,
}

PROMPT = """\
Extract the measured values this paper reports for individual stars and their circumstellar disks, one row
per value, from every table (including appendices and continued tables) and from the text.

Take only:
- flux: a measured flux density of the whole system (star plus disk) at one wavelength. Not star-subtracted
  or excess fluxes, not model or predicted values. Give wavelength_um, instrument, regime and unit.
- resolved geometry measured from images: radius_au, width_au (FWHM), peak_radius_au, inner_slope,
  outer_slope, aspect_ratio, inclination_deg, position_angle_deg. Each needs a regime.
- eccentricity and age_myr.

Never take stellar luminosity, mass, radius or temperature, dust temperature, blackbody radius, fractional
luminosity, dust or disk mass, grain sizes, size-distribution exponents, or anything derived from a model.

Rules:
- object is the star's name exactly as the paper writes it, without footnote symbols.
- Errors are positive 1-sigma values; null where none is given. Give an upper or lower limit as its value
  with the matching flag and no errors; limit_sigma is the significance of a flux upper limit.
- regime is scattered_light, thermal_ir (below 40 um), far_ir (40-500 um) or mm (longer). If a table mixes
  far-infrared and millimetre geometry without saying which applies to a star, use far_ir and say so in note.
- component is "cold" unless the paper says the value belongs to a warm or inner belt.
- page and table say where the number is. Leave out anything you cannot read with confidence.
If the paper reports none of these, return an empty list.
"""


class ExtractionError(RuntimeError):
    """The paper could not be read automatically; the message says why."""


def claude_rows(pdf_path: Path, client: anthropic.Anthropic | None = None) -> list[dict[str, object]]:
    """Ask Claude for the paper's measured values. Raises `ExtractionError` when no complete answer comes."""
    document = base64.standard_b64encode(pdf_path.read_bytes()).decode("ascii")
    try:
        client = client or anthropic.Anthropic()
        with client.beta.messages.stream(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            thinking={"type": "adaptive"},
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": SCHEMA}},
            # if a safety check declines the request, the API retries it on a fallback model
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "document",
                            "source": {"type": "base64", "media_type": "application/pdf", "data": document},
                        },
                        {"type": "text", "text": PROMPT},
                    ],
                }
            ],
        ) as stream:
            response = stream.get_final_message()
    except TypeError as error:  # what the SDK raises when it finds no credentials
        raise ExtractionError(f"no Claude API credentials: set ANTHROPIC_API_KEY ({error})") from error
    except anthropic.AuthenticationError as error:
        raise ExtractionError("the Claude API rejected the key (ANTHROPIC_API_KEY)") from error
    except anthropic.AnthropicError as error:
        raise ExtractionError(f"the Claude API request failed: {str(error)[:200]}") from error

    if response.stop_reason != "end_turn":
        raise ExtractionError(f"Claude did not finish reading the paper (stop reason {response.stop_reason})")
    text = next((block.text for block in response.content if block.type == "text"), "")
    try:
        rows = json.loads(text)["rows"]
    except (ValueError, KeyError, TypeError) as error:
        raise ExtractionError("Claude's answer was not the expected table") from error
    logger.info(
        "%s: %d rows read (%d tokens in, %d out)",
        pdf_path.name,
        len(rows),
        response.usage.input_tokens,
        response.usage.output_tokens,
    )
    return [row for row in rows if row.get("parameter") in PARAMETERS_READ]
