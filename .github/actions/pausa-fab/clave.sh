#!/usr/bin/env bash
# Consulta el índice antes de restaurar: una caída del servicio no equivale a una caché vacía.
set -euo pipefail
gh api --method GET "repos/${GITHUB_REPOSITORY}/actions/caches" \
  -f ref="$GITHUB_REF" -f key="$1" -f sort=created_at -f direction=desc -F per_page=1 |
  jq -er '
    if .total_count == 0 and .actions_caches == [] then ""
    elif (.actions_caches[0].key | type) == "string" and
         (.actions_caches[0].key | test("^fab-pausa-v1-[0-9]+-[0-9]+$")) then .actions_caches[0].key
    else error("Índice de pausas FAB inválido")
    end'
