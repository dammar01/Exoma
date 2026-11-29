## Summary

<!-- Explain WHAT changed and WHY. Link any related issue (`Closes #...` or `Refs #...`). -->

- **What changed:**
- **Why:**
- **Related issue:**

## Type of change

- [ ] Bug fix (non-breaking change fixing an observed issue)
- [ ] Feature / workflow enhancement
- [ ] Documentation / community health update
- [ ] Tests / tooling / CI maintenance

## Verification

<!-- List the exact commands you ran locally (no provider quota required for the default suite). -->

```bash
uv run python tests/run.py
uv run python tools/maintain/stamp_version.py --check
uv run python tools/maintain/gen_manifest.py --check
```

- **Commands run & observed result:**
- **Scope not checked / residual risks (if any):**

## Checklist

- [ ] Changes stay focused without unrelated refactors or formatting churn
- [ ] Runtime remains Python stdlib-only (`tests/checks/deps.py`) and bundled hooks remain standalone scripts
- [ ] Bundle manifest regenerated via `tools/maintain/gen_manifest.py` if `src/exoma/_bundle/` changed
- [ ] Documentation aligned (`docs/reference.md`, `docs/runtime-contracts.md`, `docs/team-guide/`) if runtime behavior or contracts changed
- [ ] Preserved `README.md` badge-only version rule (`stamp_version.py --check`) and `docs/evaluation/metrics.md` registry IDs (`tests/checks/metrics.py`)
- [ ] Confirmed no secrets, `.env` values, or private transcripts are included
