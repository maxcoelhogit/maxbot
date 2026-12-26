#!/usr/bin/env bash
set -e

BASE="/opt/moncoes-ai"

case "${1:-status}" in
  status)
    systemctl --no-pager --full status moncoes-ai-monitor.service || true
    echo
    cat "$BASE/data/health.json" 2>/dev/null || true
    ;;
  logs)
    journalctl -u moncoes-ai-monitor.service -n "${2:-100}" --no-pager
    ;;
  follow)
    journalctl -u moncoes-ai-monitor.service -f
    ;;
  network)
    nc -zvw3 192.168.10.1 443
    nc -zvw3 192.168.10.100 554
    nc -zvw3 192.168.10.101 554
    nc -zvw3 192.168.10.100 37777
    nc -zvw3 192.168.10.101 37777
    ;;
  health)
    systemctl start moncoes-ai-health.service || true
    cat "$BASE/data/health.json"
    ;;
  recheck-once)
    if [[ $# -ne 5 || ! "$2" =~ ^[0-9]+/[0-9]+$ || ! "$3" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ||
          ! "$4" =~ ^[0-9]{2}:[0-9]{2}$ || ! "$5" =~ ^[0-9]{2}:[0-9]{2}$ ]]; then
      echo "Uso: sudo moncoesctl recheck-once DVR/CANAL AAAA-MM-DD HH:MM HH:MM" >&2
      exit 2
    fi
    unit="moncoes-recheck-${2//\//-}-${3//-/}-${4//:/}-${5//:/}"
    if systemctl is-active --quiet "$unit.timer" || systemctl is-active --quiet "$unit.service"; then
      echo "Reanálise já agendada ou em execução. Consulte $unit.timer e $unit.service."
      exit 0
    fi
    shift
    job=(-p User=moncoesai -p Group=moncoesai -p UMask=0077
      -p Nice=10 -p CPUWeight=20 -p IOWeight=20
      -p EnvironmentFile=/etc/moncoes-ai/moncoes.env
      -p WorkingDirectory="$BASE/app" -p NoNewPrivileges=yes -p PrivateTmp=yes
      -p ProtectSystem=strict -p ProtectHome=yes -p ReadWritePaths="$BASE"
      "$BASE/venv/bin/python" -u "$BASE/app/report.py" --period daily --once --recheck "$@")
    day=$(date +%F)
    if systemd-run --quiet --wait --pipe --collect "${job[@]}"; then
      exit 0
    else
      rc=$?
      if [[ $rc -ne 75 ]]; then exit "$rc"; fi
    fi
    # Only the budget preflight returns 75. Never retry a started report automatically.
    at="$(date -d "$day +1 day" +%F) 00:05:00"
    systemd-run --quiet --collect --unit="$unit" --on-calendar="$at" \
      --timer-property=AccuracySec=1s "${job[@]}"
    echo "Uma tentativa agendada para $at (hora da VM), sujeita à margem de tokens."
    echo "Acompanhe com sudo journalctl -u $unit.service -n 80 --no-pager"
    ;;
  report-daily)
    if (( $# > 1 )); then
      if [[ "$2" != "--recheck" || $# -ne 6 ]]; then
        echo "Uso: sudo moncoesctl report-daily --recheck DVR/CANAL AAAA-MM-DD HH:MM HH:MM" >&2
        exit 2
      fi
      shift
      # Run with the monitor's credentials, never as root. Keep the normal timer untouched.
      exec systemd-run --quiet --wait --pipe --collect \
        -p Nice=10 -p CPUWeight=20 -p IOWeight=20 \
        -p User=moncoesai -p Group=moncoesai -p UMask=0077 \
        -p EnvironmentFile=/etc/moncoes-ai/moncoes.env \
        -p WorkingDirectory="$BASE/app" -p NoNewPrivileges=yes -p PrivateTmp=yes \
        -p ProtectSystem=strict -p ProtectHome=yes -p ReadWritePaths="$BASE" \
        "$BASE/venv/bin/python" -u "$BASE/app/report.py" --period daily "$@"
    fi
    systemctl start moncoes-ai-report-daily.service
    ls -1t "$BASE/reports"/relatorio_daily_*.pdf | head -1
    ;;
  report-weekly)
    systemctl start moncoes-ai-report-weekly.service
    ls -1t "$BASE/reports"/relatorio_weekly_*.pdf | head -1
    ;;
  prefilter)
    sqlite3 -header -column "$BASE/data/moncoes.db" "
      SELECT
        day,
        SUM(received) AS movimentos,
        SUM(passed) AS enviados_ia,
        SUM(skipped) AS descartados_local,
        SUM(fail_open) AS fail_open,
        CASE WHEN SUM(received)>0
             THEN ROUND(100.0*SUM(skipped)/SUM(received),1)
             ELSE 0 END AS economia_pct
      FROM prefilter_stats
      GROUP BY day
      ORDER BY day DESC
      LIMIT 14;
    "
    ;;
  gate-alerts)
    case "${2:-status}" in on|off|status) ;; *) echo "Use gate-alerts on|off|status"; exit 2 ;; esac
    exec systemd-run --quiet --wait --pipe --collect \
      -p User=moncoesai -p Group=moncoesai -p UMask=0077 \
      -p EnvironmentFile=/etc/moncoes-ai/moncoes.env \
      -p WorkingDirectory="$BASE/app" -p NoNewPrivileges=yes -p PrivateTmp=yes \
      -p ProtectSystem=strict -p ProtectHome=yes -p ReadWritePaths="$BASE" \
      "$BASE/venv/bin/python" -B "$BASE/app/crossings.py" "${2:-status}"
    ;;
  ai-usage)
    systemd-run --quiet --wait --pipe --collect \
      -p User=moncoesai -p Group=moncoesai -p UMask=0077 \
      -p EnvironmentFile=/etc/moncoes-ai/moncoes.env -p WorkingDirectory="$BASE/app" \
      "$BASE/venv/bin/python" -B -c 'import allowance; print("\n".join(allowance.snapshot()))'
    sqlite3 -header -column "$BASE/data/moncoes.db" "
      SELECT
        stage,
        model,
        COUNT(*) AS chamadas,
        SUM(input_tokens) AS input_tokens,
        SUM(cached_input_tokens) AS cached_tokens,
        SUM(output_tokens) AS output_tokens,
        SUM(reasoning_tokens) AS reasoning_tokens
      FROM ai_usage
      GROUP BY stage,model
      ORDER BY chamadas DESC;
    "
    ;;
  observe)
    sed -i 's/^MONCOES_MODE=.*/MONCOES_MODE=observe/' /etc/moncoes-ai/moncoes.env
    systemctl restart moncoes-ai-monitor.service
    echo "Modo observação ativado."
    ;;
  production)
    sed -i 's/^MONCOES_MODE=.*/MONCOES_MODE=production/' /etc/moncoes-ai/moncoes.env
    systemctl restart moncoes-ai-monitor.service
    echo "Modo produção ativado."
    ;;
  *)
    echo "Uso: moncoesctl {status|logs [N]|follow|network|health|report-daily|recheck-once|report-weekly|prefilter|ai-usage|gate-alerts [on|off|status]|observe|production}"
    exit 2
    ;;
esac
