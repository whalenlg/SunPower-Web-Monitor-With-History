#!/bin/bash
# Restart proxy
launchctl stop com.solar.proxy
launchctl start com.solar.proxy

# Restart collector
launchctl stop com.solar.collector
launchctl start com.solar.collector

# Verify both running
launchctl list | grep solar

# Watch logs
tail -f ~/solar_github/logs/proxy.log

