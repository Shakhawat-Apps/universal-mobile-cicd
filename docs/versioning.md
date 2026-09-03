# Versioning

Consumer apps pin to a tag, e.g.:

```yaml
uses: Shakhawat-Apps/universal-mobile-cicd/.github/workflows/mobile-pipeline.yml@v1
```

- `v1`, `v2`, ... — moving major tags. Point at the latest release within that major version. **This is what onboarding docs and templates recommend pinning to.**
- `v1.0.0`, `v1.1.0`, ... — immutable point-in-time tags, for anyone who wants to freeze to an exact snapshot.

## What the pin actually guarantees — and a real platform limitation

Semantic versioning applies to the **public contract**: the `workflow_call` `inputs`/`secrets` of `mobile-pipeline.yml` and each `reusable-*.yml`, and the shape of `.github/cicd.yml`. Within a major version, that contract only grows (new optional inputs/fields) — it's never removed or repurposed, so pinning `@v1` won't break you when the platform gains new capability. A breaking contract change ships as `v2`.

There is one thing a version pin **cannot** cover, because GitHub Actions itself doesn't support it: `uses:` cannot be templated with an expression. `mobile-pipeline.yml`'s own calls to `reusable-android.yml`, composite actions, etc. — all within *this* repo — are hardcoded to `@v1` in the source, not to whatever ref the outer caller pinned. So even a consumer pinned to the immutable `v1.0.0` tag is still calling internal sub-workflows at whatever `v1` currently points to. In practice this means: implementation details (a bug fix inside `reusable-android.yml`, a smarter Gradle argument) can reach an app pinned to an old point release; a contract change cannot. If you need byte-for-byte immutability of the entire call graph, the only real option is forking this repo — that's a deliberate tradeoff being disclosed here, not an oversight.

## Releasing a new version

```bash
git tag -a v1.1.0 -m "..."
git push origin v1.1.0
git tag -f v1
git push origin v1 --force
```
