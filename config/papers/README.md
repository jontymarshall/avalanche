# Curated paper CSVs

One file per paper, named `<bibcode>.csv` (characters other than letters, digits, `.` and `-` become `_`, so
`2025A&A...693A.151M` is `2025A_A...693A.151M.csv`). The columns and parameter names are documented at the top of
`src/avalanchedb/ingest/papers.py`. These files are the reviewed record of what a paper says: commit them.

A paper with no CSV here is read automatically when it is ingested: the PDF is downloaded from arXiv, Claude
Code reads its text, and the CSV goes to `data/papers/` (unreviewed). Once checked, move it here and commit it.

Load with `get_data_from_pdf(session, ["HD 10647", "HD 10700"], "<bibcode>")`.
