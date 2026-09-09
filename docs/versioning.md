# Version and upgrade policy

## Production consumption

Production consumers pin the platform entrypoint to an immutable semantic release
tag or, for maximum immutability, its full commit SHA:

```yaml
uses: Shakhawat-Apps/universal-mobile-cicd/.github/workflows/mobile-pipeline.yml@v1.5.0
```

`bootstrap-new-app.ps1` and `templates/ci-cd.yml` use the current immutable tag
from `toolchain-versions.json`. They never generate `@main` or a moving major tag.

Every internal reusable-workflow/action reference in a release is pinned to that
same immutable release tag. Third-party actions are pinned to full commit SHAs.
Consequently, a consumer on `v1.5.0` resolves the complete platform call graph to
the tested `v1.5.0` release, even after central `main` or the compatibility tag moves.

## Tag rules

- `vX.Y.Z` tags are immutable. Never move or reuse them.
- Full commit SHAs are immutable and accepted by the upgrade tool.
- `v1` is a compatibility channel for legacy consumers only. It moves only after
  the complete regression and real signing gates pass for a published `v1.Y.Z`.
- `main` is development state and is never a production consumer pin.
- A breaking workflow/schema contract requires a new major release.

## Controlled upgrade

1. Read the release changes and verify app compatibility.
2. Update only the canonical caller line:

   ```powershell
   python scripts/update_consumer_ref.py path\to\app\.github\workflows\ci-cd.yml v1.5.0
   ```

3. Validate the caller and app config.
4. Run build-only CI and, for Android release apps, verify the downloaded AAB signer.
5. Commit the caller update in the app repository.

The update tool refuses `v1`, `main`, partial SHAs, and any file without exactly one
canonical platform call. Rollback is the same controlled change back to the prior
immutable tag.

## Toolchain updates

`toolchain-versions.json` is authoritative. An upgrade changes the manifest and all
consumers in one reviewed commit, runs local and GitHub regression, then publishes a
new immutable tag. Dependabot may propose action/Python updates, but a PR is not a
release and never moves tags automatically.
