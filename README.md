# AI Terraform PR Reviewer

A GitHub Action that reviews Terraform pull requests like a senior cloud engineer would.

It runs the usual checks (`terraform fmt`, `terraform validate`, `tflint`, `checkov`), then sends the PR diff and the findings to an LLM through **GitHub Models**. The model explains what the change does, picks out the issues that actually matter, rates the risk, and suggests fixes in HCL. The result is posted as one PR comment that gets updated on every push.

No API keys, no Azure subscription, no extra cost. It uses the workflow's built-in `GITHUB_TOKEN`.

## Why

Static scanners are great at finding problems but bad at explaining them. A PR with 30 checkov failures gets ignored. Reviewers also miss things scanners don't check, like a password sitting in a variable default.

This action keeps the scanners as the source of truth and uses the LLM for the part humans are slow at: reading everything, connecting it to the diff, and writing a short, prioritized summary.

## How it works

```mermaid
flowchart LR
    PR[Pull request<br/>changes *.tf] --> GA[GitHub Actions]
    GA --> FMT[terraform fmt<br/>+ validate]
    GA --> TFL[tflint]
    GA --> CKV[checkov]
    GA --> DIFF[git diff<br/>base..head]
    FMT & TFL & CKV & DIFF --> PY[review.py<br/>normalizes findings]
    PY -->|prompt| GM[GitHub Models<br/>gpt-4o-mini]
    GM -->|JSON: risk, findings, fixes| PY
    PY -->|create or update| C[PR comment]
    PY --> S[Job summary]
```

1. **Collect.** The composite action installs Terraform, tflint and checkov, then runs them against the folder you point it at. Each tool writes machine-readable output (JSON or a file list).
2. **Normalize.** `reviewer/review.py` parses each tool's output into one list of findings with file and line. If you pass a `terraform show -json` plan, it also counts creates, updates, deletes and replaces, and calls out anything destructive.
3. **Ask the model.** The diff (truncated to 12k chars) and findings go to GitHub Models with a system prompt that tells the model to act as an Azure/DevOps reviewer, ignore noise, not invent issues, and reply in strict JSON.
4. **Render.** The JSON is turned into Markdown by code, not by the model, so the comment format is always the same. Raw scanner findings are kept in a collapsible section so nothing is hidden.
5. **Post.** The comment has a hidden marker, so later pushes edit the same comment instead of spamming the PR.

Design choices worth knowing:

- **Zero dependencies.** The script only uses the Python standard library, so there's no `pip install` step to break.
- **The AI never blocks a merge by accident.** If the model call fails (rate limit, timeout, bad JSON), the comment still posts with the raw scanner results and the job passes. Blocking is opt-in with `fail-on`.
- **Least privilege.** The workflow only asks for `contents: read`, `pull-requests: write` and `models: read`.

## Example

The `demo/vendor-rdp-access` branch adds a "temporary" jump box for a vendor. It opens RDP to the internet, puts a public IP on the VM, hardcodes the admin password, drops the storage account to TLS 1.0 and makes blobs public. Open that PR to see the review.

Checkov catches the RDP rule and the storage settings. It does not flag the hardcoded password default, but the model does, because it reads the diff.

## Use it in your repo

```yaml
# .github/workflows/terraform-ai-review.yml
name: Terraform AI Review
on:
  pull_request:
    paths: ["**/*.tf", "**/*.tfvars"]

permissions:
  contents: read
  pull-requests: write
  models: read

jobs:
  review:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: EminMustafazade/ai-terraform-pr-reviewer@main
        with:
          working-directory: infra
          # fail-on: high   # optional: fail the check on high/critical risk
```

### Inputs

| Input | Default | Description |
|---|---|---|
| `working-directory` | `.` | Terraform root module to review |
| `model` | `openai/gpt-4o-mini` | Any chat model available in GitHub Models |
| `plan-json` | | Path to `terraform show -json` output, if you already run a plan |
| `fail-on` | `none` | Fail the job at this risk level or above (`low`, `medium`, `high`, `critical`) |
| `terraform-version` | `1.9.8` | Terraform version to install |
| `github-token` | `github.token` | Token for GitHub Models and PR comments |

### Adding a real plan

The review is better with a plan because it can see replaces and deletes. If your pipeline already logs in to Azure (for example with OIDC), add:

```yaml
      - run: |
          terraform -chdir=infra init
          terraform -chdir=infra plan -out=tfplan
          terraform -chdir=infra show -json tfplan > plan.json
      - uses: EminMustafazade/ai-terraform-pr-reviewer@main
        with:
          working-directory: infra
          plan-json: plan.json
```

## Run it locally

```bash
cd infra
terraform init -backend=false
terraform fmt -check -recursive -list=true > /tmp/fmt.txt
terraform validate -json > /tmp/validate.json
tflint --init && tflint --recursive --format json > /tmp/tflint.json
checkov -d . --framework terraform secrets -o json --quiet --compact > /tmp/checkov.json
git diff main -- '*.tf' > /tmp/pr.diff
cd ..

# needs a PAT with models:read
GITHUB_TOKEN=ghp_xxx python reviewer/review.py \
  --diff /tmp/pr.diff --fmt-output /tmp/fmt.txt --validate-json /tmp/validate.json \
  --tflint-json /tmp/tflint.json --checkov-json /tmp/checkov.json --dry-run
```

Add `--no-ai` to see just the scanner part.

## Tests

```bash
pip install pytest
pytest -q
```

The tests use real tool output captured from the demo change, and mock the model and GitHub API calls.

## Project layout

```
action.yml                     composite action (the reusable part)
reviewer/review.py             parsing, prompt, model call, rendering, PR comment
tests/                         pytest suite + captured tool output fixtures
infra/                         small demo Azure stack (RG, VNet, NSG, storage)
.github/workflows/             runs the action on this repo's PRs, plus unit tests
```

## Cost

Nothing is deployed. The Terraform in `infra/` is only validated and scanned, never applied. GitHub Models has a free tier with rate limits, which is plenty for PR reviews.

## Limitations

- AI output can be wrong. Treat it as a second pair of eyes, not an approval.
- Very large diffs are truncated before being sent to the model.
- Free-tier GitHub Models rate limits apply. When hit, the comment falls back to scanner results only.
