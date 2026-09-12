#!/usr/bin/env bash
# Diagnóstico rápido: confirma 4 OCPU / 24GB / disco / RAM-disk.
set -u
echo "--- CPU ---"; lscpu | grep -E "Model name|Architecture|CPU\(s\)" || cat /proc/cpuinfo | head -20
echo "--- MEM ---"; free -h
echo "--- DISCO ---"; df -h / /dev/shm
echo "--- TMP RAM-disk ---"; ls -ld /dev/shm/bot-tmp 2>/dev/null || echo "sem /dev/shm/bot-tmp (rode install.sh)"
echo "--- REDE (Oracle costuma dar 1-2 Gbps) ---"; curl -s https://www.google.com/generate_204 -o /dev/null -w "google 204: %{time_total}s\n" || true
echo "--- SERVIÇO ---"; sudo systemctl is-active bot 2>/dev/null || systemctl is-active bot 2>/dev/null || echo "bot não instalado como serviço ainda"
echo ""
echo "Se o disco estiver cheio (<2GB livres):"
echo "  1) A Oracle dá até 200GB grátis no boot volume. No console OCI:"
echo "     Instância > Recursos > Volume de inicialização > Editar > 100-150GB."
echo "  2) Depois, expanda na VM (sem reboot na maioria dos casos):"
echo "     sudo growpart /dev/sda 1 && sudo resize2fs /dev/sda1 && df -h /"
echo "     (se for /dev/sda3 ou ocidisk, ajuste: lsblk)"
