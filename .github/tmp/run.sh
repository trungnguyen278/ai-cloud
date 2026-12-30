uv run --locked lint-imports || exit 1
uv run --locked python .github/tmp/mutants.py
