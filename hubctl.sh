#!/usr/bin/env bash
# Управление хабом:  ./hubctl.sh nodes [фильтр] | resolve <q> | check <q|all> | exit <q>
exec docker exec vpnhub python3 /app/hubctl.py "$@"
