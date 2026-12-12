"""A forgiving key for star names, so that small differences of spelling do not make two stars of one.

`name_key("HD10647") == name_key("hd  10647") == name_key("HD 010647") == name_key("* HD 10647")`.

The key is what lookups compare; the names themselves are stored as given. It removes everything that varies
without changing which star is meant:

* case, white space (also none at all: "HD10647"), underscores, and a leading "*", "V*" or "NAME" (SIMBAD's
  object-type prefixes);
* leading zeros in numbers ("q01 Eri" and "q1 Eri", "HD 010647");
* accents and typographic variants (Unicode NFKC), and Greek letters, which become SIMBAD's three-letter
  forms ("α Lyr", "alpha Lyr" and "alf Lyr");
* constellation names in full or in the genitive ("tau Ceti" and "tau Cet", "alpha Lyrae").

Punctuation inside identifiers (the hyphens of "TYC 8-1-1", "+" and "." of coordinates) is kept, so two
different identifiers do not meet. Two different stars can still share a key only if one name is the other
with a changed separator, which no catalog does.
"""

import re
import unicodedata

GREEK = {
    "alpha": "alf", "beta": "bet", "gamma": "gam", "delta": "del", "epsilon": "eps", "zeta": "zet",
    "eta": "eta", "theta": "tet", "iota": "iot", "kappa": "kap", "lambda": "lam", "mu": "mu", "nu": "nu",
    "xi": "ksi", "omicron": "omi", "pi": "pi", "rho": "rho", "sigma": "sig", "tau": "tau", "upsilon": "ups",
    "phi": "phi", "chi": "chi", "psi": "psi", "omega": "ome",
    "α": "alf", "β": "bet", "γ": "gam", "δ": "del", "ε": "eps", "ζ": "zet", "η": "eta", "θ": "tet",
    "ι": "iot", "κ": "kap", "λ": "lam", "μ": "mu", "ν": "nu", "ξ": "ksi", "ο": "omi", "π": "pi", "ρ": "rho",
    "σ": "sig", "τ": "tau", "υ": "ups", "φ": "phi", "χ": "chi", "ψ": "psi", "ω": "ome",
    "ksi": "ksi",
}  # fmt: skip

# nominative, genitive, IAU abbreviation (a name of two words is written with an underscore)
_CONSTELLATIONS = """
Andromeda Andromedae And; Antlia Antliae Ant; Apus Apodis Aps; Aquarius Aquarii Aqr; Aquila Aquilae Aql;
Ara Arae Ara; Aries Arietis Ari; Auriga Aurigae Aur; Bootes Bootis Boo; Caelum Caeli Cae;
Camelopardalis Camelopardalis Cam; Cancer Cancri Cnc; Canes_Venatici Canum_Venaticorum CVn;
Canis_Major Canis_Majoris CMa; Canis_Minor Canis_Minoris CMi; Capricornus Capricorni Cap;
Carina Carinae Car; Cassiopeia Cassiopeiae Cas; Centaurus Centauri Cen; Cepheus Cephei Cep;
Cetus Ceti Cet; Chamaeleon Chamaeleontis Cha; Circinus Circini Cir; Columba Columbae Col;
Coma_Berenices Comae_Berenices Com; Corona_Australis Coronae_Australis CrA;
Corona_Borealis Coronae_Borealis CrB; Corvus Corvi Crv; Crater Crateris Crt; Crux Crucis Cru;
Cygnus Cygni Cyg; Delphinus Delphini Del; Dorado Doradus Dor; Draco Draconis Dra; Equuleus Equulei Equ;
Eridanus Eridani Eri; Fornax Fornacis For; Gemini Geminorum Gem; Grus Gruis Gru; Hercules Herculis Her;
Horologium Horologii Hor; Hydra Hydrae Hya; Hydrus Hydri Hyi; Indus Indi Ind; Lacerta Lacertae Lac;
Leo Leonis Leo; Leo_Minor Leonis_Minoris LMi; Lepus Leporis Lep; Libra Librae Lib; Lupus Lupi Lup;
Lynx Lyncis Lyn; Lyra Lyrae Lyr; Mensa Mensae Men; Microscopium Microscopii Mic; Monoceros Monocerotis Mon;
Musca Muscae Mus; Norma Normae Nor; Octans Octantis Oct; Ophiuchus Ophiuchi Oph; Orion Orionis Ori;
Pavo Pavonis Pav; Pegasus Pegasi Peg; Perseus Persei Per; Phoenix Phoenicis Phe; Pictor Pictoris Pic;
Pisces Piscium Psc; Piscis_Austrinus Piscis_Austrini PsA; Puppis Puppis Pup; Pyxis Pyxidis Pyx;
Reticulum Reticuli Ret; Sagitta Sagittae Sge; Sagittarius Sagittarii Sgr; Scorpius Scorpii Sco;
Sculptor Sculptoris Scl; Scutum Scuti Sct; Serpens Serpentis Ser; Sextans Sextantis Sex; Taurus Tauri Tau;
Telescopium Telescopii Tel; Triangulum Trianguli Tri; Triangulum_Australe Trianguli_Australis TrA;
Tucana Tucanae Tuc; Ursa_Major Ursae_Majoris UMa; Ursa_Minor Ursae_Minoris UMi; Vela Velorum Vel;
Virgo Virginis Vir; Volans Volantis Vol; Vulpecula Vulpeculae Vul
"""


