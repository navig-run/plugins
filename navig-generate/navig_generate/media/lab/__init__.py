"""Image Lab — the editing and generation helpers behind `navig generate …`.

Local unless a command says otherwise: restore (ONNX super-resolution), look-check
(palette), fix-text (OCR), sizes (platform crops), symmetry (mirrors, kaleidoscopes), stamp (provenance metadata);
product-set, remove, bg-swap, cover and character call providers and need
`--allow-cloud`. Sources are never overwritten: every output is a new file, and
anything generated is written into the generated-media store so `navig generate
list` / `keep` / `reject` see it.
"""
