#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# Acesso Remoto Privado via Celular (Tailscale + noVNC) — Renovar Sessão iGUT
# Uso na VPS Ubuntu 24.04 LTS:
#   sudo bash infra/setup-remote-vnc.sh
#
# Como funciona no celular:
#   1. Ative o app Tailscale no smartphone.
#   2. Abra no navegador do celular: http://<IP_TAILSCALE_DA_VPS>:6080/vnc.html
#   3. Conclua o login humano do iGUT (admin ou Dr. Marcondes) em 10 segundos.
#
# Segurança: o noVNC escuta APENAS na interface privada do Tailscale (não exposto
# na internet pública) e protegido por senha VNC.
# ==============================================================================

echo "=== [1/4] Instalando Xvfb, Fluxbox, x11vnc e noVNC ==="
sudo apt-get update
sudo apt-get install -y xvfb fluxbox x11vnc novnc websockify

if ! command -v tailscale >/dev/null 2>&1; then
  echo "=== [2/4] Instalando Tailscale ==="
  curl -fsSL https://tailscale.com/install.sh | sh
  echo "Execute 'sudo tailscale up' para autenticar esta VPS na sua rede privada."
fi

TS_IP="$(tailscale ip -4 2>/dev/null || echo '127.0.0.1')"
echo "IP Tailscale detectado: ${TS_IP}"

echo "=== [3/4] Configurando senha do VNC ==="
mkdir -p /root/.vnc
if [ ! -f /root/.vnc/passwd ]; then
  echo "Defina uma senha forte para acesso VNC remoto:"
  x11vnc -storepasswd /root/.vnc/passwd
fi

echo "=== [4/4] Criando serviço systemd clinic-remote-browser.service ==="
cat <<EOF | sudo tee /etc/systemd/system/clinic-remote-browser.service >/dev/null
[Unit]
Description=Browser Remoto Privado via noVNC (Tailscale Only) para Login Assistido iGUT
After=network-online.target tailscaled.service

[Service]
Type=simple
User=root
Environment=DISPLAY=:99
ExecStart=/usr/bin/bash -lc 'Xvfb :99 -screen 0 1280x800x24 & sleep 1; fluxbox & sleep 1; x11vnc -display :99 -rfbauth /root/.vnc/passwd -listen 127.0.0.1 -rfbport 5900 -forever -shared & sleep 1; exec websockify --web=/usr/share/novnc/ ${TS_IP}:6080 127.0.0.1:5900'
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now clinic-remote-browser.service

echo ""
echo "Pronto! Pelo celular (com Tailscale ligado), abra:"
echo "  http://${TS_IP}:6080/vnc.html"
echo "E para abrir a tela de login do Dr. Marcondes no display :99:"
echo "  DISPLAY=:99 /opt/clinic-automation/.venv/bin/python /opt/clinic-automation/scripts/calibrar_sessao_medico_igut.py"
