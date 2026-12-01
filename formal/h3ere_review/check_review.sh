#!/usr/bin/env bash
# TLC on H3EREReview.tla: every property separately under each configuration. Needs TLA2TOOLS=tla2tools.jar.
# Expected: review_fix holds everything; review_v2241 violates every defect invariant; each review_R<issue> violates
# its own invariant (and only defect invariants that issue also breaks).
set -u; cd "$(dirname "$0")"; : "${TLA2TOOLS:?set TLA2TOOLS to tla2tools.jar}"
PROPS="${PROPS:-TypeOK Terminates ObserverServed WAQuestionAnswered ApprovedWritten NoFalseObjection GrantedToolRuns ReportTruthful NoFalseStateClaim NoContactInTicket NameStable NoExemplarCopy}"
for cfg in ${CFGS:-fix v2241 pr1402 R1393 R1395 R1396 R1397 R1398 R1399 R1399n R1400 R1401}; do
  for p in $PROPS; do
    W=$(mktemp -d); cp H3EREReview.tla "$W/"; cp "review_$cfg.cfg" "$W/c.cfg"
    if [ "$p" = Terminates ]; then echo "PROPERTY $p" >> "$W/c.cfg"; else echo "INVARIANT $p" >> "$W/c.cfg"; fi
    out=$(cd "$W" && java ${TLC_JAVA_OPTS:--Xmx800m} -XX:+UseParallelGC -cp "$TLA2TOOLS" tlc2.TLC -config c.cfg -workers 1 H3EREReview.tla 2>&1)
    if echo "$out" | grep -q "No error has been found"; then r=holds
    elif echo "$out" | grep -q "is violated\|Temporal properties were violated"; then r=VIOLATED
    else r=ERROR; echo "$out" | tail -15; fi
    n=$(echo "$out" | grep -o '[0-9]* distinct states found' | tail -1)
    len=$(echo "$out" | grep -cE '^State [0-9]+:')
    printf '%-8s %-20s %-9s %-26s %s\n' "$cfg" "$p" "$r" "$n" "$([ "$r" = VIOLATED ] && echo "trace=$len")"
    [ "$r" = VIOLATED ] && [ -n "${TRACES:-}" ] && echo "$out" | sed -n '/is violated/,/distinct states found/p' > "$TRACES/${cfg}__${p}.txt"
    rm -rf "$W"
  done
done
