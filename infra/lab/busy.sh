#!/bin/bash
# Steady work: 15% of one of the two CPUs, so about 7.5% of the server. That is above the 5% of the
# idle check, and below the 10% that a t3.micro may use all day without spending credits.
cat >/etc/systemd/system/busy.service <<'UNIT'
[Unit]
Description=Steady work for the SpendSweep lab
[Service]
ExecStart=/usr/bin/sha256sum /dev/zero
CPUQuota=15%
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
systemctl enable --now busy.service
