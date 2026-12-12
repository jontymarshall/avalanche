# Optical constants

`astrosil.lnk`: wavelength (micron), n, k of astronomical silicate, as distributed with artefact
(https://github.com/jontymarshall/artefact, `data/optical_constants/astrosil.lnk`; Marshall et al. 2023). The dust model
(`avalanchedb/sed/dust.py`) reads it through artefact's `RTModel.read_optical_constants`. To use another composition, add a
`.lnk` file with the same three columns and point `OPTICAL_CONSTANTS` in `dust.py` at it.
