<!-- project: blue-director -->

# Release traceability: commit link + changelog in workflow and push_to_ghcr

# Docker release: commit-linked changelog for image releases

Today `docker/release/push_to_ghcr.sh` tags HEAD as `vYYYYMMDD-HHMM` and pushes; `.github/workflows/release-image.yml` builds+pushes the GHCR image. The image already freezes `BLUE_REPO_SHA/BRANCH/DATE` (shown by `blue version`), but a release carries **no changelog** — you can't tell what changed since the last tag, and nothing on GitHub ties the image to its commit range.

## 1. `push_to_ghcr.sh` — preview the release before pushing

- Before tagging, print what the release will contain: `git log --oneline <prev-v-tag>..HEAD` (find previous `v*` tag via `git tag -l 'v*' --sort=-v:refname` / `git describe`), plus the commit count and the compare URL (`https://github.com/<owner>/<repo>/compare/<prev>...<new>`).
- After pushing, print the expected GHCR tags AND the link to the workflow run / upcoming GitHub Release.
- Keep it read-only-safe: `--dry-run`-ish behavior optional; never fail on a repo with no prior tags (first release = full log or a note).

## 2. `release-image.yml` — generate + publish the changelog

- On `v*` tag push (not workflow_dispatch, or both — decide; tag pushes are the real releases), add a job/step that generates release notes: commits since the previous `v*` tag (`git log`/`git describe`), ideally GitHub-style notes with commit/PR links — `gh release create --generate-notes` gives exactly that for free (auto-links commits and merged PRs).
- Create a **GitHub Release** for the tag with those notes + a link back to the commit (`github.sha`) — this is what makes the release "vinculado al commit". Requires `contents: write` permission (currently `read`).
- Also emit the notes into the workflow summary (`$GITHUB_STEP_SUMMARY`) so they're visible without leaving Actions.
- Consider baking a `CHANGELOG` snippet or OCI labels (`org.opencontainers.image.revision`, `.source`, `.version`) into the image via build-args — the SHA is already there via `RELEASE_SHA`; labels make `docker inspect` show the commit too. Keep it small.

## 3. Docs

- `docs/operations/release-image.md` — document the release flow end-to-end: tag → workflow → GHCR image + GitHub Release with notes; the manual fallback path (`stack.sh build` + `docker push`) should note it produces no GitHub Release.
- README release section if it mentions cutting a release.

## Verification

- `bash -n docker/release/push_to_ghcr.sh`; validate the workflow YAML (actionlint if available, else careful review).
- Dry-run the script's log/compare logic locally against this repo's real tags.
- The workflow itself can only be fully exercised on a real tag push — note that in the plan; optionally test `gh release create --generate-notes` semantics on a scratch repo/branch if desired.

## Status — done

- `docker/release/push_to_ghcr.sh` — release preview before tagging:
  previous `v*` tag via `git describe --tags --abbrev=0 --match 'v*'`,
  `git log --oneline <prev>..HEAD` + commit count + GitHub compare
  URL; first-release path (no reachable `v*` tag) prints a note +
  recent-20 log; `--dry-run`/`-n` prints the preview and exits.
  After pushing it prints the GHCR tags plus the upcoming
  `releases/tag/<vtag>` and workflow-run links.
- `.github/workflows/release-image.yml` — `contents: write`; the
  build step stamps OCI labels (`image.source`/`.revision`/`.version`
  via a new `version` meta output); new `release` job
  (`needs: manifest`, `if: github.event_name == 'push'`) generates
  notes via `gh api …/releases/generate-notes` (GitHub picks the
  previous release tag itself → auto-linked commits/PRs, first
  release = full history), heads them with the image refs + commit
  sha, echoes them to `$GITHUB_STEP_SUMMARY`, and `gh release
  create`s (or `edit`s on re-run) the tag release. Dispatch builds
  stay image-only.
- `docs/operations/release-image.md` — *Building and publishing*
  documents the preview/`--dry-run`, the GitHub Release + OCI labels,
  and that the manual `stack.sh build` + `docker push` path produces
  no GitHub Release. README needed no change (it has no release-
  cutting section).
- Verified: `bash -n` clean, workflow YAML parses (no actionlint
  installed), `--dry-run` exercised both paths locally (first release
  — repo has no `v*` tags; and a temp `v0.0.0-test` tag → 5-commit
  range + compare URL). The workflow's `release` job can only be
  fully exercised on a real tag push.

