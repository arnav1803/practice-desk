#!/usr/bin/env bash
# One-time setup of a fresh Ubuntu 24.04 VM on Oracle Cloud (demo: VM.Standard.E2.1.Micro, x86_64; also fits A1.Flex, aarch64).
# Usage on the VM, from the unpacked repo:  sudo bash deploy/oracle/setup-vm.sh
set -euo pipefail

# Docker Engine + Compose plugin
if ! command -v docker >/dev/null; then
  apt-get -o Acquire::Retries=5 update
  apt-get install -y ca-certificates curl
  install -m 0755 -d /etc/apt/keyrings
  curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
  chmod a+r /etc/apt/keyrings/docker.asc
  . /etc/os-release
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
    > /etc/apt/sources.list.d/docker.list
  apt-get -o Acquire::Retries=5 update
  apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
usermod -aG docker "${SUDO_USER:-ubuntu}" || true

# Swap: the OCR runtime plus the image build need more than the 1 GB of an E2.1.Micro.
if [ "$(awk '/MemTotal/ {print $2}' /proc/meminfo)" -lt 4000000 ] && ! swapon --show | grep -q /swapfile; then
  [ -f /swapfile ] || fallocate -l 4G /swapfile
  chmod 600 /swapfile
  mkswap -q /swapfile
  swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
  echo 'vm.swappiness=10' > /etc/sysctl.d/99-swap.conf
  sysctl -q -p /etc/sysctl.d/99-swap.conf
fi

# Oracle's Ubuntu images ship an iptables REJECT rule ahead of everything but SSH.
# Open 80 (ACME challenge + redirect) and 443 above it, and persist the rules.
for port in 80 443; do
  if ! iptables -C INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT 2>/dev/null; then
    iptables -I INPUT 5 -p tcp --dport "$port" -m state --state NEW -j ACCEPT
  fi
done
if command -v netfilter-persistent >/dev/null; then
  netfilter-persistent save
fi
echo "VM ready. Next: create deploy/oracle/.env from env.example, then: cd deploy/oracle && docker compose up -d --build"
