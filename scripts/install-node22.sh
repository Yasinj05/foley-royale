#!/usr/bin/env bash
set -euo pipefail

mkdir -p /opt/node
archive=$(
  curl -fsSL https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt |
    awk '/node-v22\..*-linux-x64\.tar\.gz$/ { print $2; exit }'
)

curl -fsSL "https://nodejs.org/dist/latest-v22.x/${archive}" |
  tar -xz -C /opt/node --strip-components=1

install -d /etc/profile.d
printf 'export PATH=/opt/node/bin:$PATH\n' > /etc/profile.d/node22.sh

touch /root/.profile
if ! grep -q '/opt/node/bin' /root/.profile; then
  printf '\nexport PATH=/opt/node/bin:$PATH\n' >> /root/.profile
fi

export PATH="/opt/node/bin:${PATH}"
node -v
