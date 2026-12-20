#!/usr/bin/env bash
# Install or update DocVault on Amazon Linux 2023.
#
#   git clone https://github.com/<you>/aws-document-management-system.git
#   cd aws-document-management-system
#   sudo bash deploy/setup_ec2.sh
#
# Safe to re-run after `git pull` to deploy a new version.
set -euo pipefail

APP_HOME=/opt/dms
APP_DIR=$APP_HOME/app
VENV=$APP_HOME/venv
ENV_FILE=$APP_HOME/.env
PYTHON=python3.12
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Please run with sudo: sudo bash deploy/setup_ec2.sh" >&2
  exit 1
fi

echo "==> Installing system packages"
dnf install -y -q "$PYTHON" "$PYTHON-pip" nginx rsync

echo "==> Creating the unprivileged service user 'dms'"
id dms &>/dev/null || useradd --system --home-dir "$APP_HOME" --shell /sbin/nologin dms
mkdir -p "$APP_DIR"

echo "==> Copying application code to $APP_DIR"
rsync -a --delete \
  --exclude '.git' --exclude '.github' --exclude '.env' --exclude 'venv' --exclude '.venv' \
  --exclude '__pycache__' --exclude 'tests' --exclude 'docs/screenshots' --exclude '*.db' \
  "$SRC_DIR"/ "$APP_DIR"/

echo "==> Creating the Python virtualenv and installing dependencies"
[[ -d $VENV ]] || "$PYTHON" -m venv "$VENV"
"$VENV/bin/pip" install -q --upgrade pip
"$VENV/bin/pip" install -q -r "$APP_DIR/requirements.txt"

echo "==> Downloading the Amazon RDS CA bundle (for sslmode=verify-full)"
curl -fsSL -o "$APP_HOME/rds-global-bundle.pem" \
  https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem

if [[ ! -f $ENV_FILE ]]; then
  echo "==> Creating $ENV_FILE with a fresh SECRET_KEY"
  cp "$APP_DIR/.env.example" "$ENV_FILE"
  secret=$("$PYTHON" -c 'import secrets; print(secrets.token_hex(32))')
  sed -i "s|^SECRET_KEY=.*|SECRET_KEY=$secret|" "$ENV_FILE"
  NEW_ENV=1
fi

echo "==> Setting ownership (code is root-owned and read-only to the app)"
chown -R root:root "$APP_HOME"
chmod -R a+rX "$APP_DIR" "$VENV"
chmod 644 "$APP_HOME/rds-global-bundle.pem"
chown root:dms "$ENV_FILE"
chmod 640 "$ENV_FILE"

echo "==> Installing systemd service, nginx config and the 'dms' helper"
install -m 644 "$APP_DIR/deploy/docvault.service" /etc/systemd/system/docvault.service
[[ -f /etc/nginx/nginx.conf.orig ]] || cp /etc/nginx/nginx.conf /etc/nginx/nginx.conf.orig
install -m 644 "$APP_DIR/deploy/nginx.conf" /etc/nginx/nginx.conf
# Don't overwrite the site config once certbot has added HTTPS to it.
if ! grep -q "managed by Certbot" /etc/nginx/conf.d/docvault.conf 2>/dev/null; then
  install -m 644 "$APP_DIR/deploy/nginx-docvault.conf" /etc/nginx/conf.d/docvault.conf
fi
install -m 755 "$APP_DIR/deploy/dms" /usr/local/bin/dms
# Allow nginx to proxy to Gunicorn if SELinux is enforcing (AL2023 default is permissive).
setsebool -P httpd_can_network_connect 1 2>/dev/null || true

nginx -t
systemctl daemon-reload
systemctl enable --now nginx
systemctl reload nginx
systemctl enable docvault >/dev/null

if [[ ${NEW_ENV:-0} == 1 ]]; then
  cat <<EOF

Done installing. Next steps:
  1. sudo nano $ENV_FILE        # fill in DB_HOST, DB_PASSWORD, S3_BUCKET, KMS_KEY_ARN
  2. dms check-db && dms check-aws
  3. dms init-db
  4. sudo systemctl restart docvault
  5. Open http://<your-EC2-public-IP>/
EOF
else
  systemctl restart docvault
  sleep 2
  systemctl --no-pager --lines=5 status docvault || true
  echo "Deployed. Health: $(curl -s http://127.0.0.1/health || echo unreachable)"
fi
