#!/bin/sh
# Maintenance job. Cron runs it every minute and keeps what it prints in maintenance.log.
echo "$(date '+%Y-%m-%d %H:%M:%S') maintenance started as $(id -un)"
df -h /home | tail -n 1
echo "$(date '+%Y-%m-%d %H:%M:%S') maintenance done"