def _constellation_table() -> dict[str, str]:
    table: dict[str, str] = {}
    for entry in " ".join(_CONSTELLATIONS.split()).split(";"):
        parts = entry.split()
        if len(parts) != 3:
            continue
        *names, abbreviation = parts
        for name in names:
            table[name.replace("_", "").lower()] = abbreviation.lower()
    return table


CONSTELLATIONS = _constellation_table()


def _two_word_names() -> list[tuple[re.Pattern[str], str]]:
    """Patterns for the names of two words ("canis majoris"), replaced before the text is cut into pieces."""
    found = []
    for entry in " ".join(_CONSTELLATIONS.split()).split(";"):
        *names, abbreviation = entry.split()
        for name in names:
            if "_" in name:
                words = name.lower().split("_")
                found.append((re.compile(r"\b" + r"\s+".join(words) + r"\b"), abbreviation.lower()))
    return found


_TWO_WORDS = _two_word_names()

_PREFIXES = ("v*", "name", "*", "**")
_PIECE = re.compile(r"[^\W\d_]+|\d+|[^\s\w]", re.UNICODE)  # a run of letters, a run of digits, or a symbol


def _strip_prefix(text: str) -> str:
    changed = True
    while changed:
        changed = False
        for prefix in _PREFIXES:
            if text.startswith(prefix) and (prefix in ("*", "**", "v*") or text[len(prefix) :][:1] == " "):
                text = text[len(prefix) :].lstrip()
                changed = True
    return text


def name_key(name: str) -> str:
    """The comparison key of a star name (see the module docstring). Empty for an empty name."""
    text = unicodedata.normalize("NFKC", name).strip().lower().replace("_", " ")
    text = "".join(c for c in unicodedata.normalize("NFD", text) if not unicodedata.combining(c))
    text = _strip_prefix(text)
    for pattern, abbreviation in _TWO_WORDS:
        text = pattern.sub(abbreviation, text)
    pieces: list[str] = []
    for piece in _PIECE.findall(text):
        if piece.isdigit():
            after_point = bool(pieces) and pieces[-1] == "."
            piece = piece if after_point else (piece.lstrip("0") or "0")
        elif piece.isalpha():
            piece = GREEK.get(piece) or CONSTELLATIONS.get(piece) or piece
        pieces.append(piece)
    return "".join(pieces)
