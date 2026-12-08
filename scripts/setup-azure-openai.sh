#!/usr/bin/env bash
# Creates a small Azure OpenAI resource + gpt-5-mini deployment for the reviewer,
# then stores the endpoint and key in this GitHub repo (variable + secret).
#
# Needs: az CLI (logged in) and gh CLI (logged in). Azure Cloud Shell has both.
# Cost: pay per token only. A typical PR review is well under one cent.
# Remove everything later with:  az group delete -n "$RG" --yes
set -euo pipefail

REPO="${REPO:-EminMustafazade/ai-terraform-pr-reviewer}"
RG="${RG:-rg-ai-tf-reviewer}"
LOCATION="${LOCATION:-eastus2}"
NAME="${NAME:-aoai-tfreview-$RANDOM}"
DEPLOYMENT="${DEPLOYMENT:-gpt-5-mini}"
MODEL="${MODEL:-gpt-5-mini}"
MODEL_VERSION="${MODEL_VERSION:-2025-08-07}"
CAPACITY="${CAPACITY:-10}"   # thousands of tokens per minute

echo "Resource group: $RG ($LOCATION)"
az group create -n "$RG" -l "$LOCATION" --tags project=ai-terraform-pr-reviewer -o none

echo "Azure OpenAI account: $NAME"
az cognitiveservices account create \
  -n "$NAME" -g "$RG" -l "$LOCATION" \
  --kind OpenAI --sku S0 --custom-domain "$NAME" --yes -o none

echo "Deployment: $DEPLOYMENT ($MODEL $MODEL_VERSION, GlobalStandard)"
az cognitiveservices account deployment create \
  -n "$NAME" -g "$RG" \
  --deployment-name "$DEPLOYMENT" \
  --model-name "$MODEL" --model-version "$MODEL_VERSION" --model-format OpenAI \
  --sku-name GlobalStandard --sku-capacity "$CAPACITY" -o none

ENDPOINT=$(az cognitiveservices account show -n "$NAME" -g "$RG" --query properties.endpoint -o tsv)
KEY=$(az cognitiveservices account keys list -n "$NAME" -g "$RG" --query key1 -o tsv)

echo "Saving to GitHub repo $REPO"
gh variable set AZURE_OPENAI_ENDPOINT --repo "$REPO" --body "$ENDPOINT"
gh variable set AZURE_OPENAI_DEPLOYMENT --repo "$REPO" --body "$DEPLOYMENT"
gh secret set AZURE_OPENAI_API_KEY --repo "$REPO" --body "$KEY"

echo
echo "Done. Endpoint: $ENDPOINT"
echo "Re-run the PR check (or push a commit) to get an AI review."
echo "Tear down later with: az group delete -n $RG --yes"
